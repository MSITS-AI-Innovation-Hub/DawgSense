#!/usr/bin/env python3
"""One-shot Bedrock probe for candidate extract/compare/embed models.

Read-only: Converse and InvokeModel only. Region defaults to us-east-2.
Never prints credentials.
"""
from __future__ import annotations

import json
import os
import sys

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-2"

CONVERSE_CANDIDATES = [
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5-5",
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-opus-4-5-20251101-v1:0",
    "global.anthropic.claude-haiku-5-5",
    "global.anthropic.claude-sonnet-5-5",
    "anthropic.claude-haiku-5-5",
    "anthropic.claude-sonnet-5-5",
]

EMBED_MODEL = "amazon.titan-embed-text-v2:0"

TOOL_SCHEMA = {
    "tools": [
        {
            "toolSpec": {
                "name": "ack",
                "description": "Acknowledge with a single field.",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "ok": {"type": "boolean", "description": "Must be true."},
                        },
                        "required": ["ok"],
                    }
                },
            }
        }
    ],
    "toolChoice": {"tool": {"name": "ack"}},
}


def err_code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", type(exc).__name__)
    return type(exc).__name__


def probe_converse(client, model_id: str) -> tuple[bool, str]:
    try:
        client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": "Reply with the word ok"}]}],
            inferenceConfig={"maxTokens": 5},
        )
        return True, ""
    except Exception as e:
        return False, err_code(e)


def probe_tool_use(client, model_id: str) -> tuple[bool, str]:
    try:
        resp = client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": "Call the ack tool with ok=true."}]}],
            toolConfig=TOOL_SCHEMA,
            inferenceConfig={"maxTokens": 64},
        )
        reason = resp.get("stopReason")
        if reason != "tool_use":
            return False, f"stopReason={reason}"
        content = resp.get("output", {}).get("message", {}).get("content", [])
        has_tool = any("toolUse" in block for block in content)
        if not has_tool:
            return False, "no_toolUse_block"
        return True, ""
    except Exception as e:
        return False, err_code(e)


def probe_embed(client, model_id: str) -> tuple[bool, str]:
    try:
        body = json.dumps({"inputText": "ok", "dimensions": 512, "normalize": True})
        resp = client.invoke_model(modelId=model_id, body=body, contentType="application/json", accept="application/json")
        payload = json.loads(resp["body"].read())
        emb = payload.get("embedding")
        if not isinstance(emb, list) or len(emb) == 0:
            return False, "empty_embedding"
        return True, ""
    except Exception as e:
        return False, err_code(e)


def main() -> int:
    os.environ.setdefault("AWS_REGION", REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    client = boto3.client("bedrock-runtime", region_name=REGION)

    rows: list[tuple[str, str, str, str]] = []

    for model_id in CONVERSE_CANDIDATES:
        converse_ok, converse_err = probe_converse(client, model_id)
        if converse_ok:
            tool_ok, tool_err = probe_tool_use(client, model_id)
            tool_cell = "OK" if tool_ok else tool_err
            err = "" if tool_ok else tool_err
        else:
            tool_cell = "skipped"
            err = converse_err
        rows.append(
            (
                model_id,
                "OK" if converse_ok else converse_err,
                tool_cell,
                err,
            )
        )

    embed_ok, embed_err = probe_embed(client, EMBED_MODEL)
    rows.append(
        (
            EMBED_MODEL,
            "OK" if embed_ok else embed_err,
            "n/a",
            "" if embed_ok else embed_err,
        )
    )

    col_m = max(len("model"), max(len(r[0]) for r in rows))
    col_c = max(len("converse ok"), max(len(r[1]) for r in rows))
    col_t = max(len("tool use ok"), max(len(r[2]) for r in rows))
    col_e = max(len("error"), max(len(r[3]) for r in rows))

    header = f"{'model':<{col_m}}  {'converse ok':<{col_c}}  {'tool use ok':<{col_t}}  {'error':<{col_e}}"
    print(header)
    print("-" * len(header))
    for model, c_ok, t_ok, err in rows:
        print(f"{model:<{col_m}}  {c_ok:<{col_c}}  {t_ok:<{col_t}}  {err:<{col_e}}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
