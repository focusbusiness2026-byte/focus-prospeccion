"""Exercise the shared-client read contract beyond the old physical row cutoff."""
import copy
import re

import pytest

from app.config import Settings
from app.main import _account_scope_email
from app.auth import Identity
from app.sheet_store import PROSPECT_HEADERS, SheetStore


OWNER = "owner@example.invalid"
TEAMMATE = "teammate@example.invalid"
SOURCE = "ONB-ROW-BOUNDARY"
LATE_ROWS = [1045, 1046, 1047, 1048, *range(1055, 1070)]


def column_index(letters):
    value = 0
    for letter in letters:
        value = value * 26 + ord(letter) - ord("A") + 1
    return value - 1


class GrowingSheet(SheetStore):
    def _iter_values(self, a1_range):
        yield from self._get(a1_range)

    def __init__(self):
        super().__init__(Settings(google_sheet_id="local-only", google_service_account_json="{}"))
        self.tabs = {"Prospeccion": [copy.deepcopy(PROSPECT_HEADERS)]}
        self.updates = []
        self.tabs["Accesos"] = [[],
            [OWNER, "Cliente", "Activo", "", 50, 7, "", "", "", "2026-12-04"],
            [TEAMMATE + "\n", "Cliente", "Activo", "", 50, 0, "", "", "", "2026-12-04", "Permitido", "", OWNER],
        ]
        for row_number in range(2, 1070):
            owned = row_number in LATE_ROWS
            row = [""] * len(PROSPECT_HEADERS)
            row[0:5] = [f"lead-{row_number}", OWNER if owned else "other@example.invalid",
                        "2026-12-16T08:30:00Z", f"Company {row_number}", f"https://company-{row_number}.invalid"]
            row[7], row[12], row[22] = "Tecnología", "green", "Nuevo"
            row[24], row[32], row[40:42] = SOURCE if owned else "ONB-OTHER", True, ["España", "B2B"]
            self.tabs["Prospeccion"].append(row)

    def _session(self):
        raise AssertionError("This regression test must never access Google or a provider")

    def _get(self, a1_range):
        tab, rectangle = a1_range.split("!")
        match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d*)", rectangle)
        assert match, a1_range
        first_col, first_row, last_col, last_row = match.groups()
        rows = self.tabs[tab.strip("'")]
        return [copy.deepcopy(row[column_index(first_col):column_index(last_col)+1])
                for row in rows[int(first_row)-1:int(last_row) if last_row else None]]

    def _update(self, a1_range, values):
        self.updates.append((a1_range, values))


@pytest.mark.parametrize("actor", [OWNER, TEAMMATE])
def test_both_shared_logins_see_all_nineteen_late_leads_with_no_writes(actor):
    store = GrowingSheet()
    access = store.get_access(actor)
    scope = _account_scope_email(Identity(actor, "Cliente", "fixture"), access)

    leads = store.recent_prospects(scope, limit=1000)
    assert [lead["execution_id"] for lead in leads] == [f"lead-{n}" for n in reversed(LATE_ROWS)]
    assert {lead["email"] for lead in leads} == {OWNER}
    assert store.prospect_metrics(scope)["total"] == 19
    assert store.prospect_metrics(scope)["statuses"]["Nuevo"] == 19
    assert store.get_prospect("lead-1069", scope)["company"] == "Company 1069"
    assert store.get_prospect("lead-1000", scope) is None
    assert store.updates == []


def test_result_limit_applies_after_account_filtering_not_to_sheet_position():
    store = GrowingSheet()
    assert [lead["execution_id"] for lead in store.recent_prospects(OWNER, limit=2)] == ["lead-1069", "lead-1068"]
    assert len(store.recent_prospects("other@example.invalid", limit=1000)) == 1000


def test_deduplication_and_feedback_include_the_same_late_account_rows():
    store = GrowingSheet()
    assert len(store.existing_prospect_keys(SOURCE)) == 19
    feedback = store.prospect_feedback_rows(OWNER, SOURCE)
    assert len(feedback) == 19
    assert {row["onboarding_id"] for row in feedback} == {SOURCE}
    assert store.updates == []


def test_late_card_status_uses_its_exact_physical_row_and_keeps_owner_checks():
    store = GrowingSheet()
    result = store.update_prospect_status("lead-1069", OWNER, "En revisión")
    assert result["lead_status"] == "En revisión"
    assert store.updates[0][0] == "'Prospeccion'!W1069:X1069"
    store.updates.clear()
    with pytest.raises(PermissionError):
        store.update_prospect_status("lead-1069", "other@example.invalid", "En revisión")
    assert store.updates == []
