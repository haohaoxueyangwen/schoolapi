# /// script
# requires-python = ">=3.11"
# dependencies = ["deepseek-harness-sdk==0.2.3a3", "requests>=2.32.5", "ruamel.yaml>=0.18,<0.20"]
# ///
"""Run one real PowerShell task through the local schoolapi service."""

import argparse
import sys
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
    parser.add_argument("--api-key", default=None, help="Local proxy key")
    parser.add_argument("--notes", action="store_true", help="Read two generated notes and write and verify a temporary summary")
    args = parser.parse_args()
    source_template = Path(__file__).resolve().parent / "packaging/github"
    if source_template.is_dir():
        sys.path.insert(0, str(source_template))
    from bridge_client import BridgeClient
    try:
        with BridgeClient(args.base_url, args.api_key) as client:
            base_root = client.root
            args.api_key = client.key
            models = client.models()
    except (ValueError, requests.RequestException, OSError) as error:
        parser.error(str(error))
    ids = [model["id"] for model in models]
    if args.model not in ids:
        parser.error("Model is unavailable. Available IDs: " + ", ".join(ids))
    info = next(model for model in models if model["id"] == args.model)
    with tempfile.TemporaryDirectory(prefix="schoolapi-dsh-") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        workspace.mkdir()
        if args.notes:
            import secrets
            marker = "TRIAL-" + secrets.token_hex(4)
            (workspace / "a.md").write_text("# Weather\nThe sensor recorded a temperature of 23 C. Study reference " + marker, encoding="utf-8")
            (workspace / "b.md").write_text("# Water\nRainfall totalled 17 mm. The morning reading was dry.", encoding="utf-8")
        patch = Path(__file__).resolve().with_name("dsh-check.patch.yml")
        if args.notes:
            patch = root / "notes.patch.yml"
            patch.write_text("""- id: session-log-deepseek
  config:
    enabled: false
- id: persistent-pwsh
  disabled: true
- id: persistent-bash
  disabled: true
- id: tool-fs
  config:
    read: true
    readImage: false
    write: true
    edit: false
    applyPatch: false
""", encoding="utf-8")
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
                prompt = ("请仅操作当前目录，使用 read 读取 a.md 和 b.md 两篇笔记，"
                          "用 write 新建 summary.md，写一段中文总结，包含温度、降雨量、完整研究编号。"
                          "最后使用 read 回读 summary.md，报告刚读到的完整编号和两个数值。禁止命令行。"
                          if args.notes else "请只执行一次 PowerShell 命令 Get-Random -Minimum 100000 -Maximum 1000000，然后报告它的真实输出。")
                result = harness.run(prompt)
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
                if event.get("type") == "turn/end" and event.get("data", {}).get("error"):
                    reason = str(event["data"]["error"]).replace(args.api_key, "[local]")
                    print("Turn failed:", reason[:240])
        print(result.final_response)
        print(f"Recorded tool calls: {len(calls)}, tool results: {len(outcomes)}")
        if args.notes:
            names = [c["data"]["name"] for c in calls]
            print("Recorded operations:", names, "errors:", [bool(o["data"]["message"].get("isError")) for o in outcomes])
            if not (workspace / "summary.md").is_file():
                raise SystemExit("No summary file was created.")
            summary = (workspace / "summary.md").read_text(encoding="utf-8")
            if (names.count("write") != 1 or names.count("read") < 3 or names[-1] != "read"
                    or len(calls) != len(outcomes) or any(o["data"]["message"].get("isError") for o in outcomes)
                    or any(item not in text for text in (summary, result.final_response) for item in (marker, "23", "17"))):
                raise SystemExit("Summary or readback did not match the original notes.")
            print("PASS: both facts and the generated reference survived writing and readback.")
            return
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
