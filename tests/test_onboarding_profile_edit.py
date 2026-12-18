import copy
import re

import pytest
from fastapi.testclient import TestClient

from app import main, portal_guide
from app.auth import Identity, require_identity
from app.config import Settings
from app.prospecting_guide import INTAKE_EDITABLE, INTAKE_SECTIONS
from app.sheet_store import AccessRecord, OnboardingEditConflict, SheetStore

OWNER, MEMBER, OTHER = 'owner@example.invalid', 'member@example.invalid', 'other@example.invalid'
RECORD = 'ONB-EDIT-TEST'


class ProfileSheets(SheetStore):
    def __init__(self):
        super().__init__(Settings(google_sheet_id='local-only', google_sheets_enabled=True))
        # Shuffled columns and an unrelated row catch position-based writes.
        self.headers = ['Web', 'ID registro', 'Email responsable', *dict.fromkeys(
            key for _, fields in INTAKE_SECTIONS for key in fields if key not in {'Web', 'Email responsable'})]
        self.records = [dict.fromkeys(self.headers, ''), dict.fromkeys(self.headers, '')]
        self.records[0].update({'ID registro':'ONB-OTHER', 'Empresa':'Otra empresa', 'Email responsable':OTHER})
        self.records[1].update({'ID registro':RECORD, 'Empresa':'Estudio de prueba', 'Web':'https://example.invalid',
                                'Email responsable':OWNER, 'Sectores':'Tecnología'})
        self.writes = []
        self.refuse_readback = False

    def _session(self):
        raise AssertionError('No real Google or provider connections allowed')

    def _get(self, name):
        if name in {"'Onboarding'!A1:ZZ", "'Onboarding'!A1:ZZ1000"}:
            return [self.headers, *[[row.get(key, '') for key in self.headers] for row in self.records]]
        match = re.fullmatch(r"'Onboarding'!([A-Z]+)(\d+)", name)
        assert match, name
        column = 0
        for letter in match[1]:
            column = column * 26 + ord(letter) - 64
        if self.refuse_readback:
            return [['unconfirmed']]
        value = self.records[int(match[2])-2].get(self.headers[column-1], '')
        return [[value]] if value else []

    def _update_raw(self, cell, values):
        self.writes.append((cell, copy.deepcopy(values)))
        match = re.fullmatch(r"'Onboarding'!([A-Z]+)(\d+)", cell)
        column = 0
        for letter in match[1]:
            column = column * 26 + ord(letter) - 64
        self.records[int(match[2])-2][self.headers[column-1]] = values[0][0]

    def get_access(self, email):
        return AccessRecord(2, email, 'Cliente', 'Activo', 50, 7,
                            account_email=OWNER if email == MEMBER else '')


@pytest.mark.parametrize('field', ['Empresa', 'Servicio prioritario', 'Sectores', 'Objetivos', 'Email corporativo'])
def test_writes_only_the_mapped_cell_and_reads_it_back(field):
    store = ProfileSheets()
    before = copy.deepcopy(store.records)
    updated = store.update_onboarding_field(RECORD, field, before[1][field], 'Vídeo, salud\nEspaña', owner_email=OWNER)
    assert updated.raw_form[field] == 'Vídeo, salud\nEspaña'
    assert store.records[0] == before[0]
    assert {key for key in store.headers if before[1][key] != store.records[1][key]} == {field}
    assert len(store.writes) == 1 and store.writes[0][0].endswith('3')


def test_conflict_retry_and_empty_value_preserve_other_fields():
    store = ProfileSheets()
    with pytest.raises(OnboardingEditConflict):
        store.update_onboarding_field(RECORD, 'Sectores', 'stale', 'Salud', owner_email=OWNER)
    assert not store.writes
    store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', '', owner_email=OWNER)
    assert store.records[1]['Sectores'] == ''
    store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', '', owner_email=OWNER)
    assert len(store.writes) == 1  # Retrying a confirmed same-value save is idempotent.


@pytest.mark.parametrize('field', ['ID registro', 'Email responsable', 'Autorización', 'Cuota', 'unknown'])
def test_protected_and_unknown_fields_never_write(field):
    store = ProfileSheets()
    with pytest.raises(PermissionError):
        store.update_onboarding_field(RECORD, field, '', 'new', owner_email=OWNER)
    assert not store.writes


def test_wrong_owner_duplicate_record_and_changed_header_are_rejected():
    store = ProfileSheets()
    with pytest.raises(PermissionError):
        store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', 'Salud', owner_email=OTHER)
    store.records.append(copy.deepcopy(store.records[1]))
    with pytest.raises(OnboardingEditConflict):
        store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', 'Salud', owner_email=OWNER)
    store.records.pop()
    store.headers.append('Sectores')
    with pytest.raises(OnboardingEditConflict):
        store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', 'Salud', owner_email=OWNER)
    assert not store.writes


def test_long_text_is_preserved_and_unconfirmed_write_is_not_reported_as_saved():
    store = ProfileSheets()
    text = ('Información española\n' * 2000).strip()
    assert 4000 < len(text) < 50000
    assert store.update_onboarding_field(RECORD, 'Descripción', '', text, owner_email=OWNER).description == text
    store.refuse_readback = True
    with pytest.raises(RuntimeError):
        store.update_onboarding_field(RECORD, 'Sectores', 'Tecnología', 'Salud', owner_email=OWNER)


def test_corporate_email_cannot_change_a_fallback_login_owner():
    store = ProfileSheets()
    store.records[1].update({'Email responsable':'', 'Email corporativo':OWNER})
    with pytest.raises(PermissionError):
        store.update_onboarding_field(RECORD, 'Email corporativo', OWNER, OTHER, owner_email=OWNER)
    assert not store.writes


def test_native_http_write_uses_raw_text(monkeypatch):
    store = SheetStore(Settings(google_sheet_id='test'))
    calls = []
    class Response:
        def raise_for_status(self):
            pass
    class Session:
        def put(self, url, **kwargs):
            calls.append(kwargs)
            return Response()
    monkeypatch.setattr(store, '_session', lambda: Session())
    store._update_raw("'Onboarding'!B3", [['=literal text']])
    assert calls[0]['params'] == {'valueInputOption':'RAW'}
    assert calls[0]['json']['values'] == [['=literal text']]


@pytest.mark.parametrize('actor', [OWNER, MEMBER])
def test_api_save_is_scoped_csrf_protected_and_survives_reload(monkeypatch, actor):
    store = ProfileSheets()
    monkeypatch.setattr(portal_guide, 'get_settings', lambda: Settings(google_sheets_enabled=True))
    monkeypatch.setattr(portal_guide, 'SheetStore', lambda _: store)
    monkeypatch.setitem(main.app.dependency_overrides, require_identity, lambda: Identity(actor, 'Cliente', 'test'))
    client = TestClient(main.app)
    client.cookies.set('focus_csrf', 'csrf')
    route = f'/api/intelligence/{RECORD}/guide/intake'
    payload = {'field':'Sectores', 'before':'Tecnología', 'value':'Salud'}
    assert client.patch(route, json=payload).status_code == 403
    headers = {'X-CSRF-Token':'csrf'}
    response = client.patch(route, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()['profile']['targeting']['sectors'] == ['Salud']
    assert portal_guide.intake(RECORD, Identity(actor, 'Cliente', 'test'))[0]['targeting']['sectors'] == ['Salud']
    assert len(store.writes) == 1
    assert client.patch(route.replace(RECORD, 'ONB-OTHER'), headers=headers, json=payload).status_code == 404
    assert len(store.writes) == 1
