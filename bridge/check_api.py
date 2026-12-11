"""Check connectivity and model discovery; --chat MODEL performs one live generation."""
import argparse
import os

import requests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--api-key", default=os.environ.get("SCHOOLAPI_LOCAL_KEY", "local-proxy"))
    parser.add_argument("--chat", metavar="MODEL", help="Perform one live chat (uses school quota)")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    headers = {"Authorization": "Bearer " + args.api_key}
    try:
        response = requests.get(base + "/health", timeout=10)
        response.raise_for_status()
        response = requests.get(base + "/v1/models", headers=headers, timeout=30)
        response.raise_for_status()
        models = response.json()["data"]
        if not models:
            raise ValueError("The school returned no models")
        print("API OK. School model list:")
        for model in models:
            print(f"{model['id']}\t{model.get('name', model['id'])}")
        response = requests.get(base + "/context", headers=headers, timeout=10)
        if response.ok:
            status = response.json()
            print(f"Local context budget: {status['context_window']:,} tokens; recommended compaction: {status['recommended_compaction_tokens']:,}.")
            print("This is a working budget; school hard limit is unverified. Usage may be estimated.")
            for model, usage in status.get("recent_requests", {}).items():
                print(f"{model}: latest input={usage['prompt_tokens']:,}, output={usage['completion_tokens']:,}; input source={usage['input_source']}")
        if args.chat:
            if args.chat not in {model["id"] for model in models}:
                parser.error("Use an exact model ID from the list above")
            if "image" in args.chat.lower():
                parser.error("Image generation is not implemented by this bridge")
            response = requests.post(base + "/v1/chat/completions", headers=headers, json={
                "model": args.chat, "messages": [{"role": "user", "content": "请只回复 SCHOOL_API_OK。"}],
                "max_tokens": 2048, "stream": False,
            }, timeout=(10, 180))
            response.raise_for_status()
            text = response.json()["choices"][0]["message"]["content"] or ""
            if "SCHOOL_API_OK" not in text:
                raise ValueError("The model did not return the expected confirmation")
            print(f"Live chat PASS: {args.chat} / {text.strip()}")
    except (requests.RequestException, KeyError, ValueError) as error:
        parser.exit(1, f"Check failed: {error}\n")


if __name__ == "__main__":
    main()
