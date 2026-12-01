"""Shared task and result contracts compatible with Infinity Scraper."""

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, HttpUrl, computed_field


class EngineName(str, Enum):
    INFINITY_HTTP = "infinity_http"
    INFINITY_BROWSER = "infinity_browser"
    INFINITY_DOCUMENT = "infinity_document"
    SPECTRA_CHROME = "spectra_chrome"


class ExtractionTask(BaseModel):
    url: HttpUrl
    intent: str = "extract"
    preferred_engine: Optional[EngineName] = None
    session_id: Optional[str] = None
    max_chars: int = Field(default=100_000, ge=1, le=1_000_000)
    timeout_seconds: float = Field(default=30, gt=0, le=300)
    include_network: bool = False
    fields: Dict[str, str] = Field(default_factory=dict, max_length=100, description="Optional output field name to CSS selector map.")
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AttemptRecord(BaseModel):
    engine: EngineName
    status: str
    reason: Optional[str] = None
    detail: Optional[str] = None


class ExtractionFailure(BaseModel):
    category: str
    message: str
    retryable: bool = False
    suggested_engine: Optional[EngineName] = None


class UnifiedExtractionResult(BaseModel):
    url: str
    title: str = ""
    content: str = ""
    structured_data: Dict[str, Any] = Field(default_factory=dict)
    tables: List[Dict[str, Any]] = Field(default_factory=list)
    links: List[Dict[str, Any]] = Field(default_factory=list)
    images: List[Dict[str, Any]] = Field(default_factory=list)
    network_data: List[Dict[str, Any]] = Field(default_factory=list)
    requested_fields: List[str] = Field(default_factory=list)
    extracted_fields: Dict[str, Any] = Field(default_factory=dict)
    missing_fields: List[str] = Field(default_factory=list)
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    engine_used: Optional[EngineName] = None
    attempts: List[AttemptRecord] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    partial: bool = False
    failure: Optional[ExtractionFailure] = None

    @computed_field
    @property
    def quality_summary(self) -> Dict[str, Any]:
        requested = len(self.requested_fields)
        matched = max(0, requested - len(set(self.missing_fields))) if requested else sum(
            value is not None and (not isinstance(value, str) or bool(value.strip()))
            for value in self.extracted_fields.values()
        )
        return {
            "content_chars": len(self.content.strip()),
            "title_present": bool(self.title.strip()),
            "partial": self.partial,
            "requested_fields": requested,
            "matched_fields": matched,
            "missing_fields": len(self.missing_fields),
            "field_coverage": round(matched / requested, 3) if requested else None,
        }

    @classmethod
    def from_page_observation(cls, observation: Any) -> "UnifiedExtractionResult":
        """Normalize a Spectra ``PageObservation`` without importing its model."""
        text = getattr(observation, "visible_text_summary", "") or ""
        elements = getattr(observation, "interactive_elements", []) or []
        safe_forms = []
        for form in getattr(observation, "forms", []) or []:
            form_data = form.model_dump() if hasattr(form, "model_dump") else dict(form)
            safe_inputs = []
            for item in form_data.get("inputs", []):
                safe_item = dict(item)
                safe_item.pop("value", None)
                safe_inputs.append(safe_item)
            form_data["inputs"] = safe_inputs
            safe_forms.append(form_data)
        return cls(
            url=getattr(observation, "url", ""),
            title=getattr(observation, "title", "") or "",
            content=text,
            structured_data={
                "headings": [item.model_dump() if hasattr(item, "model_dump") else item for item in (getattr(observation, "headings", []) or [])],
                "forms": safe_forms,
                "interactive_elements": [
                    {
                        "ref_id": item.ref_id,
                        "role": item.role,
                        "name": item.name,
                        "tag_name": item.tag_name,
                        "is_disabled": item.is_disabled,
                    }
                    if hasattr(item, "ref_id")
                    else item
                    for item in elements
                ],
            },
            engine_used=EngineName.SPECTRA_CHROME,
            # Confidence stays unscored until a calibrated scoring policy exists.
            confidence=0.0,
            partial=not bool(text) or bool(getattr(observation, "visible_text_truncated", False)),
            failure=(
                ExtractionFailure(category="empty_content", message="The active tab returned no visible text.", suggested_engine=EngineName.INFINITY_BROWSER)
                if not text
                else ExtractionFailure(category="content_truncated", message="Spectra limited the visible text returned by the browser extension.", retryable=True, suggested_engine=EngineName.INFINITY_HTTP)
                if bool(getattr(observation, "visible_text_truncated", False))
                else None
            ),
        )
