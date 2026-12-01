"""Check that both hackathon models are reachable.

Usage:
    .venv\\Scripts\\python.exe check_models.py            # test both
    .venv\\Scripts\\python.exe check_models.py bedrock    # Sonnet 5.5 only
    .venv\\Scripts\\python.exe check_models.py azure      # GPT-6.2-Sol only

Credentials come from .env (never committed).
"""
import json
import os
import sys
import time

from dotenv import load_dotenv

load_dotenv()

PROMPT = "In one sentence, what does a B2B industrial-supplies distributor do?"


def check_bedrock() -> bool:
    import boto3
    from botocore.exceptions import ClientError, NoCredentialsError

    region = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
    model_id = os.getenv("BEDROCK_MODEL_ID", "global.anthropic.claude-sonnet-5-5")
    print(f"\n== Claude Sonnet 5.5 on AWS Bedrock ({model_id}, {region}) ==")
    try:
        identity = boto3.client("sts", region_name=region).get_caller_identity()
        print("IAM identity:", identity["Arn"])

        bedrock = boto3.client("bedrock-runtime", region_name=region)
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 200,
            "messages": [{"role": "user", "content": PROMPT}],
        }
        start = time.perf_counter()
        response = bedrock.invoke_model(
            modelId=model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(body),
        )
        latency = time.perf_counter() - start
        result = json.loads(response["body"].read())
        text = "".join(b["text"] for b in result.get("content", []) if b.get("type") == "text")
        usage = result.get("usage", {})
        print("Answer:", text.strip())
        print(f"Tokens in/out: {usage.get('input_tokens')}/{usage.get('output_tokens')} | {latency:.2f}s")
        print("OK")
        return True
    except NoCredentialsError:
        print("FAILED: AWS credentials not found - check .env")
    except ClientError as e:
        err = e.response["Error"]
        print(f"FAILED: {err['Code']} - {err['Message']}")
    except Exception as e:  # noqa: BLE001 - connectivity check, report anything
        print(f"FAILED: {type(e).__name__}: {e}")
    return False


def check_azure() -> bool:
    from openai import OpenAI, OpenAIError

    base_url = os.getenv("AZURE_OPENAI_BASE_URL")
    deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-6.2-sol")
    api_key = os.getenv("AZURE_OPENAI_API_KEY", "")
    print(f"\n== GPT-6.2-Sol on Azure AI ({deployment}) ==")
    if not api_key or api_key.startswith("paste-"):
        print("SKIPPED: set AZURE_OPENAI_API_KEY in .env")
        return False
    try:
        client = OpenAI(base_url=base_url, api_key=api_key)
        start = time.perf_counter()
        response = client.responses.create(model=deployment, input=PROMPT)
        latency = time.perf_counter() - start
        print("Answer:", response.output_text.strip())
        u = response.usage
        print(f"Tokens in/out: {u.input_tokens}/{u.output_tokens} | {latency:.2f}s")
        print("OK")
        return True
    except OpenAIError as e:
        print(f"FAILED: {type(e).__name__}: {e}")
    return False


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    results = []
    if which in ("all", "bedrock"):
        results.append(check_bedrock())
    if which in ("all", "azure"):
        results.append(check_azure())
    sys.exit(0 if all(results) else 1)
