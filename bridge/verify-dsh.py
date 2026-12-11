# /// script
# requires-python = ">=3.11"
# dependencies = ["deepseek-harness-sdk==0.2.3a3", "requests>=2.32.5"]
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact model ID listed by schoolapi --check-login")
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--api-key", default="local-proxy", help="Local proxy key")
    args = parser.parse_args()
    response = requests.get(args.base_url.rstrip("/") + "/v1/models",
                            headers={"Authorization": "Bearer " + args.api_key}, timeout=30)
    response.raise_for_status()
    ids = [model["id"] for model in response.json()["data"]]
    if args.model not in ids:
        parser.error("Model is unavailable. Available IDs: " + ", ".join(ids))
    with tempfile.TemporaryDirectory(prefix="schoolapi-dsh-") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        workspace.mkdir()
        patch = Path(__file__).resolve().with_name("dsh-check.patch.yml")
        with DeepSeekHarness(
            provider="deepseek-official", model=args.model, max_tokens=4096,
            profile="sdk-minimal", cwd=str(workspace), dsh_home=str(root / "home"),
            patches=(str(patch),), base_url=args.base_url, api_key=args.api_key,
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
