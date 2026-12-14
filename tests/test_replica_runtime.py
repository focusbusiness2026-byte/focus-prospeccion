import asyncio
from types import SimpleNamespace

import pytest
import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.replica_runtime import (
    COPY_SERVICE_ID, ORIGINAL_WORKBOOK, ORIGINAL_BACKEND, forward_operation, shared_workbook_lifespan,
    validate_replica, waiting_app,
)


def configuration():
    return SimpleNamespace(
        app_env="production", central_auth_enabled=True, google_sheets_enabled=True,
        google_sheet_id=ORIGINAL_WORKBOOK, google_service_account_json="test-only-not-a-credential",
        openai_api_key="test-only-not-a-key", app_secret="test-only-session-value-32-characters",
        public_base_url="https://replica.existing.focusbusinesslab.es",
        central_auth_url="https://onboarding.focusbusinesslab.es",
    ), {
        "RENDER_SERVICE_ID": COPY_SERVICE_ID, "REPLICA_DATA_MODE": "shared",
        "REPLICA_EXPECTED_GOOGLE_SHEET_ID": ORIGINAL_WORKBOOK,
        "REPLICA_SCHEDULER_OWNER": "original",
        "REPLICA_STATE_OWNER": "original",
    }


def test_shared_workbook_requires_explicit_mode_and_exact_book():
    settings, env = configuration()
    validate_replica(settings, env)
    for key in ("REPLICA_DATA_MODE", "REPLICA_EXPECTED_GOOGLE_SHEET_ID"):
        changed = dict(env); changed[key] = "other"
        with pytest.raises(RuntimeError, match="WORKBOOK"):
            validate_replica(settings, changed)
    settings.google_sheet_id = "other-book"
    with pytest.raises(RuntimeError, match="WORKBOOK"):
        validate_replica(settings, env)


def test_never_runs_in_original_service_or_with_second_scheduler():
    settings, env = configuration()
    with pytest.raises(RuntimeError, match="SERVICE_MISMATCH"):
        validate_replica(settings, {**env, "RENDER_SERVICE_ID": "srv-d9t1h3fqj5pc73dln9p0"})
    with pytest.raises(RuntimeError, match="SINGLE_SCHEDULER"):
        validate_replica(settings, {**env, "REPLICA_SCHEDULER_OWNER": "replica"})


@pytest.mark.parametrize("field,value", [
    ("central_auth_enabled", False), ("google_sheets_enabled", False),
    ("app_env", "development"),
    ("public_base_url", "https://prospeccion.focusbusinesslab.es"),
    ("public_base_url", "https://focus-prospeccion-revision-20261116.onrender.com"),
    ("public_base_url", "https://replica.focusbusinesslab.es.attacker.test"),
    ("public_base_url", "https://user:password@replica.focusbusinesslab.es"),
    ("central_auth_url", "https://unrelated.example.test"),
])
def test_refuses_unprotected_or_incompatible_configuration(field, value):
    settings, env = configuration(); setattr(settings, field, value)
    with pytest.raises(RuntimeError):
        validate_replica(settings, env)


def test_unconfigured_copy_discloses_no_clients_and_accepts_no_mutation():
    with TestClient(waiting_app()) as client:
        assert client.get("/health").json()["ready"] is False
        for path in ("/", "/portal", "/api/portal-dashboard", "/api/intelligence/client/guide"):
            result = client.get(path)
            assert result.status_code == 503
            assert set(result.json()) == {"detail"}
        assert client.post("/api/internal/onboarding-trigger", json={"onboarding_id": "test"}).status_code == 503


def test_shared_lifespan_starts_no_background_tasks(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("A second loop must not start")
    monkeypatch.setattr(asyncio, "create_task", forbidden)
    async def exercise():
        async with shared_workbook_lifespan(None):
            pass
    asyncio.run(exercise())


def test_replica_reuses_backends_private_configuration_without_exporting_it():
    settings, env = configuration()
    settings.openai_api_key = ""
    settings.google_service_account_json = ""
    validate_replica(settings, env)
    with pytest.raises(RuntimeError, match="SINGLE_STATE_WRITER"):
        validate_replica(settings, {**env, "REPLICA_STATE_OWNER": "replica"})


def proxy_test_app():
    app = FastAPI()
    @app.api_route('/api/{path:path}', methods=['GET', 'POST'])
    async def route(request: Request):
        return await forward_operation(request)
    return app


def test_anonymous_private_requests_never_reach_backend(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Anonymous request must be rejected before network")
    monkeypatch.setattr(httpx, 'AsyncClient', forbidden)
    with TestClient(proxy_test_app()) as client:
        assert client.get('/api/portal-dashboard').status_code == 401
        assert client.post('/api/client/guide', json={}).status_code == 401


def test_backend_owns_identity_csrf_state_and_result(monkeypatch):
    recorded = []
    def handler(request):
        recorded.append(request)
        return httpx.Response(403, json={'detail': 'Solicitud no valida'})
    original = httpx.AsyncClient
    def client_factory(**kwargs):
        return original(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, 'AsyncClient', client_factory)
    with TestClient(proxy_test_app()) as client:
        client.cookies.set('focus_session', 'test-identity-not-real')
        client.cookies.set('focus_csrf', 'test-csrf-not-real')
        client.cookies.set('unrelated_browser_cookie', 'not-forwarded')
        response = client.post('/api/client/guide?version=1', json={'answer': 'test'},
                               headers={'x-csrf-token': 'wrong-test-csrf'})
    assert response.status_code == 403
    assert str(recorded[0].url) == ORIGINAL_BACKEND + '/api/client/guide?version=1'
    assert 'unrelated_browser_cookie' not in recorded[0].headers['cookie']
    assert recorded[0].headers['x-csrf-token'] == 'wrong-test-csrf'
    assert len(recorded) == 1
