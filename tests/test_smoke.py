"""Offline smoke checks for extension session routing and navigation scope."""

from browser_qa.service import BrowserQAService


class FakeExtensionBridge:
    def __init__(self, connected=True, attach_error=None):
        self.connected = connected
        self.attach_error = attach_error
        self.navigations = []

    def is_connected(self):
        return self.connected

    def navigate(self, url):
        self.navigations.append(url)
        return {"url": url}

    def attach_tab(self, tab_id):
        if self.attach_error:
            raise self.attach_error
        return {"tab_id": tab_id}


def test_extension_smoke_and_origin_scope(monkeypatch):
    service = BrowserQAService()
    bridge = FakeExtensionBridge()
    monkeypatch.setattr(service, "extension_bridge", bridge)

    created = service.session_create(
        session_id="smoke-offline",
        browser_target="extension",
        target_origin="https://docs.python.org/",
    )
    assert created["success"] is True
    assert created["state"] == "active"

    blocked = service.browser_navigate("https://outside.example/", "smoke-offline")
    assert blocked["success"] is False
    assert blocked["blocked"] is True
    assert bridge.navigations == []

    allowed = service.browser_navigate("https://docs.python.org/3/", "smoke-offline")
    assert allowed["success"] is True
    assert bridge.navigations == ["https://docs.python.org/3/"]


def test_failed_extension_tab_attach_does_not_leave_session(monkeypatch):
    service = BrowserQAService()
    bridge = FakeExtensionBridge(attach_error=RuntimeError("simulated attach failure"))
    monkeypatch.setattr(service, "extension_bridge", bridge)

    result = service.session_create(
        session_id="attach-failure",
        browser_target="extension",
        tab_id="12345",
    )

    assert result["success"] is False
    assert "simulated attach failure" in result["error"]
    assert service.session_mgr.get_session("attach-failure") is None
