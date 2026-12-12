import pytest
from bridge_client import BridgeClient, api_root


@pytest.mark.parametrize("url", ["https://example.invalid", "http://someone@127.0.0.1:5000", "http://127.0.0.1:5000/other"])
def test_no_automatic_credentials_for_other_destinations(url):
    with pytest.raises(ValueError):
        BridgeClient(url)


def test_normalize_v1_and_refuse_implicit_redirects(monkeypatch):
    assert api_root("http://127.0.0.1:5000/v1/") == "http://127.0.0.1:5000"
    client = BridgeClient("http://127.0.0.1:5000/v1")
    assert not client.session.trust_env
    def redirected(*args, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert "Authorization" not in client.session.headers
        return type("Reply", (), {"status_code": 302})()
    monkeypatch.setattr(client.session, "request", redirected)
    with pytest.raises(ValueError, match="redirect"):
        with client:
            pytest.fail("Must not attach to redirect")


def test_no_catalog_replacement_from_stale_cache(monkeypatch):
    client = BridgeClient("http://127.0.0.1:5000")
    monkeypatch.setattr(client, "request", lambda *a, **k: {"data":[{"id":"test"}], "stale":True})
    with pytest.raises(ValueError, match="stale"):
        client.models()
