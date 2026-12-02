from __future__ import annotations

import json

from nexus_engine.services import chatgpt_browser_service as service


def _write_state(path, *, ready: bool) -> None:
    path.write_text(
        json.dumps(
            {
                "pid": 1234,
                "instance_id": "test-instance",
                "cdp_url": "http://127.0.0.1:9222",
                "ready": ready,
                "window_visible": False,
            }
        ),
        encoding="utf-8",
    )


def test_cdp_health_does_not_publish_service_before_owner_is_ready(
    tmp_path,
    monkeypatch,
):
    state_path = tmp_path / "chatgpt-browser.json"
    _write_state(state_path, ready=False)
    monkeypatch.setattr(service, "SERVICE_STATE_PATH", state_path)
    monkeypatch.setattr(service, "_pid_is_alive", lambda _pid: True)
    monkeypatch.setattr(service, "_cdp_is_ready", lambda _endpoint: True)

    status = service._read_browser_service_status()

    assert status["process_alive"] is True
    assert status["ready"] is False
    assert status["connected"] is False
    assert status["state"] == "starting"
    assert service.get_browser_service_endpoint() == ""


def test_ready_owner_publishes_healthy_cdp_endpoint(tmp_path, monkeypatch):
    state_path = tmp_path / "chatgpt-browser.json"
    _write_state(state_path, ready=True)
    monkeypatch.setattr(service, "SERVICE_STATE_PATH", state_path)
    monkeypatch.setattr(service, "_pid_is_alive", lambda _pid: True)
    monkeypatch.setattr(service, "_cdp_is_ready", lambda _endpoint: True)

    status = service._read_browser_service_status()

    assert status["ready"] is True
    assert status["connected"] is True
    assert service.get_browser_service_endpoint() == "http://127.0.0.1:9222"


def test_initialize_service_page_uses_commit_navigation():
    calls = []

    class Page:
        url = "about:blank"

        def goto(self, url, **kwargs):
            calls.append((url, kwargs))

    page = Page()

    class Context:
        pages = [page]

    service._initialize_service_page(Context())

    assert calls[0][0] == service.SERVICE_HOME_URL
    assert calls[0][1]["wait_until"] == "commit"


def test_restart_browser_service_preserves_window_visibility(monkeypatch):
    visibility = []
    monkeypatch.setattr(
        service,
        "_read_browser_service_status",
        lambda: {"window_visible": True},
    )
    monkeypatch.setattr(
        service,
        "stop_browser_service",
        lambda **_kwargs: {"process_alive": False},
    )
    monkeypatch.setattr(
        service,
        "start_browser_service",
        lambda **_kwargs: {"connected": True, "process_alive": True},
    )
    monkeypatch.setattr(
        service,
        "set_browser_service_window_visibility",
        lambda visible: visibility.append(visible) or {"connected": True},
    )

    status = service.restart_browser_service()

    assert status["connected"] is True
    assert visibility == [True]


def test_browser_service_recovery_loop_is_bounded(monkeypatch):
    runs = []
    waits = []
    errors = []
    monkeypatch.setattr(service, "SERVICE_MAX_RESTARTS", 2)
    monkeypatch.setattr(service, "SERVICE_RESTART_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(
        service,
        "run_browser_service",
        lambda: runs.append(True) or 1,
    )
    monkeypatch.setattr(
        service,
        "_wait_before_service_restart",
        lambda delay, attempt: waits.append((delay, attempt)) or True,
    )
    monkeypatch.setattr(service, "_write_last_error", errors.append)

    exit_code = service.run_browser_service_with_recovery()

    assert exit_code == 1
    assert len(runs) == 3
    assert waits == [(0.0, 1), (0.0, 2)]
    assert "hết 2 lần" in errors[0]
