"""Plan 0080 W1.6 — push envelope v1, live activities, public mode, fly.io and edge hook URLs.

Markers: all contracts here land in W7
(``xfail(strict=False, reason="green after W7")``); W7.R removes them.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from support.chat import ok
from support.http_app import running_app
from support.repo import repo_root
from support.routines import open_rpc, rpc

W7 = pytest.mark.xfail(strict=False, reason="green after W7")


@W7
def test_fly_toml_volume_allowed_hosts_health() -> None:
    doc = tomllib.loads((repo_root() / "deploy" / "fly.toml").read_text(encoding="utf-8"))
    app = doc["app"]
    assert isinstance(app, str) and app and "<" not in app and ">" not in app
    env = doc.get("env", {})
    assert env.get("SEVN_ALLOWED_HOSTS") == f"{app}.fly.dev"
    mounts = doc.get("mounts")
    assert isinstance(mounts, list)
    assert any(
        item.get("source") == "sevn_data" and item.get("destination") == "/data" for item in mounts
    )
    service = doc["http_service"]
    assert service["internal_port"] == 8787
    assert service["force_https"] is True
    checks = service["checks"]
    assert any(check.get("path") == "/health" for check in checks)
    # Public fly hosts serve only /health and /hooks/*; the app refuses public WSS.
    assert "ws" not in json.dumps(doc).lower() or "public_mode" in json.dumps(doc).lower()


@W7
def test_public_mode_serves_only_health_and_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n[http]\nhost = "127.0.0.1"\nport = 8787\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SEVN_PUBLIC_MODE", "1")
    with running_app(tmp_path, monkeypatch) as (_app, _token, client):
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert client.get("/").status_code == 404
        assert client.get("/ws").status_code == 404
        assert client.get("/auth/login").status_code == 404
        # The webhook route is still reachable (missing headers → 401 from the route).
        hook = client.post("/hooks/unknown-route", content=b"{}")
        assert hook.status_code == 401
        assert hook.json() == {"error": "invalid_signature"}


@W7
def test_routines_return_public_hook_url_when_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n[http]\nhost = "127.0.0.1"\nport = 8787\n\n'
        '[edge]\nurl = "https://edge.example"\n',
        encoding="utf-8",
    )
    with running_app(tmp_path, monkeypatch) as (_app, token, client):
        with client.websocket_connect("/ws") as ws:
            open_rpc(ws, token)
            bot = ok(rpc(ws, "bots.create", name="Hook host"))
            created = ok(
                rpc(
                    ws,
                    "routines.create",
                    bot_id=bot["id"],
                    name="Hook",
                    text="Review this delivery.",
                    trigger_kind="webhook",
                )
            )
        host_id = client.get("/health").json()["host_id"]
        route_id = created["route_id"]
        assert created["hook_url"] == f"http://127.0.0.1:8787/hooks/{route_id}"
        assert created["hook_public_url"] == f"https://edge.example/v1/hooks/{host_id}/{route_id}"
        assert created["secret"]
