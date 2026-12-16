"""Thin mail client via Anclora Identity's internal app-mail relay."""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from config import get_settings

logger = logging.getLogger(__name__)


def enabled() -> bool:
    settings = get_settings()
    return bool(settings.anclora_identity_issuer_url.strip() and settings.anclora_identity_mail_secret.strip())


async def send(
    template: str,
    to: str,
    locale: str = "es",
    *,
    url: Optional[str] = None,
    subject_name: Optional[str] = None,
) -> bool:
    """Send an application email through Anclora Identity; fail-closed if unconfigured."""
    settings = get_settings()
    issuer = settings.anclora_identity_issuer_url.strip().rstrip("/")
    secret = settings.anclora_identity_mail_secret.strip()
    client_id = settings.anclora_identity_mail_client_id.strip() or "tableextractor"
    if not issuer or not secret:
        return False

    payload: dict[str, str] = {"template": template, "to": to, "locale": "en" if locale == "en" else "es"}
    if url:
        payload["url"] = url
    if subject_name:
        payload["subjectName"] = subject_name[:160]

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(
                f"{issuer}/internal/app-mail/{client_id}",
                headers={"Authorization": f"Bearer {secret}"},
                json=payload,
            )
            return res.status_code < 400
    except httpx.HTTPError as exc:
        logger.warning("app_mail send failed: %s", type(exc).__name__)
        return False
