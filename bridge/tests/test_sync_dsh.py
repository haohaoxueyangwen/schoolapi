import json
from pathlib import Path

import pytest
from ruamel.yaml import YAML

import sync_dsh

CATALOG = [{"id": "deepseek-pro", "name": "DeepSeek", "supports_thinking": True}, {"id": "GPT-Image-2", "name": "Image"}]


@pytest.fixture
def dsh_home(tmp_path):
    profile = tmp_path / "profiles/desktop/cordis.patch.yml"
    profile.parent.mkdir(parents=True)
    profile.write_text("# user's original provider\n- id: llm-pi-ai\n  config:\n    providers:\n      existing:\n        baseURL: 'http://localhost:8897/v1'\n- id: another-plugin\n  config: {enabled: true}\n", encoding="utf-8")
    (tmp_path / ".credentials.yaml").write_text("# existing private store\nversion: 1\nrecords: {untouched: {kind: api-key}}\nrefs: {EXISTING_KEY: original-secret}\n", encoding="utf-8")
    return tmp_path


def test_sync_preserves_other_providers_secrets_and_comments(dsh_home):
    models = sync_dsh.sync_catalog(dsh_home, CATALOG, "http://127.0.0.1:5000/", "local-key")
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    credentials = dsh_home / ".credentials.yaml"
    yaml = YAML()
    entries = yaml.load(profile)
    store = yaml.load(credentials)
    assert len(models) == 1 and models[0]["id"] == "deepseek-pro"
    assert models[0]["contextWindow"] == 524288
    providers = entries[0]["config"]["providers"]
    assert providers["existing"]["baseURL"] == "http://localhost:8897/v1"
    assert entries[1]["id"] == "another-plugin"
    assert providers["school-web"]["baseURL"] == "http://127.0.0.1:5000/v1"
    assert providers["school-web"]["api"] == "openai-responses"
    assert providers["school-web"]["streamIdleTimeoutMs"] == 900000
    assert store["refs"] == {"EXISTING_KEY": "original-secret", "SCHOOLAPI_LOCAL_KEY": "local-key"}
    assert store["records"]["untouched"]["kind"] == "api-key"
    assert "# user's original provider" in profile.read_text(encoding="utf-8")
    assert "# existing private store" in credentials.read_text(encoding="utf-8")
    backups = list((dsh_home / "schoolapi-backups").iterdir())
    assert len(backups) == 1 and "school-web" not in (backups[0] / profile.name).read_text(encoding="utf-8")


def test_dry_run_never_changes_configuration(dsh_home):
    before = {p: p.read_bytes() for p in dsh_home.rglob("*") if p.is_file()}
    sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key", dry_run=True)
    assert before == {p: p.read_bytes() for p in dsh_home.rglob("*") if p.is_file()}


def test_invalid_store_cannot_partially_change_profile(dsh_home):
    credentials = dsh_home / ".credentials.yaml"
    credentials.write_text("version: 1\nrefs: []\n", encoding="utf-8")
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    before = profile.read_bytes()
    with pytest.raises(ValueError, match="references"):
        sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key")
    assert profile.read_bytes() == before
    assert not list(dsh_home.rglob("*.lock"))


def test_dsh_writer_lock_is_respected(dsh_home):
    credentials = dsh_home / ".credentials.yaml"
    lock = Path(str(credentials) + ".lock")
    lock.write_text("12345\n", encoding="utf-8")
    before = credentials.read_bytes()
    with pytest.raises(TimeoutError):
        sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key", wait_seconds=0)
    assert credentials.read_bytes() == before
    assert lock.read_text(encoding="utf-8") == "12345\n"


def test_failed_profile_commit_restores_credentials(dsh_home, monkeypatch):
    credentials = dsh_home / ".credentials.yaml"
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    before = {path: path.read_bytes() for path in (profile, credentials)}
    original_write = sync_dsh.atomic_write

    def fail_profile(path, content):
        if path == profile:
            raise PermissionError("blocked")
        original_write(path, content)

    monkeypatch.setattr(sync_dsh, "atomic_write", fail_profile)
    with pytest.raises(PermissionError):
        sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key")
    assert {path: path.read_bytes() for path in before} == before


def test_image_only_catalog_does_not_replace_conversation_models(dsh_home):
    with pytest.raises(ValueError, match="no conversation models"):
        sync_dsh.sync_catalog(dsh_home, CATALOG[1:], "http://localhost:5000", "key")


