# /// script
# requires-python = ">=3.11"
# dependencies = ["deepseek-harness-sdk==0.2.3a3", "requests>=2.32.5", "ruamel.yaml>=0.18,<0.20"]
# ///
"""Run one real PowerShell task through the local schoolapi service."""

import argparse
import json
import re
import tempfile
import threading
from pathlib import Path

import requests
from deepseek_harness import DeepSeekHarness
from ruamel.yaml import YAML


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact model ID listed by schoolapi --check-login")
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--api-key", default="local-proxy", help="Local proxy key")
    args = parser.parse_args()
    base_root = args.base_url.rstrip("/")
    if base_root.endswith("/v1"):
        base_root = base_root[:-3]
    response = requests.get(base_root + "/v1/models",
                            headers={"Authorization": "Bearer " + args.api_key}, timeout=30)
    response.raise_for_status()
    ids = [model["id"] for model in response.json()["data"]]
    if args.model not in ids:
        parser.error("Model is unavailable. Available IDs: " + ", ".join(ids))
    info = next(model for model in response.json()["data"] if model["id"] == args.model)
    with tempfile.TemporaryDirectory(prefix="schoolapi-dsh-") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        workspace.mkdir()
        patch = Path(__file__).resolve().with_name("dsh-check.patch.yml")
        route_patch = root / "responses.patch.yml"
        model = {"id": args.model, "name": info.get("name", args.model),
                 "contextWindow": info.get("context_window", 524288), "maxTokens": 4096, "input": ["text"]}
        if info.get("supports_thinking"):
            model["reasoningEfforts"] = {"off": "none", "high": "high"}
        provider = {"displayName": "学校 GenAI（Responses）", "api": "openai-responses",
                    "apiKeyEnv": "SCHOOLAPI_LOCAL_KEY", "baseURL": base_root + "/v1",
                    "retryPolicy": {"mode": "normal", "maxRetries": 0}, "streamIdleTimeoutMs": 900000,
                    "compat": {"supportsDeveloperRole": False, "supportsStrictMode": True,
                               "supportsLongCacheRetention": False}, "models": [model]}
        with route_patch.open("w", encoding="utf-8") as handle:
            YAML().dump([{"insert": [{"id": "llm-pi-ai", "name": "@deepseek-ai/dsh-llm-pi-ai",
                                     "config": {"providers": {"school-web": provider}}}]}], handle)
        with DeepSeekHarness(
            provider="school-web", model=args.model, max_tokens=4096,
            reasoning_effort="high" if info.get("supports_thinking") else None,
            profile="sdk-minimal", cwd=str(workspace), dsh_home=str(root / "home"),
            patches=(str(patch), str(route_patch)), env={"SCHOOLAPI_LOCAL_KEY": args.api_key},
            initialize_timeout_seconds=90, request_timeout_seconds=600,
        ) as harness:
            deadline = threading.Timer(180, harness.close)
            deadline.daemon = True
            deadline.start()
            try:
                result = harness.run("请只执行一次 PowerShell 命令 Get-Random -Minimum 100000 -Maximum 1000000，然后报告它的真实输出。")
            finally:
                deadline.cancel()
        calls = []
        outcomes = []
        for path in (root / "home" / "sessions").rglob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                event = json.loads(line)
                if event.get("type") == "tool/call":
                    calls.append(event)
                if event.get("type") == "tool/result":
                    outcomes.append(event)
        print(result.final_response)
        print(f"Recorded tool calls: {len(calls)}, tool results: {len(outcomes)}")
        if len(calls) != 1 or len(outcomes) != 1:
            raise SystemExit("The task did not record exactly one command and one result.")
        call = calls[0]["data"]
        outcome = outcomes[0]["data"]["message"]
        if call["name"] != "pwsh" or outcome.get("isError") or outcome["toolCallId"] != call["callId"]:
            raise SystemExit("The PowerShell invocation failed or its result could not be matched.")
        output = "\n".join(block.get("text", "") for block in outcome["content"])
        number = re.search(r"(?<!\d)\d{6}(?!\d)", output)
        if not number or number[0] not in result.final_response:
            raise SystemExit("The final response does not contain the actual six-digit output.")
        print("PASS: the actual command output matches the final response.")


if __name__ == "__main__":
    main()
