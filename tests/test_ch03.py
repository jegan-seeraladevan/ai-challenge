"""Challenge 3 tests: structured extraction, validation + repair, needs_review, batch, accuracy. Fully offline."""
import io
import json

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from desk.cli import main
from desk.config import load_settings
from desk.evaluate import evaluate, sku_check
from desk.extract import extract_email, run_batch
from desk.llm import BedrockLLM
from desk.prompts import EXTRACTION_SYSTEM_PROMPT
from desk.schemas import OrderRequest, order_request_json_schema

VALID = {"customer": "Apex Industries", "intents": ["order"], "primary_intent": "order",
         "line_items": [{"action": "order", "sku": "MS-VLV-0200", "description": "2 inch brass ball valve",
                         "quantity": 24, "unit": "each"}],
         "order_refs": [], "requested_date": "2026-12-04", "urgency": "high", "confidence": 0.9,
         "summary": "Urgent order for 24 brass ball valves."}


def invalid(**changes):
    return {**VALID, **changes}


def response(output, input_tokens=1000, output_tokens=200):
    text = output if isinstance(output, str) else json.dumps(output)
    return {"content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}, "stop_reason": "end_turn"}


class FakeBedrock:
    def __init__(self, *outcomes):
        self.outcomes, self.bodies = list(outcomes), []

    @property
    def calls(self):
        return len(self.bodies)

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return {"body": io.BytesIO(json.dumps(response(outcome)).encode())}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "PRICE_INPUT_PER_MTOK", "PRICE_OUTPUT_PER_MTOK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def llm_with(*outcomes):
    fake = FakeBedrock(*outcomes)
    return BedrockLLM(load_settings(), client=fake), fake


# --- the schema ---------------------------------------------------------------------------------

def test_schema_is_closed_and_uses_only_supported_keywords():
    schema = order_request_json_schema()
    unsupported = {"default", "minimum", "maximum", "minLength", "maxLength", "pattern", "minItems", "maxItems"}

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False
                assert set(node["required"]) == set(node["properties"])  # every field must be filled
            assert not unsupported & set(node), f"unsupported keyword in {node}"
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema)
    assert schema["properties"]["primary_intent"]["enum"] == ["order", "status", "complaint", "return", "other"]


def test_valid_output_parses():
    req = OrderRequest.model_validate(VALID)
    assert req.line_items[0].sku == "MS-VLV-0200" and str(req.requested_date) == "2026-12-04"


@pytest.mark.parametrize("bad, message", [
    (invalid(primary_intent="status"), "primary_intent"),
    (invalid(intents=["order", "order"]), "duplicates"),
    (invalid(intents=[]), "at least one intent"),
    (invalid(confidence=1.5), "between 0 and 1"),
    (invalid(line_items=[{**VALID["line_items"][0], "sku": "VLV-200"}]), "MS-XXX-0000"),
    (invalid(line_items=[{**VALID["line_items"][0], "quantity": 0}]), "greater than 0"),
    (invalid(order_refs=["PO-7731"]), "not a Meridian order ID"),
    (invalid(extra_field="x"), "Extra inputs"),
])
def test_rules_the_schema_cannot_express_are_validated(bad, message):
    with pytest.raises(ValidationError, match=message):
        OrderRequest.model_validate(bad)


def test_order_ids_without_hyphen_are_normalised():
    assert OrderRequest.model_validate(invalid(order_refs=["MS10479", "ms-10350"])).order_refs == ["MS-10479", "MS-10350"]


def test_multi_intent_email_is_one_request_with_order_and_return_lines():
    req = OrderRequest.model_validate(invalid(intents=["return", "order"], primary_intent="return", line_items=[
        {"action": "return", "sku": "MS-FIT-0840", "description": "1 in tee", "quantity": 360, "unit": "each"},
        {"action": "order", "sku": "MS-FIT-0215", "description": "1/2 in tee", "quantity": 360, "unit": "each"}]))
    assert [i.action for i in req.line_items] == ["return", "order"]


# --- extraction, repair and needs_review ------------------------------------------------------------

def test_request_uses_structured_output_mode_and_extraction_prompt(env):
    llm, fake = llm_with(VALID)
    result = extract_email(llm, "e.txt", "Date: 2026-11-27\n\nNeed 24 valves")
    body = fake.bodies[0]
    assert result.ok and result.repairs == 0
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": order_request_json_schema()}}
    assert body["system"] == EXTRACTION_SYSTEM_PROMPT and "Need 24 valves" in body["messages"][0]["content"]


def test_invalid_output_is_repaired_with_the_validation_error(env):
    llm, fake = llm_with(invalid(primary_intent="status"), VALID)
    result = extract_email(llm, "e.txt", "email")
    assert result.ok and result.repairs == 1 and fake.calls == 2
    repair = fake.bodies[1]["messages"]
    assert [m["role"] for m in repair] == ["user", "assistant", "user"]
    assert "failed validation" in repair[2]["content"] and "primary_intent" in repair[2]["content"]


def test_unparseable_text_is_repaired_too(env):
    llm, _ = llm_with("Sure! Here is the JSON: {...}", VALID)
    assert extract_email(llm, "e.txt", "email").ok


def test_still_invalid_after_two_repairs_goes_to_needs_review(env):
    llm, fake = llm_with(invalid(confidence=2), invalid(confidence=3), invalid(confidence=4))
    result = extract_email(llm, "e.txt", "email")
    assert not result.ok and fake.calls == 3 and len(result.errors) == 3
    assert "confidence" in result.errors[-1] and result.last_output


