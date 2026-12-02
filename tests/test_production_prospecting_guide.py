from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app import main, portal_guide
from app.auth import Identity, require_identity
from app.onboarding import OnboardingSource
from app.prospecting_guide import TargetingGuide


OWNER = "owner@example.test"
MEMBER = "member@example.test"
OTHER = "other@example.test"
RECORD = "ONB-GUIDE-TEST"


class TestSheets:
    __test__ = False

    def __init__(self):
        self.properties = []
        self.rows = []
        self.updates = []
        self.saved = []
        self.source = OnboardingSource.from_sheet_record({
            "ID registro": RECORD, "Empresa": "Estudio de prueba", "Web": "https://studio.example.test",
            "Email responsable": OWNER, "Servicio prioritario": "Podcast", "Sectores": "Tecnología",
            "Países objetivo": "España", "Autorización": "Sí", "Público": "Empresas privadas",
        })

    def _sheet_properties(self):
        return self.properties

    def _get(self, name):
        assert name == "'Prospeccion Guiada'!A1:A2000"
        return self.rows

    def _batch_update(self, requests):
        self.updates.extend(requests)
        for request in requests:
            if "addSheet" in request:
                self.properties = [{"title": request["addSheet"]["properties"]["title"], "sheetId": 7}]
            else:
                update = request["updateCells"]
                assert update["range"]["sheetId"] == 7
                self.rows = [[row["values"][0]["userEnteredValue"]["stringValue"]] for row in update["rows"]]

    def get_access(self, email):
        return SimpleNamespace(email=email, account_email=OWNER if email == MEMBER else email, state="Activo", role="Cliente")

    def get_onboarding_source(self, tenant, owner):
        return self.source if (tenant, owner) == (RECORD, OWNER) else None

    def prospect_feedback_rows(self, owner, source_id):
        assert source_id == RECORD
        assert owner == OWNER
        return []

    def upsert_saved_search(self, record, owner, **payload):
        assert (record, owner) == (RECORD, OWNER)
        self.saved.append(payload)
        return {"saved_search_id": "guide-test"}


def fake_reasoner(context):
    return {
        "turn": {"summary": "Propuesta de prueba.", "question": "¿Qué servicio quieres ofrecer?",
                 "options": ["Podcast", "Vídeo"] if context["question_number"] else [],
                 "criteria": context["criteria"], "assumptions": []},
        "sources": [], "web_status": "not_requested",
    }


def test_guide_preserves_detailed_onboarding_region_when_starting_and_restoring(monkeypatch):
    # Onboarding allows territory plus qualification details in this field.
    # It must reach the reasoner intact rather than fail before the first turn.
    region = (("España. Priorizar dos regiones sin excluir el resto del país. "
               "Identificar equipos de marketing con decisión de producción local. ") * 3).strip()
    assert 200 < len(region) < 2000
    sheets = TestSheets()
    sheets.source = OnboardingSource.from_sheet_record({
        **sheets.source.raw_form, "Región objetivo": region,
    })
    original_form = dict(sheets.source.raw_form)
    contexts = []

    def reasoner(context):
        contexts.append(context)
        return fake_reasoner(context)

    service = TargetingGuide(portal_guide.GuideStore(sheets), reasoner)
    monkeypatch.setattr(portal_guide, "get_settings", lambda: SimpleNamespace(google_sheets_enabled=True))
    monkeypatch.setattr(portal_guide, "SheetStore", lambda _: sheets)
    monkeypatch.setattr(portal_guide, "_load_service", lambda: service)
    monkeypatch.setitem(main.app.dependency_overrides, require_identity,
                        lambda: Identity(OWNER, "Cliente", "test"))
    client = TestClient(main.app)
    client.cookies.set("focus_csrf", "test-csrf")
    url = f"/api/intelligence/{RECORD}/guide"
    request_id = str(uuid4())
    response = client.post(url + "/sessions", headers={"X-CSRF-Token": "test-csrf"},
                           json={"request_id": request_id})
    assert response.status_code == 200, response.text
    session = response.json()
    assert session["state"] == "draft" and session["version"] == 1
    assert session["turn"]["question"]
    assert contexts[0]["profile"]["targeting"]["target_region"] == region
    assert contexts[0]["criteria"]["target_region"] == region
    assert session["criteria"]["target_region"] == region
    # The same request retrieves the saved turn without another billable call.
    replay = client.post(url + "/sessions", headers={"X-CSRF-Token": "test-csrf"},
                         json={"request_id": request_id})
    assert replay.status_code == 200 and replay.json()["id"] == session["id"]
    assert len(contexts) == 1
    service = TargetingGuide(portal_guide.GuideStore(sheets), reasoner)
    restored = client.get(url).raise_for_status().json()["session"]
    assert restored["criteria"]["target_region"] == region
    assert sheets.source.raw_form == original_form
    assert sheets.saved == []


