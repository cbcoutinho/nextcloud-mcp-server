"""Conditional-write probe for an ``s3://`` Lance table (ADR-047).

Lance commits to ``s3://`` with put-if-absent and trusts the storage to
honour it. The probe checks that before a table is created: it creates a new
object under ``<table uri>/_probe/<random uuid>`` with ``IfNoneMatch="*"``,
then tries the same create again.
"""

from __future__ import annotations

import enum
import logging
import uuid
from typing import Any, Protocol

from nextcloud_mcp_server.lance_settings import S3Settings

logger = logging.getLogger(__name__)

_NO_CONDITIONAL = (
    "set LANCE_COMMIT=postgres with a version store (LANCE_VERSION_STORE_DSN "
    "or a PostgreSQL DATABASE_URL) to commit without them"
)


class ProbeOutcome(enum.Enum):
    HONOURS = "honours"
    IGNORES = "ignores"
    NOT_SUPPORTED = "not_supported"
    UNCLEAR = "unclear"


class ProbeFailed(RuntimeError):
    """The probe did not show that the storage honours conditional writes."""

    def __init__(self, outcome: ProbeOutcome, detail: str) -> None:
        self.outcome = outcome
        if outcome is ProbeOutcome.UNCLEAR:
            text = (
                "The conditional-write probe of LANCE_TABLE_URI gave no clear "
                f"answer ({detail}); no commit method was chosen and no table "
                "was created"
            )
        else:
            text = (
                f"The storage of LANCE_TABLE_URI {outcome.value.replace('_', ' ')} "
                f"conditional writes ({detail}): {_NO_CONDITIONAL}"
            )
        super().__init__(text)


class S3Client(Protocol):
    def put_object(self, **kwargs: Any) -> Any: ...
    def delete_object(self, **kwargs: Any) -> Any: ...


def split_uri(uri: str) -> tuple[str, str]:
    """``s3://bucket/a/b`` -> ``("bucket", "a/b")``."""
    rest = uri.strip().split("://", 1)[1]
    bucket, _sep, prefix = rest.partition("/")
    return bucket, prefix.strip("/")


def make_client(s3: S3Settings) -> S3Client:
    """A boto3 S3 client from the same settings and login as Lance's."""
    import boto3  # noqa: PLC0415 -- the lance extra only
    from botocore.config import Config  # noqa: PLC0415

    session = boto3.session.Session(
        aws_access_key_id=s3.access_key_id,
        aws_secret_access_key=s3.secret_access_key,
        region_name=s3.region,
    )
    config = Config(
        s3={"addressing_style": "path" if s3.path_style else "auto"},
        connect_timeout=10,
        read_timeout=30,
        retries={"max_attempts": 2},
    )
    return session.client("s3", endpoint_url=s3.endpoint, config=config)


def _status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status if isinstance(status, int) else None


def classify(client: S3Client, bucket: str, key: str) -> tuple[ProbeOutcome, str]:
    """Two creates of ``key``; the outcome and a short reason."""
    for attempt in (1, 2):
        try:
            client.put_object(Bucket=bucket, Key=key, Body=b"probe", IfNoneMatch="*")
        except Exception as exc:  # noqa: BLE001 -- every error is classified
            status = _status(exc)
            if status == 501:
                return ProbeOutcome.NOT_SUPPORTED, "HTTP 501"
            if attempt == 2 and status == 412:
                return ProbeOutcome.HONOURS, "second create refused with 412"
            shown = f"HTTP {status}" if status else type(exc).__name__
            return ProbeOutcome.UNCLEAR, f"create {attempt}: {shown}"
    return ProbeOutcome.IGNORES, "second create accepted"


def probe(table_uri: str, client: S3Client) -> ProbeOutcome:
    """Run the probe; return HONOURS or raise ``ProbeFailed``.

    Clean-up deletes only the object this call created, under its own random
    key, so a retry never deletes another object. A failed clean-up is
    logged and does not stop startup.
    """
    bucket, prefix = split_uri(table_uri)
    key = "/".join(p for p in (prefix, "_probe", str(uuid.uuid4())) if p)
    outcome, detail = classify(client, bucket, key)
    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception:  # noqa: BLE001 -- clean-up never stops startup
        logger.warning("Lance probe clean-up of its own object failed", exc_info=True)
    logger.info("Lance conditional-write probe: %s (%s)", outcome.value, detail)
    if outcome is not ProbeOutcome.HONOURS:
        raise ProbeFailed(outcome, detail)
    return outcome