def test_model_call_failure_goes_to_needs_review(env):
    error = ClientError({"Error": {"Code": "ValidationException", "Message": "bad"},
                         "ResponseMetadata": {"HTTPStatusCode": 400}}, "InvokeModel")
    llm, _ = llm_with(error)
    result = extract_email(llm, "e.txt", "email")
    assert not result.ok and "model call failed" in result.errors[0]


def test_batch_puts_every_email_in_results_or_needs_review(env):
    emails = env / "emails"
    emails.mkdir()
    for n in (1, 2, 3):
        (emails / f"email_00{n}.txt").write_text(f"email {n}", encoding="utf-8")
    llm, _ = llm_with(VALID, invalid(urgency="x"), invalid(urgency="x"), invalid(urgency="x"), VALID)
    lines = []
    done = run_batch(llm, emails, env / "out", llm.settings, sleep=lambda s: None, report=lines.append)
    results = (env / "out" / "results.jsonl").read_text(encoding="utf-8").splitlines()
    reviews = (env / "out" / "needs_review.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(done) == 3 and len(results) == 2 and len(reviews) == 1
    assert json.loads(reviews[0])["file"] == "email_002.txt"
    first = json.loads(results[0])
    assert first["order_request"]["customer"] == "Apex Industries" and first["cost_usd"] > 0
    assert any("2 valid" in line and "1 need review" in line for line in lines)


# --- accuracy and the SKU check ------------------------------------------------------------------

LABEL = {"file": "a.txt", "customer": "Apex Industries Pvt Ltd", "primary_intent": "order", "intents": ["order"],
         "line_items": [{"action": "order", "sku": "MS-VLV-0200", "quantity": 24, "unit": "each"}],
         "order_refs": [], "requested_date": "2026-12-04", "urgency": "high"}


def test_field_level_accuracy_and_missing_emails_count_as_wrong():
    results = [{"file": "a.txt", "order_request": {**VALID, "urgency": "normal"}}]
    labels = [LABEL, {**LABEL, "file": "b.txt"}]  # b.txt is not in results (e.g. needs review)
    scores, per_email = evaluate(results, labels)
    assert scores["customer"] == (1, 2)          # "Apex Industries" matches "Apex Industries Pvt Ltd"
    assert scores["urgency"] == (0, 2)
    assert scores["item_skus"] == (1, 2) and scores["item_quantities"] == (1, 2)
    assert per_email[0][2] == ["urgency"] and per_email[1][1].startswith("missing")


def test_sku_check_flags_unknown_and_guessed_skus(env):
    (env / "catalog.csv").write_text("sku,name\nMS-VLV-0200,Brass Ball Valve 2 in\nMS-FIT-0215,Tee\n", encoding="utf-8")
    (env / "emails").mkdir()
    (env / "emails" / "a.txt").write_text("Need 24 of the 2 inch brass valves and MS-FIT-0215", encoding="utf-8")
    items = [{"action": "order", "sku": "MS-VLV-0200", "description": "2 inch brass valve", "quantity": 24, "unit": "each"},
             {"action": "order", "sku": "MS-FIT-0215", "description": "tee", "quantity": 1, "unit": "each"},
             {"action": "order", "sku": "MS-PMP-9999", "description": "pump", "quantity": 1, "unit": "each"},
             {"action": "order", "sku": None, "description": "gloves", "quantity": 1, "unit": "box"}]
    check = sku_check([{"file": "a.txt", "order_request": {**VALID, "line_items": items}}], env / "catalog.csv", env / "emails")
    assert check["filled"] == 3 and check["unknown"] == 1 and check["not_in_email"] == 2
    assert check["described_without_sku"] == 1


# --- the commands --------------------------------------------------------------------------------

def test_extract_command_writes_results(env, capsys):
    (env / "data" / "emails").mkdir(parents=True)
    (env / "data" / "emails" / "email_001.txt").write_text("Need 24 valves", encoding="utf-8")
    fake = FakeBedrock(VALID)
    code = main(["extract"], llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault), sleep=lambda s: None)
    assert code == 0 and (env / "results" / "results.jsonl").exists()
    assert "1 valid" in capsys.readouterr().out


def test_eval_command_needs_no_model_settings(env, capsys, monkeypatch):
    monkeypatch.delenv("DESK_MODEL")
    (env / "results").mkdir()
    (env / "results" / "results.jsonl").write_text(json.dumps({"file": "a.txt", "order_request": VALID}) + "\n", encoding="utf-8")
    (env / "labels.json").write_text(json.dumps({"emails": [LABEL]}), encoding="utf-8")
    (env / "catalog.csv").write_text("sku,name\nMS-VLV-0200,Valve\n", encoding="utf-8")
    (env / "emails").mkdir()
    (env / "emails" / "a.txt").write_text("MS-VLV-0200 x 24", encoding="utf-8")
    code = main(["eval-extract", "--labels", "labels.json", "--catalog", "catalog.csv", "--emails", "emails", "--details"])
    out = capsys.readouterr().out
    assert code == 0 and "Extraction accuracy on 1 hand-labelled email(s)" in out
    assert "customer company" in out and "100.0%" in out and "SKU check" in out


def test_eval_without_results_explains_what_to_run(env, capsys):
    assert main(["eval-extract"]) == 2
    assert "Run `desk extract` first" in capsys.readouterr().err