def test_guide_preserves_original_sheets_and_isolates_authenticated_answers(monkeypatch):
    sheets = TestSheets()
    service = TargetingGuide(portal_guide.GuideStore(sheets), fake_reasoner)
    actor = OWNER

    monkeypatch.setattr(portal_guide, "get_settings", lambda: SimpleNamespace(google_sheets_enabled=True))
    monkeypatch.setattr(portal_guide, "SheetStore", lambda _: sheets)
    monkeypatch.setattr(portal_guide, "_load_service", lambda: service)
    monkeypatch.setitem(main.app.dependency_overrides, require_identity, lambda: Identity(actor, "Cliente", "test"))
    client = TestClient(main.app)
    client.cookies.set("focus_csrf", "test-csrf")
    headers = {"X-CSRF-Token": "test-csrf"}
    url = f"/api/intelligence/{RECORD}/guide"
    state = client.get(url).raise_for_status().json()
    assert state["session"] is None and state["ai_ready"]
    assert sheets.updates == []

    assert client.post(url + "/sessions", json={"request_id": str(uuid4())}).status_code == 403
    session = client.post(url + "/sessions", headers=headers,
                          json={"request_id": str(uuid4())}).raise_for_status().json()
    sid = f"{url}/sessions/{session['id']}"
    for _ in range(10):
        session = client.post(sid + "/answers", headers=headers, json={
            "version": session["version"], "request_id": str(uuid4()),
            "answer": "Podcast", "mode": "option",
        }).raise_for_status().json()
    assert session["state"] == "checkpoint"
    assert len(session["history"]) == 10
    assert not sheets.saved

    actor = OTHER
    assert client.get(url).status_code == 404
    actor = MEMBER
    assert client.get(url).raise_for_status().json()["session"] is None
    assert client.get(sid).status_code == 409
    actor = OWNER
    service = TargetingGuide(portal_guide.GuideStore(sheets), fake_reasoner)
    assert client.get(sid).raise_for_status().json()["history"] == session["history"]
    session = client.post(sid + "/checkpoint", headers=headers,
                          json={"version": session["version"], "choice": "review"}).raise_for_status().json()
    client.post(sid + "/apply", headers=headers,
                json={"version": session["version"], "confirmed": True}).raise_for_status()
    assert len(sheets.saved) == 1
    assert sheets.saved[0]["created_by_email"] == OWNER
    assert sheets.properties == [{"title": "Prospeccion Guiada", "sheetId": 7}]

def test_client_cannot_request_quota_free_diagnostic_job(monkeypatch):
    from app.sheet_store import AccessRecord
    from fastapi.testclient import TestClient
    from app.auth import CSRF_COOKIE, Identity, require_identity
    from app.config import Settings

    class Store:
        def __init__(self, settings=None):
            pass

        def get_access(self, email):
            return AccessRecord(14, email, "Cliente", "Activo", 100, 95)

        def get_onboarding_source(self, *args):
            raise AssertionError("Diagnostic permission must be checked before client data")

    monkeypatch.setattr(main, "get_settings", lambda: Settings(google_sheets_enabled=True, openai_api_key="fixture"))
    monkeypatch.setattr(main, "SheetStore", Store)
    monkeypatch.setitem(main.app.dependency_overrides, require_identity, lambda: Identity(OWNER, "Cliente", "test"))
    client = TestClient(main.app)
    client.cookies.set(CSRF_COOKIE, "csrf")
    response = client.post(
        f"/api/onboarding-sources/{RECORD}/research-jobs?admin_diagnostic=true",
        headers={"X-CSRF-Token": "csrf"}, json={},
    )
    assert response.status_code == 403
