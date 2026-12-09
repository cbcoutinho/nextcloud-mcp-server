"""Name detection's settings: ``NER_MODEL``, ``NER_TIMEOUT_SECONDS``, ...
(env or settings file).

Shared by the document viewer's redaction and SAR export, so they live with
redaction rather than with the SAR plugin.
"""

from functools import cache
from typing import Any

from pydantic import BaseModel, Field

from nextcloud_mcp_server.plugin_api import gateway_v1_url, plugin_setting


class NerSettings(BaseModel):
    # NER model, addressed the gateway way (``<provider>/<model>``).
    ner_model: str = "local/urchade/gliner_multi_pii-v1"
    # Per-request budget. Export runs in the background, so this only needs to
    # cover one batch on the slowest backend (CPU GLiNER: ~570 chars/s). 0 would
    # give httpx2 no time budget: every NER call would time out.
    ner_timeout_seconds: float = Field(120.0, gt=0)
    # Texts (of up to 2,000 chars) per /v1/ner request. Small for CPU GLiNER,
    # which must finish a batch inside the gateway's own upstream timeout; raise
    # it (e.g. 32) on a GPU backend.
    ner_batch_size: int = Field(8, ge=1)
    # Minimum model confidence for a span to count as a person. Lower raises
    # recall at the cost of over-redaction, which is the safe direction for a
    # disclosure; 0.5 is GLiNER's customary operating point.
    ner_threshold: float = Field(0.5, gt=0, le=1)


@cache
def ner_settings() -> NerSettings:
    """Name detection's settings, read and validated once per process."""
    values = {name: plugin_setting(name.upper()) for name in NerSettings.model_fields}
    return NerSettings.model_validate(
        {k: v for k, v in values.items() if v is not None}
    )


def ner_endpoint(settings: Any) -> str | None:
    """``<gateway>/v1/ner``, or ``None`` without a gateway."""
    base = gateway_v1_url(settings)
    return f"{base}/ner" if base else None


def redaction_available(settings: Any) -> bool:
    """Whether names can be detected, i.e. an embedding gateway is configured."""
    return ner_endpoint(settings) is not None
