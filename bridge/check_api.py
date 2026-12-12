"""Check SchoolAPI without generating an answer unless --chat is specified."""
import argparse
import requests
from bridge_client import BridgeClient


def show_activity(client):
    state = client.request("GET", "/diagnostics")
    for lane in ("chat", "translation"):
        queue = client.live["queues"][lane]
        print(f"{lane}: busy={queue['busy']} queued={queue['queued']}")
        for row in state["active"]:
            if row["lane"] == lane:
                print(f"  active {row['phase']} {row['elapsed_ms']} ms")
        recent = [row for row in state["recent"] if row["lane"] == lane]
        for row in recent[:3]:
            print(f"  {row.get('model', '-')} {row['result']} "
                  f"queue={row.get('admitted_ms', '-')} first_text={row.get('first_text_ms', '-')} "
                  f"total={row['elapsed_ms']} ms")
    cache = state["cache"]
    print(f"History cache: {cache['entries']}/{cache['capacity']} responses, {cache['bytes']:,} bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--api-key")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--chat", metavar="MODEL", help="Perform one generation using school quota")
    mode.add_argument("--offline", action="store_true", help="Inspect only local queues and history")
    args = parser.parse_args()
    try:
        with BridgeClient(args.base_url, args.api_key) as client:
            print("SchoolAPI", client.live["version"], "listening")
            if client.live.get("protocol") == 1:
                show_activity(client)
            if args.offline:
                return
            client.request("GET", "/ready")
            models = client.models()
            print("School catalog ready:")
            for model in models:
                print(f"{model['id']}\t{model.get('name', model['id'])}")
            status = client.request("GET", "/context", params={"model": args.chat or "deepseek-pro"})
            print(f"Local budget: {status['context_window']:,} tokens. School limit unverified.")
            print(f"{status['model']} compaction: {status['recommended_compaction_tokens']:,} "
                  f"({status['policy_source']})")
            if args.chat:
                if args.chat not in {m["id"] for m in models}:
                    parser.error("Use an exact model ID from the list above")
                result = client.request("POST", "/v1/responses", json={
                    "model": args.chat, "input": "请只回复 SCHOOL_API_OK。", "store": False,
                    "max_output_tokens": 2048}, timeout=(10, 210))
                text = "".join(p.get("text", "") for item in result["output"] for p in item.get("content", []))
                if result["status"] != "completed" or "SCHOOL_API_OK" not in text:
                    raise ValueError("The school model did not confirm the test")
                print(f"Live Responses PASS: {args.chat}")
    except (requests.RequestException, OSError, KeyError, ValueError) as error:
        parser.exit(1, f"Check failed: {error}\n")


if __name__ == "__main__":
    main()
