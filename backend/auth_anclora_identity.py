"""Anclora Identity OIDC relying-party routes (explicit link, PKCE S256, fail-closed)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from auth import _new_session, _safe_redirect, get_current_user
from config import get_settings
from db.repositories import auth as auth_repo
from db.repositories import users
from db.session import get_db
from models import User

identity_router = APIRouter(prefix="/api/auth/anclora-identity", tags=["auth", "anclora-identity"])

STATE_COOKIE = "anclora_identity_state"
STATE_TTL_SECONDS = 600


def _is_enabled() -> bool:
    s = get_settings()
    return bool(
        s.anclora_identity_enabled
        and s.anclora_identity_issuer_url.strip()
        and s.anclora_identity_client_id.strip()
        and s.anclora_identity_client_secret.strip()
        and s.anclora_identity_redirect_uri.strip()
    )


def _require_enabled() -> None:
    if not _is_enabled():
        raise HTTPException(status_code=404, detail="Not found")


def _signing_key() -> bytes:
    s = get_settings()
    secret = s.anclora_identity_client_secret or s.local_qa_login_token
    if not secret:
        raise HTTPException(status_code=503, detail="Anclora Identity not configured")
    return secret.encode("utf-8")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _sign_state(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).rstrip(b"=").decode("ascii")
    sig = hmac.new(_signing_key(), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _verify_state(state: Optional[str], cookie_val: Optional[str]) -> dict:
    if not state or not cookie_val or not hmac.compare_digest(state, cookie_val):
        raise HTTPException(status_code=400, detail="Invalid OIDC state")
    try:
        raw, sig = state.split(".", 1)
        expected = hmac.new(_signing_key(), raw.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad_sig")
        data = json.loads(base64.urlsafe_b64decode(raw + "=="))
        if int(data["exp"]) < int(time.time()):
            raise ValueError("expired")
        return data
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid OIDC state") from exc


@identity_router.get("/status")
async def identity_status():
    return {"enabled": _is_enabled()}


@identity_router.get("/login")
async def identity_login(redirect: str = "/upload", prompt: Optional[str] = None):
    _require_enabled()
    s = get_settings()
    verifier, challenge = _pkce_pair()
    state = _sign_state({"mode": "login", "verifier": verifier, "redirect": _safe_redirect(redirect), "exp": int(time.time()) + STATE_TTL_SECONDS})
    params = {
        "client_id": s.anclora_identity_client_id,
        "redirect_uri": s.anclora_identity_redirect_uri,
        "response_type": "code",
        "scope": "openid profile email anclora_platform",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if prompt == "login":
        params["prompt"] = "login"
    query = urlencode(params)
    res = RedirectResponse(url=f"{s.anclora_identity_issuer_url.rstrip('/')}/auth?{query}", status_code=302)
    res.set_cookie(STATE_COOKIE, state, httponly=True, secure=s.app_env == "production", samesite="lax", path="/", max_age=STATE_TTL_SECONDS)
    return res


@identity_router.get("/link")
async def identity_link_state(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_enabled()
    user_row = await users.get_by_id(db, user.user_id)
    pwd = await auth_repo.get_password(db, user.user_id)
    return {
        "linked": bool(user_row and user_row.identity_sub),
        "can_unlink": bool(pwd),
    }


@identity_router.post("/link")
async def identity_link_start(redirect: str = "/upload", user: User = Depends(get_current_user)):
    _require_enabled()
    s = get_settings()
    verifier, challenge = _pkce_pair()
    state = _sign_state({"mode": "link", "user_id": user.user_id, "verifier": verifier, "redirect": _safe_redirect(redirect), "exp": int(time.time()) + STATE_TTL_SECONDS})
    query = urlencode({
        "client_id": s.anclora_identity_client_id,
        "redirect_uri": s.anclora_identity_redirect_uri,
        "response_type": "code",
        "scope": "openid profile email anclora_platform",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "login",
    })
    res = RedirectResponse(url=f"{s.anclora_identity_issuer_url.rstrip('/')}/auth?{query}", status_code=302)
    res.set_cookie(STATE_COOKIE, state, httponly=True, secure=s.app_env == "production", samesite="lax", path="/", max_age=STATE_TTL_SECONDS)
    return {"redirect_url": res.headers["location"]}


@identity_router.delete("/link")
async def identity_unlink(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _require_enabled()
    user_row = await users.get_by_id(db, user.user_id)
    if not user_row or not user_row.identity_sub:
        return {"linked": False}
    pwd = await auth_repo.get_password(db, user.user_id)
    if not pwd:
        raise HTTPException(status_code=409, detail="LAST_ACCESS_METHOD")
    user_row.identity_sub = None
    await auth_repo.audit(db, event="identity_unlinked", email=user_row.email, user_id=user_row.user_id)
    await db.commit()
    return {"linked": False}


@identity_router.get("/callback")
async def identity_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    anclora_identity_state: Optional[str] = Cookie(default=None),
    db: AsyncSession = Depends(get_db),
):
    _require_enabled()
    s = get_settings()
    frontend = s.frontend_url.rstrip("/")
    if error or not code:
        return RedirectResponse(url=f"{frontend}/login?error=identity_denied", status_code=302)
    state_data = _verify_state(state, anclora_identity_state)
    issuer = s.anclora_identity_issuer_url.rstrip("/")

    async with httpx.AsyncClient(timeout=10.0) as client:
        token_res = await client.post(
            f"{issuer}/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": s.anclora_identity_redirect_uri,
                "client_id": s.anclora_identity_client_id,
                "client_secret": s.anclora_identity_client_secret,
                "code_verifier": state_data["verifier"],
            },
        )
        if token_res.status_code >= 400:
            return RedirectResponse(url=f"{frontend}/login?error=identity_token", status_code=302)
        access_token = token_res.json().get("access_token")
        if not access_token:
            return RedirectResponse(url=f"{frontend}/login?error=identity_token", status_code=302)
        userinfo_res = await client.get(f"{issuer}/me", headers={"Authorization": f"Bearer {access_token}"})
        if userinfo_res.status_code >= 400:
            return RedirectResponse(url=f"{frontend}/login?error=identity_userinfo", status_code=302)
        userinfo = userinfo_res.json()
        sub = userinfo.get("sub")
        if not sub:
            return RedirectResponse(url=f"{frontend}/login?error=identity_userinfo", status_code=302)
        if not userinfo.get("email_verified"):
            return RedirectResponse(url=f"{frontend}/login?error=identity_email_unverified", status_code=302)

    if state_data["mode"] == "link":
        user_row = await users.get_by_id(db, state_data["user_id"])
        existing = await users.get_by_identity_sub(db, sub)
        if not user_row or user_row.status != "active" or (existing and existing.user_id != user_row.user_id):
            return RedirectResponse(url=f"{frontend}/login?error=identity_link_conflict", status_code=302)
        user_row.identity_sub = sub
        await auth_repo.audit(db, event="identity_linked", email=user_row.email, user_id=user_row.user_id)
        await db.commit()
        res = RedirectResponse(url=f"{frontend}{_safe_redirect(state_data.get('redirect'))}", status_code=302)
        res.delete_cookie(STATE_COOKIE, path="/")
        return res

    user_row = await users.get_by_identity_sub(db, sub)
    if user_row is None:
        platform_roles = userinfo.get("platform_roles") or []
        app_memberships = userinfo.get("application_memberships") or []
        admitted_by_identity = "GROUP_OWNER" in platform_roles or "tableextractor" in app_memberships
        verified_email = str(userinfo.get("email") or "").strip().lower()
        if admitted_by_identity and verified_email:
            user_row = await users.get_by_email(db, verified_email)
            if user_row is not None:
                user_row.identity_sub = sub
                await auth_repo.audit(db, event="identity_auto_linked", email=user_row.email, user_id=user_row.user_id)
            else:
                from db.models import UserRow
                import uuid
                user_row = UserRow(
                    user_id=f"user_{uuid.uuid4().hex[:12]}",
                    email=verified_email,
                    name=(userinfo.get("name") or verified_email.split("@")[0])[:120],
                    status="active",
                    identity_sub=sub,
                )
                db.add(user_row)
                await db.flush()
                await auth_repo.audit(db, event="identity_auto_provisioned", email=user_row.email, user_id=user_row.user_id)
            await db.commit()
    if not user_row or user_row.status != "active":
        await auth_repo.audit(db, event="identity_login_rejected", metadata={"reason": "not_linked"})
        await db.commit()
        res = RedirectResponse(url=f"{frontend}/login?error=identity_not_linked", status_code=302)
        res.delete_cookie(STATE_COOKIE, path="/")
        return res

    res = RedirectResponse(url=f"{frontend}{_safe_redirect(state_data.get('redirect'))}", status_code=302)
    await _new_session(db, res, user_row.user_id)
    res.set_cookie("auth_method", "identity", httponly=True, secure=s.app_env == "production", samesite="lax", path="/", max_age=7 * 24 * 60 * 60)
    await auth_repo.audit(db, event="identity_login_succeeded", email=user_row.email, user_id=user_row.user_id)
    await db.commit()
    res.delete_cookie(STATE_COOKIE, path="/")
    return res
