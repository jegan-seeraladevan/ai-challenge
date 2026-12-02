"""Extract an OrderRequest from customer emails (Challenge 3).

For each email:
  1. Ask the model in structured-output mode, constrained to the OrderRequest JSON schema.
  2. Validate the reply with Pydantic (this also checks rules a JSON schema can't express).
  3. If validation fails, send the validation errors back and ask for a corrected reply - at most 2 repairs.
  4. If it still fails (or the model call itself fails), the email goes to the needs_review pile.
So every email ends up in exactly one of results.jsonl or needs_review.jsonl.
"""
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from desk.prompts import EXTRACTION_SYSTEM_PROMPT
from desk.retry import DeskError
from desk.schemas import OrderRequest, order_request_json_schema
from desk.usage import estimate_cost

MAX_REPAIRS = 2


@dataclass
class Extraction:
    file: str
    order_request: dict | None = None
    errors: list = field(default_factory=list)
    last_output: str | None = None
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0

    @property
    def ok(self):
        return self.order_request is not None

    @property
    def repairs(self):
        return max(0, self.calls - 1)

    def cost(self, settings):
        return estimate_cost(self.input_tokens, self.output_tokens,
                             settings.price_input_per_mtok, settings.price_output_per_mtok)


def _error_text(exc):
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'root'}: {e['msg']}" for e in exc.errors())
    return str(exc)


def extract_email(llm, name, email_text, *, max_repairs=MAX_REPAIRS, on_retry=None, sleep=time.sleep):
    """Extract one email. Never raises for bad output or API failure: the result says ok or needs review."""
    result = Extraction(file=name)
    schema = order_request_json_schema()
    messages = [{"role": "user", "content": f"Extract the order request from this email:\n\n{email_text}"}]
    for _ in range(1 + max_repairs):
        try:
            answer = llm.structured(messages, system=EXTRACTION_SYSTEM_PROMPT, schema=schema,
                                    on_retry=on_retry, sleep=sleep)
        except DeskError as exc:
            result.errors.append(f"model call failed: {exc.reason}")
            return result
        result.calls += 1
        result.input_tokens += answer.input_tokens
        result.output_tokens += answer.output_tokens
        result.seconds += answer.latency_seconds
        result.last_output = answer.text
        try:
            request = OrderRequest.model_validate_json(answer.text)
        except (ValidationError, ValueError) as exc:
            error = _error_text(exc)
            result.errors.append(error)
            messages += [{"role": "assistant", "content": answer.text or "(empty reply)"},
                         {"role": "user", "content": f"Your reply failed validation: {error}\n"
                                                     "Return the corrected JSON object only."}]
            continue
        result.order_request = request.model_dump(mode="json")
        return result
    return result


def run_batch(llm, email_dir, out_dir, settings, *, limit=None, on_retry=None, sleep=time.sleep, report=print):
    """Extract every .txt email in email_dir. Writes results.jsonl and needs_review.jsonl; returns the extractions."""
    emails = sorted(Path(email_dir).glob("*.txt"))[:limit]
    if not emails:
        raise FileNotFoundError(f"no .txt emails found in {email_dir}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    results_path, review_path = out / "results.jsonl", out / "needs_review.jsonl"
    done = []
    with results_path.open("w", encoding="utf-8") as ok_file, review_path.open("w", encoding="utf-8") as review_file:
        for path in emails:
            x = extract_email(llm, path.name, path.read_text(encoding="utf-8"), on_retry=on_retry, sleep=sleep)
            usage = {"model_calls": x.calls, "repairs": x.repairs, "input_tokens": x.input_tokens,
                     "output_tokens": x.output_tokens, "cost_usd": round(x.cost(settings), 6),
                     "seconds": round(x.seconds, 2)}
            if x.ok:
                record = {"file": x.file, "model": settings.model, "order_request": x.order_request, **usage}
                ok_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                r = x.order_request
                report(f"{x.file}  ok            {'+'.join(r['intents']):<18} {len(r['line_items'])} item(s)  "
                       f"repairs {x.repairs}  ${x.cost(settings):.4f}")
            else:
                record = {"file": x.file, "model": settings.model, "errors": x.errors, "last_output": x.last_output, **usage}
                review_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                report(f"{x.file}  NEEDS REVIEW  {x.errors[-1][:90]}")
            done.append(x)
    ok = sum(x.ok for x in done)
    cost = sum(x.cost(settings) for x in done)
    report(f"\n{len(done)} email(s): {ok} valid -> {results_path}, {len(done) - ok} need review -> {review_path}")
    report(f"repairs: {sum(x.repairs for x in done)} | tokens in {sum(x.input_tokens for x in done):,} "
           f"out {sum(x.output_tokens for x in done):,} | cost ${cost:.4f} (${cost / len(done):.4f} per email) | "
           f"model {settings.model}")
    return done
