"""Sync the live school catalog into an existing DSH desktop profile."""
import argparse
from bridge_client import BridgeClient, api_root, local_store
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


def sync_catalog(dsh_home, catalog, base_url, api_key, dry_run=False, wait_seconds=5, school_only=False):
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
        if school_only:
            providers.pop("scholarflow", None)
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
        if school_only:
            ids = {m["id"] for m in models}
            if "deepseek-pro" not in ids:
                raise ValueError("School DeepSeek is missing. Existing profile preserved.")
            if default is None:
                default = {"id": "agent-default-model", "config": {}}
                entries.append(default)
            selection = default["config"]
            if selection.get("provider") != PROVIDER or selection.get("model") not in ids:
                selection.update(provider=PROVIDER, model="deepseek-pro", reasoningEffort="high")
            policies[:] = [p for p in policies if not (isinstance(p, dict) and p.get("provider") == "scholarflow"
                                                      and p.get("model") == "scholarflow-auto")]
            for policy in policies:
                if policy.get("provider") == PROVIDER:
                    policy.update(summarizationProvider=PROVIDER, summarizationModel="deepseek-pro")
        content = {}
        for path, data in ((profile, entries), (credentials, store)):
            buffer = io.StringIO()
            yaml.dump(data, buffer)
            content[path] = buffer.getvalue()
        changes = [path for path in (credentials, profile) if content[path].encode("utf-8") != previous[path]]
        if not dry_run and changes:
            backup = home / "schoolapi-backups" / (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex())
            backup.mkdir(parents=True, mode=0o700)
            # The credential store is rolled back from memory, never copied to backups.
            for path in (profile,):
                target = backup / path.name
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(previous[path])
            committed = []
            try:
                for path in changes:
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
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--choose-home", action="store_true", help="Open a directory picker if the saved DSH home is unavailable")
    parser.add_argument("--school-only", action="store_true", help="Use the school for default and summary, remove former ScholarFlow route")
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
        with BridgeClient(args.base_url, args.api_key) as client:
            models = sync_catalog(home, client.models(), client.root, client.key,
                                  dry_run=args.dry_run, school_only=args.school_only)
        if not args.dry_run:
            state_dir = local_store().HOME
            policies = next(x["config"]["modelPolicies"] for x in YAML().load(home / "profiles/desktop/cordis.patch.yml")
                            if x.get("id") == "compaction-basic")
            metrics = {p["model"]: {k: p[k] for k in ("thresholdRatio", "retainRatio", "headroomTokens", "maxTokens") if k in p}
                       for p in policies if p.get("provider") == PROVIDER and "model" in p}
            state_dir.mkdir(parents=True, exist_ok=True)
            policy_path = state_dir / "policies.json"
            encoded = json.dumps(metrics, sort_keys=True)
            if not policy_path.exists() or policy_path.read_text(encoding="utf-8") != encoded:
                atomic_write(policy_path, encoded)
        if selected and not args.dry_run:
            settings["dsh_home"] = str(home.resolve())
            atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
        print(("Validated" if args.dry_run else "Updated") + f" {len(models)} school conversation models in DSH:")
        for model in models:
            print(model["id"] + "\t" + model["name"])
        print("Image generation models excluded. School-only routing enabled." if args.school_only else "Other DSH providers preserved.")
    except (OSError, ValueError, KeyError, YAMLError, requests.RequestException) as error:
        parser.exit(1, f"Model sync failed: {error}\n")


if __name__ == "__main__":
    main()
