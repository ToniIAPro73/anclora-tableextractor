from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import auth_access_journey as journey
from config import get_settings
from db.repositories import auth as auth_repo
from db.session import get_db
from server import app


class _FakeAsyncSession:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.committed = 0
        self.scalar_results: list[object] = []
        self.get_map: dict[tuple[object, str], object] = {}

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        self.committed += 1

    async def scalar(self, _stmt):
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    async def get(self, model, key):
        return self.get_map.get((model, key))


@pytest.fixture(autouse=True)
def _reset_settings(monkeypatch):
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_operator_api_fail_closed_when_unconfigured(monkeypatch):
    monkeypatch.delenv("OPERATOR_ACCESS_TOKEN_SHA256", raising=False)
    get_settings.cache_clear()
    client = TestClient(app)
    res = client.get("/api/auth/operator/access-requests")
    assert res.status_code == 404


def test_identity_status_disabled_by_default(monkeypatch):
    monkeypatch.setenv("ANCLORA_IDENTITY_ENABLED", "false")
    get_settings.cache_clear()
    client = TestClient(app)
    assert client.get("/api/auth/anclora-identity/status").json() == {"enabled": False}
    assert client.get("/api/auth/anclora-identity/login").status_code == 404


def test_public_access_request_and_operator_approve_reject(monkeypatch):
    token = "test-operator-secret-123"
    monkeypatch.setenv("OPERATOR_ACCESS_TOKEN_SHA256", auth_repo.hash_token(token))
    monkeypatch.setenv("ACCESS_REQUEST_NOTIFY_EMAILS", "ops@anclora.com")
    get_settings.cache_clear()

    fake_db = _FakeAsyncSession()
    app.dependency_overrides[get_db] = lambda: fake_db
    sent_mails: list[tuple[str, str, str]] = []

    async def _fake_send(template, to, locale="es", *, url=None, subject_name=None):
        sent_mails.append((template, to, locale))
        return True

    monkeypatch.setattr(journey.app_mail, "send", _fake_send)
    monkeypatch.setattr(journey.app_mail, "enabled", lambda: True)

    try:
        client = TestClient(app)
        # 1. Public request using isolated QA email
        res = client.post(
            "/api/auth/access-requests",
            json={
                "email": "qa.tableextract@anclora.local",
                "display_name": "QA TableExtract",
                "message": "Pack test",
                "locale": "es",
            },
        )
        assert res.status_code == 202
        assert res.json() == {"status": "received"}
        req_rows = [x for x in fake_db.added if isinstance(x, journey.AuthAccessRequestRow)]
        assert len(req_rows) == 1
        req_row = req_rows[0]
        assert req_row.email == "qa.tableextract@anclora.local"
        assert req_row.status == "pending"
        assert ("access_request_received", "qa.tableextract@anclora.local", "es") in sent_mails
        assert ("access_request_owner", "ops@anclora.com", "es") in sent_mails

        # 2. Bad operator token -> 401
        bad = client.post(
            f"/api/auth/operator/access-requests/{req_row.id}/approve",
            headers={"Authorization": "Bearer wrong"},
        )
        assert bad.status_code == 401

        # 3. Valid operator approve -> creates invitation + sends access_approved
        fake_db.get_map[(journey.AuthAccessRequestRow, req_row.id)] = req_row
        fake_db.scalar_results = [None]  # users.get_by_email -> None
        ok = client.post(
            f"/api/auth/operator/access-requests/{req_row.id}/approve",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "approved"
        assert req_row.status == "approved"
        assert any(t == "access_approved" and to == "qa.tableextract@anclora.local" for t, to, _ in sent_mails)

        # 4. Operator reject on a second pending request
        req2 = journey.AuthAccessRequestRow(
            id="req_qa_reject_1",
            email="qa.reject@anclora.local",
            display_name="QA Reject",
            locale="en",
            status="pending",
        )
        fake_db.get_map[(journey.AuthAccessRequestRow, req2.id)] = req2
        rej = client.post(
            f"/api/auth/operator/access-requests/{req2.id}/reject",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert rej.status_code == 200
        assert rej.json()["status"] == "rejected"
        assert any(t == "access_rejected" and to == "qa.reject@anclora.local" for t, to, _ in sent_mails)
    finally:
        app.dependency_overrides.clear()
