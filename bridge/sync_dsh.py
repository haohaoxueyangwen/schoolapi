"""Sync the live school catalog into an existing DSH desktop profile."""
import argparse
import io
import json
import os
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import requests
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

ROOT = Path(__file__).resolve().parent
PROVIDER = "school-web"
RETIRED_PROVIDERS = {"school-deepseek-responses"}


def api_root(base_url):
    value = base_url.rstrip("/")
    return value[:-3] if value.endswith("/v1") else value


@contextmanager
def writer_lock(path, wait_seconds=5):
    # DSH withFileLock uses an exclusive <file>.lock containing "<pid>\n".
    lock = Path(str(path) + ".lock")
    record = f"{os.getpid()}\n"
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"DSH writer lock is occupied: {lock}. Close DSH and retry.")
            time.sleep(0.05)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(record)
        yield
    finally:
        # Do not remove a lock whose owner changed.
        if lock.exists() and lock.read_text(encoding="utf-8") == record:
            lock.unlink()


def atomic_write(path, content):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".schoolapi-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        for attempt in range(9):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 8:
                    raise
                time.sleep(min(0.02 * 2**attempt, 0.2))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def sync_catalog(dsh_home, catalog, base_url, api_key, dry_run=False, wait_seconds=5):
    home = Path(dsh_home).expanduser().resolve()
    profile = home / "profiles" / "desktop" / "cordis.patch.yml"
    credentials = home / ".credentials.yaml"
    if not profile.is_file() or not credentials.is_file():
        raise ValueError("Select the existing DSH data directory containing profiles/desktop/cordis.patch.yml and .credentials.yaml")
    models = []
    for model in catalog:
        model_id = model.get("id")
        if not isinstance(model_id, str) or not model_id or "image" in model_id.lower():
            continue
        models.append({"id": model_id, "name": "学校 " + (model.get("name") or model_id),
                       "maxTokens": 8192, "input": ["text"],
                       "contextWindow": model.get("context_window") if type(model.get("context_window")) is int and model["context_window"] >= 32768 else 524288})
        if model.get("supports_thinking"):
            models[-1]["reasoningEfforts"] = {"off": "none", "high": "high"}
    if not models:
        raise ValueError("The school returned no conversation models; configuration was not changed")
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 120
    with ExitStack() as stack:
        for path in sorted((profile, credentials)):
            stack.enter_context(writer_lock(path, wait_seconds))
        previous = {path: path.read_bytes() for path in (profile, credentials)}
        entries = yaml.load(previous[profile].decode("utf-8-sig"))
        store = yaml.load(previous[credentials].decode("utf-8-sig"))
        if not isinstance(entries, list):
            raise ValueError("Unsupported DSH profile format")
        entry = next((item for item in entries if isinstance(item, dict) and item.get("id") == "llm-pi-ai"), None)
        if entry is None or not isinstance(entry.get("config", {}), dict):
            raise ValueError("The DSH profile must contain an llm-pi-ai configuration")
        if not isinstance(store, dict) or not isinstance(store.get("version"), int):
            raise ValueError("Unsupported DSH credential store format")
        refs = store.setdefault("refs", {})
        if not isinstance(refs, dict):
            raise ValueError("Unsupported DSH credential references format")
        providers = entry.setdefault("config", {}).setdefault("providers", {})
        if not isinstance(providers, dict):
            raise ValueError("Unsupported DSH providers format")
        providers[PROVIDER] = {
            "displayName": "学校 GenAI（Responses）", "api": "openai-responses",
            "apiKeyEnv": "SCHOOLAPI_LOCAL_KEY", "baseURL": api_root(base_url) + "/v1",
            "retryPolicy": {"mode": "normal", "maxRetries": 0}, "models": models,
            "streamIdleTimeoutMs": 900000, "reasoning": "high",
            "compat": {"supportsDeveloperRole": False, "supportsStrictMode": True,
                       "supportsLongCacheRetention": False},
        }
        for retired in RETIRED_PROVIDERS:
            providers.pop(retired, None)
        refs["SCHOOLAPI_LOCAL_KEY"] = api_key
        compaction = next((item for item in entries if isinstance(item, dict) and item.get("id") == "compaction-basic"), None)
        if compaction is None:
            compaction = {"id": "compaction-basic", "name": "@deepseek-ai/dsh-compaction-basic", "config": {}}
            entries.append(compaction)
        settings = compaction.setdefault("config", {})
        if not isinstance(settings, dict) or not isinstance(settings.get("modelPolicies", []), list):
            raise ValueError("Unsupported DSH compaction configuration")
        settings.setdefault("auto", True)
        policies = settings.setdefault("modelPolicies", [])
        for policy in list(policies):
            if isinstance(policy, dict) and policy.get("provider") in RETIRED_PROVIDERS:
                if not any(isinstance(other, dict) and other.get("provider") == PROVIDER
                           and other.get("model") == policy.get("model") for other in policies):
                    policies.append({**policy, "provider": PROVIDER})
                policies.remove(policy)
        for model in models:
            if not any(isinstance(policy, dict) and policy.get("provider") == "school-web"
                       and policy.get("model") == model["id"] for policy in policies):
                policies.append({"provider": "school-web", "model": model["id"], "thresholdRatio": .7,
                                 "headroomTokens": 16384, "retainRatio": .2, "maxTokens": 8192})
        default = next((item for item in entries if isinstance(item, dict) and item.get("id") == "agent-default-model"), None)
        if default and isinstance(default.get("config"), dict):
            selection = default["config"]
            if selection.get("provider") in RETIRED_PROVIDERS:
                selection["provider"] = PROVIDER
            supported = {item["id"] for item in models if "reasoningEfforts" in item}
            if selection.get("provider") == "school-web" and selection.get("model") in supported:
                if selection.get("reasoningEffort") is None:
                    selection["reasoningEffort"] = "high"
        content = {}
        for path, data in ((profile, entries), (credentials, store)):
            buffer = io.StringIO()
            yaml.dump(data, buffer)
            content[path] = buffer.getvalue()
        if not dry_run:
            backup = home / "schoolapi-backups" / (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex())
            backup.mkdir(parents=True, mode=0o700)
            for path in (profile, credentials):
                target = backup / path.name
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(previous[path])
            committed = []
            try:
                for path in (credentials, profile):
                    atomic_write(path, content[path])
                    committed.append(path)
            except OSError:
                for path in reversed(committed):
                    atomic_write(path, previous[path])
                raise
    return models


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsh-home", help="DSH data directory; overrides DSH_HOME and settings.local.json")
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--api-key", default=os.environ.get("SCHOOLAPI_LOCAL_KEY", "local-proxy"))
    parser.add_argument("--choose-home", action="store_true", help="Open a directory picker if the saved DSH home is unavailable")
    parser.add_argument("--dry-run", action="store_true", help="Validate the resulting configuration without writing it")
    args = parser.parse_args()
    try:
        settings_path = ROOT / "settings.local.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8-sig")) if settings_path.exists() else {}
        home = Path(args.dsh_home or os.environ.get("DSH_HOME") or settings.get("dsh_home") or "~/.dsh").expanduser()
        selected = False
        if args.choose_home and not (home / "profiles/desktop/cordis.patch.yml").is_file():
            import tkinter as tk
            from tkinter import filedialog
            window = tk.Tk()
            window.withdraw()
            try:
                chosen = filedialog.askdirectory(title="选择 DSH 数据目录（包含 profiles 和 .credentials.yaml）", parent=window)
            finally:
                window.destroy()
            if not chosen:
                parser.exit(1, "DSH directory selection cancelled.\n")
            home, selected = Path(chosen), True
        response = requests.get(api_root(args.base_url) + "/v1/models",
                                headers={"Authorization": "Bearer " + args.api_key}, timeout=30)
        response.raise_for_status()
        models = sync_catalog(home, response.json()["data"], args.base_url, args.api_key, dry_run=args.dry_run)
        if selected and not args.dry_run:
            settings["dsh_home"] = str(home.resolve())
            atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
        print(("Validated" if args.dry_run else "Updated") + f" {len(models)} school conversation models in DSH:")
        for model in models:
            print(model["id"] + "\t" + model["name"])
        print("Image generation models are excluded. Other DSH providers and credentials are preserved.")
    except (OSError, ValueError, KeyError, YAMLError, requests.RequestException) as error:
        parser.exit(1, f"Model sync failed: {error}\n")


if __name__ == "__main__":
    main()