def test_thinking_default_is_scoped_to_supported_school_selection(dsh_home):
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    with profile.open("a", encoding="utf-8") as handle:
        handle.write("- id: agent-default-model\n  config: {provider: school-web, model: deepseek-pro}\n")
    models = sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key")
    entries = YAML().load(profile)
    default = next(item for item in entries if item["id"] == "agent-default-model")
    assert default["config"]["reasoningEffort"] == "high"
    assert models[0]["reasoningEfforts"] == {"off": "none", "high": "high"}
    assert entries[0]["config"]["providers"]["school-web"]["reasoning"] == "high"


def test_context_policy_keeps_other_routes_and_existing_preferences(dsh_home):
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    with profile.open("a", encoding="utf-8") as handle:
        handle.write("- id: compaction-basic\n  config:\n    auto: false\n    modelPolicies:\n      - {provider: other, model: existing, thresholdRatio: 0.5}\n")
    sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key")
    sync_dsh.sync_catalog(dsh_home, CATALOG, "http://localhost:5000", "key")
    entry = next(item for item in YAML().load(profile) if item["id"] == "compaction-basic")
    assert entry["config"]["auto"] is False
    policies = entry["config"]["modelPolicies"]
    assert len(policies) == 2 and policies[0]["provider"] == "other"
    school = policies[1]
    assert school == {"provider": "school-web", "model": "deepseek-pro", "thresholdRatio": .7,
                      "headroomTokens": 16384, "retainRatio": .2, "maxTokens": 8192}


def test_unifies_old_routes_and_keeps_model_choice_and_custom_policy(dsh_home):
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    yaml = YAML()
    rows = yaml.load(profile)
    providers = rows[0]["config"]["providers"]
    providers["school-web"] = {"api": "anthropic-messages"}
    providers["school-deepseek-responses"] = {"api": "openai-responses"}
    rows.extend([
        {"id": "agent-default-model", "config": {"provider": "school-deepseek-responses", "model": "deepseek-pro", "reasoningEffort": "off"}},
        {"id": "compaction-basic", "config": {"modelPolicies": [{"provider": "school-deepseek-responses", "model": "deepseek-pro", "thresholdRatio": .55}]}},
    ])
    with profile.open("w", encoding="utf-8") as handle: yaml.dump(rows, handle)
    models = sync_dsh.sync_catalog(dsh_home, CATALOG + [{"id": "qwen-instruct", "name": "Qwen"}], "http://localhost:5000/v1/", "key")
    rows = yaml.load(profile)
    providers = rows[0]["config"]["providers"]
    assert "school-deepseek-responses" not in providers
    assert providers["school-web"]["api"] == "openai-responses"
    assert providers["school-web"]["baseURL"] == "http://localhost:5000/v1"
    assert [m["id"] for m in models] == ["deepseek-pro", "qwen-instruct"]
    assert next(r["config"] for r in rows if r["id"] == "agent-default-model") == {"provider": "school-web", "model": "deepseek-pro", "reasoningEffort": "off"}
    policies = next(r["config"] for r in rows if r["id"] == "compaction-basic")["modelPolicies"]
    assert policies[0] == {"provider": "school-web", "model": "deepseek-pro", "thresholdRatio": .55}
    assert not any(p["provider"] == "school-deepseek-responses" for p in policies)


def test_school_only_route_and_safe_backup(dsh_home):
    profile = dsh_home / "profiles/desktop/cordis.patch.yml"
    with profile.open("a", encoding="utf-8") as handle:
        handle.write("- id: agent-default-model\n  config: {provider: scholarflow, model: scholarflow-auto}\n")
    for _ in range(2):
        sync_dsh.sync_catalog(dsh_home, CATALOG, "http://127.0.0.1:5000", "local-key", school_only=True)
    entries = YAML().load(profile)
    default = next(i["config"] for i in entries if i["id"] == "agent-default-model")
    assert default["provider"] == "school-web" and default["model"] == "deepseek-pro"
    compaction = next(i["config"] for i in entries if i["id"] == "compaction-basic")
    assert all(p["summarizationProvider"] == "school-web" for p in compaction["modelPolicies"])
    assert all(p["provider"] != "scholarflow" for p in compaction["modelPolicies"])
    assert not list((dsh_home / "schoolapi-backups").rglob(".credentials.yaml"))
    assert len(list((dsh_home / "schoolapi-backups").iterdir())) == 1
