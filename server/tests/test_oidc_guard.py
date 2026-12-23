"""Token binding: only tokens of the allowed OIDC clients get in."""

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from oidc_guard import (  # noqa: E402
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)

OWN = frozenset({"own-mcp"})


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------


class Issuer:
    """Stands in for requests.post against the introspection endpoint."""

    def __init__(self, responses):
        self.responses = responses
        self.seen = []

    def __call__(self, url, data=None, auth=None, timeout=None):
        self.seen.append(dict(data))
        status, body = self.responses[data["token"]]
        return types.SimpleNamespace(status_code=status, json=lambda: body)


def _ok(client_id):
    return (200, {"active": True, "client_id": client_id, "username": "alice"})


RESPONSES = {
    "tok-own": _ok("own-mcp"),
    "tok-app": _ok("own-app"),
    "tok-foreign": _ok("photo-app"),
    "tok-nofield": (200, {"active": True, "username": "alice"}),
    "tok-inactive": (200, {"active": False}),
    "tok-error": (500, {"active": True, "client_id": "own-mcp", "username": "alice"}),
}
DENIED = ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error")


@pytest.fixture
def load(monkeypatch, tmp_path):
    """Import a fresh main.py with its data directories in tmp_path."""

    def _load(allowed=None, oidc=True):
        # Keep the background loader from fetching a real model.
        fake = types.ModuleType("faster_whisper")
        fake.WhisperModel = lambda *a, **kw: object()
        monkeypatch.setitem(sys.modules, "faster_whisper", fake)
        monkeypatch.setenv("TRANSCRIPTS_DIR", str(tmp_path / "transcripts"))
        monkeypatch.setenv("AUDIO_DIR", str(tmp_path / "audio"))
        monkeypatch.setenv(
            "OIDC_INTROSPECTION_URL", "https://issuer.example/introspect" if oidc else ""
        )
        monkeypatch.setenv("OIDC_CLIENT_ID", "own-mcp")
        monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
        if allowed is None:
            monkeypatch.delenv("OIDC_ALLOWED_CLIENT_IDS", raising=False)
        else:
            monkeypatch.setenv("OIDC_ALLOWED_CLIENT_IDS", allowed)
        sys.modules.pop("main", None)
        main = importlib.import_module("main")
        issuer = Issuer(dict(RESPONSES))
        monkeypatch.setattr(main.requests, "post", issuer)
        (tmp_path / "transcripts" / ".tokens.json").write_text(
            json.dumps({"static-token": {"name": "t", "owner": "alice"}, "": "empty"})
        )
        return main, main.app.test_client(), issuer

    return _load


def _get(client, token):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return client.get("/api/jobs", headers=headers).status_code


def test_http_gate(load):
    _, client, issuer = load()
    assert _get(client, "tok-own") == 200
    assert _get(client, "static-token") == 200
    for bad in ("tok-app",) + DENIED:
        assert _get(client, bad) == 401, bad
    # neither refresh tokens nor missing/empty credentials reach the issuer
    before = len(issuer.seen)
    for bad in ("authelia_rt_xyz", "authelia_ac_xyz", "", None):
        assert _get(client, bad) == 401, bad
    assert len(issuer.seen) == before
    assert all(d.get("token_type_hint") == "access_token" for d in issuer.seen)


def test_two_allowed_clients(load):
    _, client, _ = load(allowed="own-mcp,own-app")
    assert _get(client, "tok-own") == 200
    assert _get(client, "tok-app") == 200
    assert _get(client, "tok-foreign") == 401


def test_cache_holds_accepted_tokens_only(load):
    main, client, issuer = load()
    for bad in DENIED:
        assert _get(client, bad) == 401, bad
        assert _get(client, bad) == 401, bad
    assert main._oidc_cache == {}
    assert len(issuer.seen) == 2 * len(DENIED)

    assert _get(client, "tok-own") == 200
    calls = len(issuer.seen)
    assert _get(client, "tok-own") == 200
    assert len(issuer.seen) == calls
    assert list(main._oidc_cache) == ["tok-own"]


def test_denial_is_not_remembered(load):
    _, client, issuer = load()
    assert _get(client, "tok-error") == 401
    issuer.responses["tok-error"] = _ok("own-mcp")
    assert _get(client, "tok-error") == 200


def test_without_oidc_only_static_tokens(load):
    _, client, issuer = load(oidc=False)
    assert _get(client, "tok-own") == 401
    assert _get(client, "static-token") == 200
    assert issuer.seen == []
