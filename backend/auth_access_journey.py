"""Access journey (requests, approvals, operator API, and activation) for TableExtract."""

from __future__ import annotations

import hmac
import secrets
import time
from datetime import datetime, timezone
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import auth_app_mail as app_mail
from auth import _new_session, _public_user, _require_admin
from config import get_settings
from db.models import AuthAccessRequestRow, InvitationRow, UserRow
from db.repositories import auth as auth_repo
from db.repositories import users
from db.session import get_db
from models import User

access_journey_router = APIRouter(prefix="/api/auth", tags=["auth", "access-journey"])

GENERIC_RECEIVED = {"status": "received"}


class _RateLimits:
    def __init__(self) -> None:
        self._hits: dict[str, list[float]] = {}

    def is_limited(self, key: str, limit: int, window: float) -> bool:
        now = time.time()
        hits = [t for t in self._hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            self._hits[key] = hits
            return True
        hits.append(now)
        self._hits[key] = hits
        return False


_limits = _RateLimits()


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def _clean_email(value: str) -> Optional[str]:
    email = (value or "").strip().lower()
    return email if 3 < len(email) <= 254 and "@" in email and " " not in email else None


def _locale(value: Optional[str]) -> str:
    return "en" if (value or "").lower().startswith("en") else "es"


def _activation_link(raw_token: str) -> str:
    frontend = get_settings().frontend_url.rstrip("/")
    return f"{frontend}/activate?token={raw_token}"


def _notification_recipients() -> list[str]:
    raw = get_settings().access_request_notify_emails
    return [e for e in (_clean_email(x) for x in raw.split(",")) if e and not e.endswith(".local")]


class AccessRequestIn(BaseModel):
    email: str
    display_name: Optional[str] = None
    message: Optional[str] = None
    locale: Optional[str] = None
    external_ref: Optional[str] = None


class ActivateIn(BaseModel):
    token: str
    name: Optional[str] = None
    password: str


class OperatorInviteIn(BaseModel):
    email: str
    locale: Optional[str] = None
    suppress_mail: bool = False


async def submit_access_request(
    db: AsyncSession,
    email: str,
    display_name: Optional[str],
    message: Optional[str],
    locale: Optional[str],
    external_ref: Optional[str] = None,
) -> None:
    address = _clean_email(email)
    if not address:
        return
    lang = _locale(locale)
    existing_user = await users.get_by_email(db, address)
    active_inv = await auth_repo.get_active_invitation_for_email(db, address)
    if (existing_user and existing_user.status == "active") or active_inv:
        await auth_repo.audit(db, event="access_request_ignored", email=address, metadata={"reason": "already_known"})
        await db.commit()
        return

    open_req = await db.scalar(
        select(AuthAccessRequestRow).where(
            AuthAccessRequestRow.email == address,
            AuthAccessRequestRow.status == "pending",
        )
    )
    if open_req:
        return

    req = AuthAccessRequestRow(
        id=f"req_{secrets.token_hex(12)}",
        email=address,
        display_name=(display_name or "").strip()[:160] or None,
        message=(message or "").strip()[:1000] or None,
        locale=lang,
        status="pending",
        external_ref=(external_ref or "").strip()[:120] or None,
    )
    db.add(req)
    await auth_repo.audit(db, event="access_requested", email=address)
    await db.commit()

    await app_mail.send("access_request_received", address, lang)
    who = f"{req.display_name} <{address}>" if req.display_name else address
    for admin_email in _notification_recipients():
        await app_mail.send("access_request_owner", admin_email, "es", subject_name=who)


async def decide_access_request(
    db: AsyncSession,
    request_id: str,
    approve: bool,
    decided_by: str,
) -> AuthAccessRequestRow:
    row = await db.get(AuthAccessRequestRow, request_id)
    if not row or row.status != "pending":
        raise LookupError("not_found")
    now = datetime.now(timezone.utc)
    row.status = "approved" if approve else "rejected"
    row.decided_by = decided_by
    row.decided_at = now
    if approve:
        existing_user = await users.get_by_email(db, row.email)
        if existing_user and existing_user.status == "active":
            raise ValueError("already_active")
        _, raw = await auth_repo.create_invitation(
            db,
            email=row.email,
            created_by=decided_by,
            ttl_hours=get_settings().auth_invitation_ttl_hours,
        )
        await auth_repo.audit(
            db,
            event="access_request_approved",
            email=row.email,
            metadata={"request_id": row.id, "decided_by": decided_by},
        )
        await db.commit()
        await app_mail.send("access_approved", row.email, row.locale, url=_activation_link(raw))
    else:
        await auth_repo.audit(
            db,
            event="access_request_rejected",
            email=row.email,
            metadata={"request_id": row.id, "decided_by": decided_by},
        )
        await db.commit()
        await app_mail.send("access_rejected", row.email, row.locale)
    return row


async def invite_directly(db: AsyncSession, email: str, locale: Optional[str], created_by: str) -> bool:
    address = _clean_email(email)
    if not address:
        raise ValueError("invalid_email")
    existing_user = await users.get_by_email(db, address)
    if existing_user and existing_user.status == "active":
        raise ValueError("already_active")
    _, raw = await auth_repo.create_invitation(
        db,
        email=address,
        created_by=created_by,
        ttl_hours=get_settings().auth_invitation_ttl_hours,
    )
    await auth_repo.audit(
        db,
        event="invitation_created",
        email=address,
        metadata={"created_by": created_by},
    )
    await db.commit()
    return await app_mail.send("access_approved", address, _locale(locale), url=_activation_link(raw))


@access_journey_router.post("/access-requests", status_code=202)
async def create_access_request(body: AccessRequestIn, request: Request, db: AsyncSession = Depends(get_db)):
    ip = _client_ip(request)
    email_hash = auth_repo.hash_token((body.email or "").strip().lower())
    if not (_limits.is_limited(f"ar:ip:{ip}", 8, 900) or _limits.is_limited(f"ar:em:{email_hash}", 3, 3600)):
        await submit_access_request(
            db,
            body.email,
            body.display_name,
            body.message,
            body.locale,
            body.external_ref,
        )
    return GENERIC_RECEIVED


@access_journey_router.get("/activation/validate")
async def validate_activation(token: str, db: AsyncSession = Depends(get_db)):
    invitation = await auth_repo.get_invitation(db, token)
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitación no válida o caducada.")
    return {"valid": True, "email": invitation.email, "expires_at": invitation.expires_at.isoformat()}


@access_journey_router.post("/activate")
async def activate_account(payload: ActivateIn, response: Response, db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    if len(payload.password) < settings.auth_password_min_length:
        raise HTTPException(
            status_code=422,
            detail=f"La contraseña debe tener al menos {settings.auth_password_min_length} caracteres.",
        )
    invitation = await auth_repo.get_invitation(db, payload.token)
    if not invitation:
        raise HTTPException(status_code=400, detail="Invitación no válida o caducada.")
    if await users.get_by_email(db, invitation.email):
        raise HTTPException(status_code=400, detail="La cuenta ya está activada.")
    row = await users.upsert(
        db,
        user_id=f"user_{secrets.token_hex(12)}",
        email=invitation.email,
        name=(payload.name or "").strip() or invitation.email,
    )
    await auth_repo.set_password(
        db,
        row.user_id,
        bcrypt.hashpw(payload.password.encode(), bcrypt.gensalt()).decode(),
    )
    invitation.accepted_at = datetime.now(timezone.utc)
    await _new_session(db, response, row.user_id)
    await auth_repo.audit(db, event="activation_succeeded", email=row.email, user_id=row.user_id)
    await db.commit()
    return _public_user(row)


@access_journey_router.get("/access-requests")
async def admin_list_requests(
    status: Optional[str] = "pending",
    admin: User = Depends(_require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AuthAccessRequestRow).order_by(AuthAccessRequestRow.created_at.desc())
    if status in ("pending", "approved", "rejected"):
        stmt = stmt.where(AuthAccessRequestRow.status == status)
    rows = (await db.scalars(stmt)).all()
    return [
        {
            "id": r.id,
            "email": r.email,
            "display_name": r.display_name,
            "message": r.message,
            "locale": r.locale,
            "status": r.status,
            "created_at": r.created_at.isoformat(),
            "decided_by": r.decided_by,
            "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        }
        for r in rows
    ]


@access_journey_router.post("/access-requests/{request_id}/approve")
async def admin_approve(request_id: str, admin: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)):
    try:
        decided = await decide_access_request(db, request_id, True, admin.email)
    except (LookupError, ValueError):
        raise HTTPException(status_code=404, detail="Solicitud no encontrada o ya resuelta.")
    return {"id": decided.id, "status": decided.status}


@access_journey_router.post("/access-requests/{request_id}/reject")
async def admin_reject(request_id: str, admin: User = Depends(_require_admin), db: AsyncSession = Depends(get_db)):
    try:
        decided = await decide_access_request(db, request_id, False, admin.email)
    except LookupError:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada o ya resuelta.")
    return {"id": decided.id, "status": decided.status}


def require_operator(request: Request, authorization: Optional[str] = Header(default=None)) -> str:
    expected = get_settings().operator_access_token_sha256.strip().lower()
    if not expected:
        raise HTTPException(status_code=404, detail="Not found")
    presented = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if not presented or not hmac.compare_digest(auth_repo.hash_token(presented), expected):
        if _limits.is_limited(f"operator-fail:{_client_ip(request)}", 10, 900):
            raise HTTPException(status_code=429, detail="Demasiados intentos.")
        raise HTTPException(status_code=401, detail="Credencial de operador no válida.")
    return "command_center"


@access_journey_router.get("/operator/access-requests")
async def operator_list_requests(
    status: Optional[str] = None,
    operator: str = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AuthAccessRequestRow).order_by(AuthAccessRequestRow.created_at.desc())
    if status in ("pending", "approved", "rejected"):
        stmt = stmt.where(AuthAccessRequestRow.status == status)
    rows = (await db.scalars(stmt)).all()
    return [
        {
            "id": r.id,
            "email": r.email,
            "display_name": r.display_name,
            "message": r.message,
            "locale": r.locale,
            "status": r.status,
            "created_at": r.created_at.isoformat(),
            "decided_by": r.decided_by,
            "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        }
        for r in rows
    ]


@access_journey_router.get("/operator/invitations")
async def operator_list_invitations(
    operator: str = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.scalars(select(InvitationRow).order_by(InvitationRow.created_at.desc()))).all()
    now = datetime.now(timezone.utc)
    result = []
    for w in rows:
        if w.accepted_at:
            inv_status = "active"
        elif w.revoked_at:
            inv_status = "revoked"
        elif w.expires_at <= now:
            inv_status = "expired"
        else:
            inv_status = "pending"
        result.append(
            {
                "email": w.email,
                "status": inv_status,
                "expires_at": w.expires_at.isoformat(),
                "created_by": w.created_by,
                "created_at": w.created_at.isoformat(),
                "activated_at": w.accepted_at.isoformat() if w.accepted_at else None,
            }
        )
    return result


@access_journey_router.post("/operator/access-requests/{request_id}/approve")
async def operator_approve(
    request_id: str,
    operator: str = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    try:
        decided = await decide_access_request(db, request_id, True, operator)
    except (LookupError, ValueError):
        raise HTTPException(status_code=404, detail="Solicitud no encontrada o ya resuelta.")
    return {"id": decided.id, "status": decided.status, "mail_configured": app_mail.enabled()}


@access_journey_router.post("/operator/access-requests/{request_id}/reject")
async def operator_reject(
    request_id: str,
    operator: str = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    try:
        decided = await decide_access_request(db, request_id, False, operator)
    except LookupError:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada o ya resuelta.")
    return {"id": decided.id, "status": decided.status, "mail_configured": app_mail.enabled()}


@access_journey_router.post("/operator/invitations")
async def operator_invite(
    body: OperatorInviteIn,
    operator: str = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if body.suppress_mail:
        address = _clean_email(body.email)
        if not address:
            raise HTTPException(status_code=400, detail="Correo no válido.")
        existing_user = await users.get_by_email(db, address)
        if existing_user and existing_user.status == "active":
            return {
                "status": "already_active",
                "mail_sent": False,
                "app_url": get_settings().frontend_url.rstrip("/"),
            }
        _, raw = await auth_repo.create_invitation(
            db,
            email=address,
            created_by=operator,
            ttl_hours=get_settings().auth_invitation_ttl_hours,
        )
        await auth_repo.audit(
            db,
            event="invitation_created",
            email=address,
            metadata={"created_by": operator, "suppress_mail": True},
        )
        await db.commit()
        return {"status": "invited", "mail_sent": False, "activation_url": _activation_link(raw)}
    try:
        sent = await invite_directly(db, body.email, body.locale, operator)
    except ValueError as err:
        raise HTTPException(
            status_code=400,
            detail="Correo no válido." if str(err) == "invalid_email" else "Esa dirección ya tiene acceso activo.",
        )
    return {"status": "invited", "mail_sent": sent}
