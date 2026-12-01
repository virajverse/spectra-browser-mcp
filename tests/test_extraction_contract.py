"""Tests for the cross-project extraction payload shape."""

from browser_qa.models.extraction import EngineName, UnifiedExtractionResult
from browser_qa.models.page import FormModel, PageObservation, SemanticElement
from browser_qa.browser.page_observer import PageObserver
from browser_qa.service import BrowserQAService


def test_page_observation_normalizes_to_shared_result():
    observation = PageObservation(
        url="https://example.test/account",
        title="Account",
        visible_text_summary="Account overview",
        headings=["Account"],
        interactive_elements=[SemanticElement(ref_id="@1", role="button", name="Save")],
        forms=[FormModel(form_ref_id="form_1", inputs=[{"name": "email", "value": "person@example.test"}])],
    )

    result = UnifiedExtractionResult.from_page_observation(observation)
    payload = result.model_dump(mode="json")

    assert payload["engine_used"] == EngineName.SPECTRA_CHROME.value
    assert payload["url"] == observation.url
    assert payload["content"] == "Account overview"
    assert payload["structured_data"]["interactive_elements"][0]["name"] == "Save"
    assert "value" not in payload["structured_data"]["forms"][0]["inputs"][0]
    assert payload["confidence"] == 0.0


def test_normalized_payload_accepts_infinity_wire_shape():
    payload = {
        "url": "https://example.test/",
        "title": "Example",
        "content": "Shared payload",
        "engine_used": "infinity_http",
        "attempts": [{"engine": "infinity_http", "status": "success"}],
    }
    parsed = UnifiedExtractionResult.model_validate(payload)
    assert parsed.engine_used == EngineName.INFINITY_HTTP
    assert parsed.attempts[0].status == "success"


def test_page_text_returns_normalized_and_truncated_payload(monkeypatch):
    service = BrowserQAService()
    observation = PageObservation(
        url="https://example.test/",
        title="Example",
        visible_text_summary="Long visible page text",
    )
    monkeypatch.setattr(service, "_require_extension", lambda: None)
    monkeypatch.setattr(service.extension_bridge, "inspect_page", lambda session_id: observation)

    result = service.page_text(max_chars=5)

    assert result["text"] == "Long "
    assert result["extraction"]["content"] == "Long "
    assert result["extraction"]["partial"] is True


def test_extension_observation_maps_page_text_and_form_schema(monkeypatch):
    service = BrowserQAService()
    payload_text = "Readable page text " * 1500
    monkeypatch.setattr(
        service.extension_bridge,
        "send_command_sync",
        lambda *args, **kwargs: {
            "url": "https://example.test/",
            "title": "Example",
            "text": payload_text,
            "text_length": 120000,
            "text_truncated": True,
            "interactive_elements": [{"ref_id": "@1", "role": "button", "name": "Submit", "tag": "button"}],
            "forms": [{"form_id": "form_1", "inputs": [{"ref_id": "@2", "name": "email", "type": "email"}]}],
        },
    )

    observation = service.extension_bridge.inspect_page()

    assert observation.visible_text_summary == payload_text
    assert observation.visible_text_length == 120000
    assert observation.visible_text_truncated is True
    assert observation.interactive_elements[0].selector == "[data-spectra-ref='@1']"
    assert observation.forms[0].inputs[0].input_type == "email"


def test_page_observer_reports_large_text_truncation_without_browser():
    class FakePage:
        url = "https://example.test/"

        def title(self):
            return "Example"

        def evaluate(self, script):
            assert r"replace(/\s+/g" in script
            return {
                "elements": [],
                "forms": [],
                "headings": [],
                "bodyText": "Visible content",
                "bodyTextLength": 120000,
                "bodyTextTruncated": True,
            }

    observation = PageObserver().inspect("test-session", FakePage())

    assert observation.visible_text_summary == "Visible content"
    assert observation.visible_text_length == 120000
    assert observation.visible_text_truncated is True
