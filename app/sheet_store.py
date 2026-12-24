from __future__ import annotations

import json
import threading
import time
import unicodedata
import uuid
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials
from requests import HTTPError, RequestException
import ijson

from app.config import Settings, get_settings
from app.lead_reviews import is_admin_role
from app.onboarding import OnboardingSource


SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_quota_lock = threading.Lock()
_lead_review_schema_lock = threading.RLock()
_verified_lead_review_schemas: set[tuple[str, str]] = set()
CLIENT_MONTHLY_SCRAPES = 50
CONTACTS_PER_PROSPECTION_CYCLE = 5
SCRAPES_PER_SUCCESSFUL_RESEARCH = 1
STATUS_WRITE_RETRIES = 3
STATUS_WRITE_RETRY_DELAY_SECONDS = 0.15
KANBAN_STATUSES = {"Nuevo", "En revisión", "Aprobado para descarga", "Descartado"}
LEGACY_KANBAN_STATUS = {
    "aprobado": "Aprobado para descarga",
    "cerrado": "Descartado",
}


class TransientSheetWriteError(RuntimeError):
    """A bounded status-write retry was exhausted.

    The caller can safely report this as a temporary availability problem
    instead of leaking a provider exception as an HTTP 500.
    """


def is_transient_sheet_write_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, HTTPError):
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        return status_code in {408, 429, 500, 502, 503, 504}
    if isinstance(exc, RequestException):
        return True
    # Local/in-process stores used for the same persistence contract can raise
    # a DB-style lock error instead of an HTTP response. Match only the known
    # transient lock wording, never arbitrary RuntimeErrors.
    return "database is locked" in str(exc).lower() or "database table is locked" in str(exc).lower()


def _normalized_access_text(value: str) -> str:
    """Compare Sheets role/state values without whitespace or accent surprises."""
    compact = " ".join(str(value or "").split()).casefold()
    return "".join(
        char for char in unicodedata.normalize("NFD", compact)
        if unicodedata.category(char) != "Mn"
    )


def is_active_access_state(value: str) -> bool:
    return _normalized_access_text(value) == "activo"


def normalized_kanban_status(value: str) -> str:
    raw = " ".join(str(value or "").split())
    if raw in KANBAN_STATUSES:
        return raw
    legacy = LEGACY_KANBAN_STATUS.get(_normalized_access_text(raw))
    if legacy:
        return legacy
    if raw and len(raw) <= 40 and not any(character in raw for character in "<>\r\n\t"):
        return raw
    return "Nuevo"


def _column_letter(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result

PROSPECT_HEADERS = [
    "execution_id", "email", "created_at", "company", "website", "title", "description", "sector",
    "business_model", "city", "employees", "score", "classification", "summary", "entry_angle",
    "linkedin", "instagram", "facebook", "x", "youtube", "tiktok", "evidence", "lead_status", "updated_at",
    "onboarding_id", "productora", "search_queries", "web_search_calls", "web_search_call_limit",
    "public_contacts_json", "research_sources_json", "no_contacts_reason", "prospect_found",
    "no_prospect_reason", "crm_owner", "crm_notes", "crm_next_action", "crm_follow_up_date",
    "public_signals_json", "public_signals_status", "country", "client_type", "decision_makers_json",
    "warmup_preparation", "warmup_approval", "research_dossier_json",
]
EXECUTION_HEADERS = [
    "execution_id", "created_at", "email", "company", "website", "status", "model", "prompt_tokens",
    "output_tokens", "total_tokens", "error", "onboarding_id", "productora", "web_search_calls",
    "web_search_call_limit", "search_queries_json", "research_sources_json", "no_prospect_reason",
    "research_summary", "search_configuration_json", "adjustments_json", "research_provider",
    "search_trace_json", "duplicates_discarded", "actor_email", "actor_role", "execution_origin",
]
DASHBOARD_HEADERS = [
    "updated_at", "active_users", "prospects", "new", "approved", "discarded", "executions_completed",
    "executions_failed", "web_search_calls", "openai_configured", "web_search_limit_per_execution",
]
AUTOMATION_HEADERS = [
    "onboarding_id", "email", "enabled", "interval_minutes", "next_run_at", "last_run_at",
    "last_status", "updated_at", "last_execution_id", "adjustments_json", "name", "favorite",
    "created_by_email", "created_by_role",
]
LEAD_REVIEW_HEADERS = [
    "event_id", "event_type", "onboarding_id", "owner_email", "execution_id", "actor_email",
    "actor_role", "decision", "reason", "created_at", "scope_json", "result_status", "result_ref",
]
SAVED_SEARCH_HEADERS = [
    "saved_search_id", "onboarding_id", "owner_email", "name", "favorite", "created_at",
    "updated_at", "adjustments_json", "created_by_email", "created_by_role",
]


@dataclass(frozen=True)
class AccessRecord:
    row: int
    email: str
    role: str
    state: str
    assigned: int
    used: int
    renewed_at: str = ""
    unlimited: bool = False
    account_email: str = ""

    @property
    def available(self) -> int:
        if self.unlimited:
            return 0
        return max(0, self.assigned - self.used)

    @property
    def has_available_scrape(self) -> bool:
        return self.unlimited or self.used < self.assigned


class ScrapeQuotaExceeded(PermissionError):
    """The current client has exhausted the Sheets-backed scrape allowance."""


class OnboardingEditConflict(ValueError):
    """The selected field or record changed after the editor was opened."""


class SheetStore:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self._read_cache: dict[str, list[list]] | None = None

    def enable_read_cache(self) -> None:
        """Reuse identical Sheets reads within one read-only dashboard request."""
        self._read_cache = {}

    def _session(self) -> AuthorizedSession:
        if not self.settings.google_sheet_id:
            raise RuntimeError("Falta GOOGLE_SHEET_ID")
        if not self.settings.google_service_account_json:
            raise RuntimeError("Falta GOOGLE_SERVICE_ACCOUNT_JSON")
        try:
            info = json.loads(self.settings.google_service_account_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON no contiene JSON valido") from exc
        credentials = Credentials.from_service_account_info(info, scopes=[SHEETS_SCOPE])
        return AuthorizedSession(credentials)

    @property
    def _base(self) -> str:
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.settings.google_sheet_id}/values"

    @property
    def _spreadsheet_base(self) -> str:
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.settings.google_sheet_id}"

    @contextmanager
    def _response(self, method: str, url: str, **kwargs):
        """Close both the data transport and google-auth's refresh transport.

        No cross-request session/cache is introduced. Writes retain the same
        single-call semantics, including no retry of ambiguous appends.
        """
        session = self._session()
        try:
            response = getattr(session, method)(url, **kwargs)
            try:
                yield response
            finally:
                close = getattr(response, "close", None)
                if close:
                    # Cleanup must not turn an acknowledged append into a
                    # reported failure and encourage a duplicate retry.
                    with suppress(Exception):
                        close()
        finally:
            close = getattr(session, "close", None)
            if close:
                with suppress(Exception):
                    close()

    def _get(self, a1_range: str) -> list[list]:
        if self._read_cache is not None and a1_range in self._read_cache:
            return self._read_cache[a1_range]
        for attempt in range(3):
            with self._response("get", f"{self._base}/{quote(a1_range, safe='')}", timeout=30) as response:
                if response.status_code != 429 or attempt == 2:
                    response.raise_for_status()
                    rows = response.json().get("values") or []
                    if self._read_cache is not None:
                        self._read_cache[a1_range] = rows
                    return rows
            time.sleep(1.5 * (2 ** attempt))
        raise RuntimeError("No se pudo leer Google Sheets")

    def _iter_values(self, a1_range: str):
        """Decode rows from the HTTPS body without retaining the whole table.

        Deliberately bypass the request-local raw-row cache for large reports.
        A broken/invalid stream fails the snapshot; it is never retried midway
        or returned as if it were a complete table.
        """
        for attempt in range(3):
            with self._response("get", f"{self._base}/{quote(a1_range, safe='')}", timeout=30, stream=True) as response:
                if response.status_code != 429 or attempt == 2:
                    response.raise_for_status()
                    response.raw.decode_content = True
                    yield from ijson.items(response.raw, "values.item", use_float=True)
                    return
            time.sleep(1.5 * (2 ** attempt))

    def _update(self, a1_range: str, values: list[list]) -> None:
        with self._response("put",
            f"{self._base}/{quote(a1_range, safe='')}",
            params={"valueInputOption": "USER_ENTERED"},
            json={"range": a1_range, "majorDimension": "ROWS", "values": values},
            timeout=30,
        ) as response:
            response.raise_for_status()

    def _retry_status_write(self, operation) -> None:
        """Retry only the idempotent cell update used by a Kanban status move.

        Retrying a Sheets append after an ambiguous timeout could duplicate an
        append-only audit event, so the audit remains a single write. The status
        cell update is idempotent and is the lock-prone shared mutation.
        """
        for attempt in range(STATUS_WRITE_RETRIES):
            try:
                operation()
                return
            except Exception as exc:
                if not is_transient_sheet_write_error(exc) or attempt == STATUS_WRITE_RETRIES - 1:
                    if is_transient_sheet_write_error(exc):
                        raise TransientSheetWriteError("Google Sheets está ocupado; inténtalo de nuevo.") from exc
                    raise
                time.sleep(STATUS_WRITE_RETRY_DELAY_SECONDS * (2 ** attempt))

    def _append(self, a1_range: str, values: list[list]) -> None:
        with self._response("post",
            f"{self._base}/{quote(a1_range, safe='')}:append",
            params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
            json={"majorDimension": "ROWS", "values": values},
            timeout=30,
        ) as response:
            response.raise_for_status()

    def _sheet_properties(self) -> list[dict]:
        with self._response("get",
            self._spreadsheet_base,
            params={"fields": "sheets.properties(sheetId,title,gridProperties(columnCount,rowCount))"},
            timeout=30,
        ) as response:
            response.raise_for_status()
            return [item.get("properties", {}) for item in response.json().get("sheets", [])]

    def _batch_update(self, requests: list[dict]) -> None:
        with self._response("post",
            f"{self._spreadsheet_base}:batchUpdate",
            json={"requests": requests},
            timeout=30,
        ) as response:
            response.raise_for_status()

    def _ensure_sheet_capacity(self, tab: str, minimum_columns: int) -> None:
        properties = next((item for item in self._sheet_properties() if item.get("title") == tab), None)
        if properties is None:
            self._batch_update([
                {
                    "addSheet": {
                        "properties": {
                            "title": tab,
                            "gridProperties": {"rowCount": 1000, "columnCount": minimum_columns},
                        }
                    }
                }
            ])
            return
        current_columns = int(properties.get("gridProperties", {}).get("columnCount") or 0)
        if current_columns < minimum_columns:
            self._batch_update([
                {
                    "appendDimension": {
                        "sheetId": properties["sheetId"],
                        "dimension": "COLUMNS",
                        "length": minimum_columns - current_columns,
                    }
                }
            ])

    @staticmethod
    def _column_name(index: int) -> str:
        output = ""
        while index:
            index, remainder = divmod(index - 1, 26)
            output = chr(65 + remainder) + output
        return output

    def _ensure_header_row(self, tab: str, expected: list[str], legacy_aliases: dict[str, str] | None = None) -> None:
        current_rows = self._get(f"'{tab}'!A1:{self._column_name(len(expected))}1")
        current = [str(value).strip() for value in (current_rows[0] if current_rows else [])]
        while current and not current[-1]:
            current.pop()
        aliases = legacy_aliases or {}
        normalized = [aliases.get(value, value) for value in current]
        for index, (old, new) in enumerate(zip(current, normalized, strict=False), start=1):
            if old != new:
                column = self._column_name(index)
                self._update(f"'{tab}'!{column}1", [[new]])
        current = normalized
        if current == expected:
            return
        if current and current != expected[: len(current)]:
            raise RuntimeError(f"Los encabezados de {tab} no coinciden; aplica la migración documentada antes de continuar")
        missing = expected[len(current):]
        if missing:
            start = self._column_name(len(current) + 1)
            end = self._column_name(len(expected))
            self._update(f"'{tab}'!{start}1:{end}1", [missing])

    def ensure_operational_schema(self) -> None:
        """Expand operational tabs and append missing headers without rewriting data rows."""
        self._ensure_sheet_capacity(self.settings.google_sheet_tab, len(PROSPECT_HEADERS))
        self._ensure_sheet_capacity(self.settings.google_executions_tab, len(EXECUTION_HEADERS))
        self._ensure_sheet_capacity(self.settings.google_automation_tab, len(AUTOMATION_HEADERS))
        self._ensure_header_row(self.settings.google_sheet_tab, PROSPECT_HEADERS)
        self._ensure_header_row(
            self.settings.google_executions_tab,
            EXECUTION_HEADERS,
            legacy_aliases={"gemini_model": "model"},
        )
        self._ensure_header_row(self.settings.google_automation_tab, AUTOMATION_HEADERS)

    def _review_tab_exists(self) -> bool:
        return any(
            item.get("title") == self.settings.google_lead_reviews_tab
            for item in self._sheet_properties()
        )

    def ensure_lead_review_schema(self) -> None:
        """Create the append-only review log once per process and sheet.

        A Kanban move appends an audit event.  Rechecking sheet metadata and
        headers on every move made the critical status request unnecessarily
        slow, and simultaneous first writes could race while creating the tab.
        The first writer verifies the schema under a lock; later audit appends
        use the already verified immutable header contract.
        """
        tab = self.settings.google_lead_reviews_tab
        key = (self.settings.google_sheet_id, tab)
        if key in _verified_lead_review_schemas:
            return
        with _lead_review_schema_lock:
            if key in _verified_lead_review_schemas:
                return
            self._ensure_sheet_capacity(tab, len(LEAD_REVIEW_HEADERS))
            self._ensure_header_row(tab, LEAD_REVIEW_HEADERS)
            _verified_lead_review_schemas.add(key)

    def _saved_search_tab_exists(self) -> bool:
        return any(
            item.get("title") == self.settings.google_saved_searches_tab
            for item in self._sheet_properties()
        )

    def ensure_saved_search_schema(self) -> None:
        tab = self.settings.google_saved_searches_tab
        self._ensure_sheet_capacity(tab, len(SAVED_SEARCH_HEADERS))
        self._ensure_header_row(tab, SAVED_SEARCH_HEADERS)

    def saved_searches(self, owner_email: str | None = None, onboarding_id: str | None = None) -> list[dict]:
        if not self._saved_search_tab_exists():
            return []
        rows = self._get(f"'{self.settings.google_saved_searches_tab}'!A2:J2000")
        normalized_email = owner_email.strip().lower() if owner_email else None
        output: list[dict] = []
        for index, row in enumerate(rows, start=2):
            padded = row + [""] * (len(SAVED_SEARCH_HEADERS) - len(row))
            if not str(padded[0]).strip():
                continue
            email = str(padded[2]).strip().lower()
            source_id = str(padded[1]).strip()
            if normalized_email and email != normalized_email:
                continue
            if onboarding_id and source_id != onboarding_id.strip():
                continue
            output.append({
                "row": index,
                "saved_search_id": str(padded[0]).strip(),
                "onboarding_id": source_id,
                "owner_email": email,
                "name": str(padded[3]).strip() or "Búsqueda guardada",
                "favorite": str(padded[4]).strip().lower() in {"true", "1", "si", "sí"},
                "created_at": str(padded[5]).strip(),
                "updated_at": str(padded[6]).strip(),
                "adjustments": self._json_object(padded[7]),
                "created_by_email": str(padded[8]).strip().lower(),
                "created_by_role": str(padded[9]).strip(),
            })
        return output

    def upsert_saved_search(
        self,
        onboarding_id: str,
        owner_email: str,
        *,
        name: str,
        adjustments: dict,
        favorite: bool,
        created_by_email: str,
        created_by_role: str,
    ) -> dict:
        self.ensure_saved_search_schema()
        normalized_email = owner_email.strip().lower()
        clean_name = " ".join(name.split())[:80]
        existing_rows = self.saved_searches(normalized_email, onboarding_id)
        existing = next((item for item in existing_rows if item["name"].casefold() == clean_name.casefold()), None)
        now = datetime.now(timezone.utc).isoformat()
        saved_id = existing["saved_search_id"] if existing else f"SEARCH-{uuid.uuid4().hex[:12].upper()}"
        created_at = existing["created_at"] if existing else now
        if favorite:
            for item in existing_rows:
                if item["saved_search_id"] != saved_id and item["favorite"]:
                    self._update(f"'{self.settings.google_saved_searches_tab}'!E{item['row']}", [[False]])
        values = [[
            saved_id, onboarding_id, normalized_email, clean_name, favorite, created_at, now,
            json.dumps(adjustments or {}, ensure_ascii=False),
            created_by_email.strip().lower(), created_by_role.strip(),
        ]]
        if existing:
            self._update(f"'{self.settings.google_saved_searches_tab}'!A{existing['row']}:J{existing['row']}", values)
        else:
            self._append(f"'{self.settings.google_saved_searches_tab}'!A:J", values)
        return {
            "saved_search_id": saved_id,
            "onboarding_id": onboarding_id,
            "owner_email": normalized_email,
            "name": clean_name,
            "favorite": favorite,
            "created_at": created_at,
            "updated_at": now,
            "adjustments": adjustments or {},
            "created_by_email": created_by_email.strip().lower(),
            "created_by_role": created_by_role.strip(),
        }

    def delete_saved_search(self, saved_search_id: str, onboarding_id: str, owner_email: str) -> bool:
        item = next(
            (
                candidate for candidate in self.saved_searches(owner_email, onboarding_id)
                if candidate["saved_search_id"] == saved_search_id.strip()
            ),
            None,
        )
        if not item:
            return False
        self._update(f"'{self.settings.google_saved_searches_tab}'!A{item['row']}:J{item['row']}", [[""] * len(SAVED_SEARCH_HEADERS)])
        return True

    @staticmethod
    def _review_from_row(row: list) -> dict:
        padded = row + [""] * (len(LEAD_REVIEW_HEADERS) - len(row))
        return {
            "event_id": str(padded[0]),
            "event_type": str(padded[1]),
            "onboarding_id": str(padded[2]),
            "owner_email": str(padded[3]).strip().lower(),
            "execution_id": str(padded[4]),
            "actor_email": str(padded[5]).strip().lower(),
            "actor_role": str(padded[6]),
            "decision": str(padded[7]),
            "reason": str(padded[8]),
            "created_at": str(padded[9]),
            "scope": SheetStore._json_object(padded[10]),
            "result_status": str(padded[11]),
            "result_ref": str(padded[12]),
        }

    def review_events(
        self,
        owner_email: str | None = None,
        *,
        onboarding_id: str | None = None,
        execution_id: str | None = None,
    ) -> list[dict]:
        if not self._review_tab_exists():
            return []
        rows = self._get(f"'{self.settings.google_lead_reviews_tab}'!A2:M2000")
        events = [self._review_from_row(row) for row in rows]
        if owner_email:
            normalized = owner_email.strip().lower()
            events = [event for event in events if event["owner_email"] == normalized]
        if onboarding_id:
            events = [event for event in events if event["onboarding_id"] == onboarding_id.strip()]
        if execution_id:
            events = [event for event in events if event["execution_id"] == execution_id.strip()]
        return events

    def append_review_event(
        self,
        *,
        event_type: str,
        onboarding_id: str,
        owner_email: str,
        actor_email: str,
        actor_role: str,
        decision: str,
        execution_id: str = "",
        reason: str = "",
        scope: dict | None = None,
        result_status: str = "Pendiente",
        result_ref: str = "",
    ) -> dict:
        if event_type not in {"client_decision", "admin_review", "summary_request", "crm_update"}:
            raise ValueError("Tipo de evento de revisión no permitido")
        self.ensure_lead_review_schema()
        event = {
            "event_id": str(uuid.uuid4()),
            "event_type": event_type,
            "onboarding_id": onboarding_id.strip(),
            "owner_email": owner_email.strip().lower(),
            "execution_id": execution_id.strip(),
            "actor_email": actor_email.strip().lower(),
            "actor_role": actor_role.strip(),
            "decision": decision.strip(),
            "reason": reason.strip()[:500],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "scope": scope or {},
            "result_status": result_status.strip() or "Pendiente",
            "result_ref": result_ref.strip(),
        }
        self._append(
            f"'{self.settings.google_lead_reviews_tab}'!A:M",
            [[
                event["event_id"], event["event_type"], event["onboarding_id"], event["owner_email"],
                event["execution_id"], event["actor_email"], event["actor_role"], event["decision"],
                event["reason"], event["created_at"], json.dumps(event["scope"], ensure_ascii=False),
                event["result_status"], event["result_ref"],
            ]],
        )
        return event

    def automation_configs(self, email: str | None = None) -> list[dict]:
        rows = self._get(f"'{self.settings.google_automation_tab}'!A2:N1000")
        normalized_email = email.strip().lower() if email else None
        configs: list[dict] = []
        for index, row in enumerate(rows, start=2):
            padded = row + [""] * (14 - len(row))
            owner_email = str(padded[1]).strip().lower()
            if normalized_email and owner_email != normalized_email:
                continue
            try:
                adjustments = json.loads(str(padded[9]) or "{}")
            except json.JSONDecodeError:
                adjustments = {}
            if not isinstance(adjustments, dict):
                adjustments = {}
            batch = adjustments.pop("_batch", None)
            configs.append({
                "row": index,
                "onboarding_id": str(padded[0]).strip(),
                "email": owner_email,
                "enabled": str(padded[2]).strip().lower() in {"true", "1", "si", "sí"},
                "interval_minutes": max(5, min(10080, self._int(padded[3], 1440))),
                "next_run_at": str(padded[4]).strip(),
                "last_run_at": str(padded[5]).strip(),
                "last_status": str(padded[6]).strip(),
                "updated_at": str(padded[7]).strip(),
                "last_execution_id": str(padded[8]).strip(),
                "adjustments": adjustments,
                "batch": batch if isinstance(batch, dict) else None,
                "name": str(padded[10]).strip() or "Automatización de prospección",
                "favorite": str(padded[11]).strip().lower() in {"true", "1", "si", "sí"},
                "created_by_email": str(padded[12]).strip().lower(),
                "created_by_role": str(padded[13]).strip(),
            })
        return [item for item in configs if item["onboarding_id"]]

    def get_automation_config(self, onboarding_id: str) -> dict | None:
        return next((item for item in self.automation_configs() if item["onboarding_id"] == onboarding_id), None)

    @staticmethod
    def _iso_after(minutes: int) -> str:
        from datetime import timedelta

        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()

    def upsert_automation_config(
        self,
        onboarding_id: str,
        email: str,
        *,
        enabled: bool,
        interval_minutes: int,
        runs_per_cycle: int = 1,
        max_total_runs: int | None = None,
        adjustments: dict | None = None,
        name: str = "Automatización de prospección",
        favorite: bool = False,
        created_by_email: str = "",
        created_by_role: str = "",
    ) -> dict:
        interval = max(5, min(10080, int(interval_minutes)))
        if max_total_runs is not None and runs_per_cycle != 1:
            raise ValueError("Un lote limitado requiere una ejecución por ciclo")
        existing = self.get_automation_config(onboarding_id)
        if existing and (existing.get("batch") or {}).get("in_flight"):
            raise ValueError("No se puede reconfigurar un ciclo en curso")
        now = datetime.now(timezone.utc).isoformat()
        next_run = self._iso_after(interval) if enabled else ""
        batch = ({"id": str(uuid.uuid4()), "max_total_runs": int(max_total_runs),
                  "completed_runs": 0, "in_flight": False, "execution_ids": []}
                 if max_total_runs is not None else None)
        saved_adjustments = {**(adjustments or {}), "lead_count": CONTACTS_PER_PROSPECTION_CYCLE,
                             "runs_per_cycle": max(1, min(8, int(runs_per_cycle)))}
        if batch:
            saved_adjustments["_batch"] = batch
        values = [
            onboarding_id,
            email.strip().lower(),
            enabled,
            interval,
            next_run,
            existing["last_run_at"] if existing else "",
            "Programada" if enabled else "Desactivada",
            now,
            existing["last_execution_id"] if existing else "",
            json.dumps(saved_adjustments, ensure_ascii=False),
            name.strip()[:80] or "Automatización de prospección",
            favorite,
            created_by_email.strip().lower(),
            created_by_role.strip(),
        ]
        if favorite:
            for config in self.automation_configs(email):
                if config["onboarding_id"] != onboarding_id and config["favorite"]:
                    self._update(f"'{self.settings.google_automation_tab}'!L{config['row']}", [[False]])
        if existing:
            self._update(f"'{self.settings.google_automation_tab}'!A{existing['row']}:N{existing['row']}", [values])
        else:
            self._append(f"'{self.settings.google_automation_tab}'!A:N", [values])
        return {
            "onboarding_id": onboarding_id,
            "email": email.strip().lower(),
            "enabled": enabled,
            "interval_minutes": interval,
            "next_run_at": next_run,
            "last_run_at": existing["last_run_at"] if existing else "",
            "last_status": "Programada" if enabled else "Desactivada",
            "updated_at": now,
            "last_execution_id": existing["last_execution_id"] if existing else "",
            "adjustments": {key: value for key, value in saved_adjustments.items() if key != "_batch"},
            "batch": batch,
            "name": name.strip()[:80] or "Automatización de prospección",
            "favorite": favorite,
            "created_by_email": created_by_email.strip().lower(),
            "created_by_role": created_by_role.strip(),
        }

    def due_automation_configs(self) -> list[dict]:
        now = datetime.now(timezone.utc)
        due: list[dict] = []
        for item in self.automation_configs():
            if not item["enabled"]:
                continue
            batch = item.get("batch") or {}
            if batch and (batch.get("in_flight") or self._int(batch.get("completed_runs")) >= self._int(batch.get("max_total_runs"))):
                continue
            try:
                next_run = datetime.fromisoformat(item["next_run_at"].replace("Z", "+00:00"))
            except (TypeError, ValueError):
                next_run = now
            if next_run.tzinfo is None:
                next_run = next_run.replace(tzinfo=timezone.utc)
            if next_run <= now:
                due.append(item)
        return due

    def mark_automation_run(self, config: dict, status: str, execution_id: str = "") -> None:
        now = datetime.now(timezone.utc).isoformat()
        values = [[
            self._iso_after(config["interval_minutes"]),
            now,
            status[:300],
            now,
            execution_id,
        ]]
        self._update(f"'{self.settings.google_automation_tab}'!E{config['row']}:I{config['row']}", values)

    def claim_bounded_automation_run(self, config: dict) -> dict | None:
        """Disable a finite batch before invoking the external provider."""
        current = self.get_automation_config(config["onboarding_id"])
        if not current or not current["enabled"] or current["email"] != config["email"]:
            return None
        batch = current.get("batch") or {}
        expected = config.get("batch") or {}
        if not batch or batch.get("id") != expected.get("id") or batch.get("in_flight"):
            return None
        completed = self._int(batch.get("completed_runs"))
        maximum = self._int(batch.get("max_total_runs"))
        if maximum < 1 or completed >= maximum:
            return None
        try:
            due_at = datetime.fromisoformat(current["next_run_at"].replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=timezone.utc)
        if due_at > datetime.now(timezone.utc):
            return None
        now = datetime.now(timezone.utc).isoformat()
        claimed_batch = {**batch, "in_flight": True, "started_at": now}
        adjustments = {**current["adjustments"], "_batch": claimed_batch}
        values = [[False, current["interval_minutes"], "", current["last_run_at"],
                   f"En curso {completed + 1}/{maximum}", now, current["last_execution_id"],
                   json.dumps(adjustments, ensure_ascii=False)]]
        self._retry_status_write(lambda: self._update(
            f"'{self.settings.google_automation_tab}'!C{current['row']}:J{current['row']}", values,
        ))
        return {**current, "enabled": False, "next_run_at": "", "last_status": values[0][4],
                "updated_at": now, "batch": claimed_batch}

    def pause_bounded_automation(self, config: dict) -> dict:
        if (config.get("batch") or {}).get("in_flight"):
            raise ValueError("No se puede pausar un ciclo en curso")
        now = datetime.now(timezone.utc).isoformat()
        self._retry_status_write(lambda: self._update(
            f"'{self.settings.google_automation_tab}'!C{config['row']}", [[False]],
        ))
        self._retry_status_write(lambda: self._update(
            f"'{self.settings.google_automation_tab}'!E{config['row']}:H{config['row']}",
            [["", config["last_run_at"], "Pausado manualmente", now]],
        ))
        return {**config, "enabled": False, "next_run_at": "", "last_status": "Pausado manualmente",
                "updated_at": now}

    def finish_bounded_automation_run(self, config: dict, *, result: dict | None = None,
                                      error: str = "") -> None:
        """Advance only a claimed batch; failure or fifth success stays paused."""
        current = self.get_automation_config(config["onboarding_id"])
        batch = current.get("batch") if current else None
        if not batch or batch.get("id") != (config.get("batch") or {}).get("id") or not batch.get("in_flight"):
            raise ValueError("El lote ya no coincide con el ciclo reclamado")
        completed = self._int(batch.get("completed_runs"))
        maximum = self._int(batch.get("max_total_runs"))
        success = result is not None and not error
        if success:
            completed += 1
        now = datetime.now(timezone.utc).isoformat()
        execution_id = str((result or {}).get("execution_id") or current["last_execution_id"])
        updated_batch = {**batch, "completed_runs": completed, "in_flight": False,
                         "finished_at": now}
        updated_batch.pop("started_at", None)
        if success:
            updated_batch["execution_ids"] = [*(batch.get("execution_ids") or []), execution_id]
        else:
            updated_batch["error"] = error[:240] or "Ejecución fallida"
        enabled = success and completed < maximum
        next_run = self._iso_after(current["interval_minutes"]) if enabled else ""
        leads = len((result or {}).get("prospects") or [])
        status = (f"Completado lote {completed}/{maximum}: {leads} prospectos"
                  if success else f"Pausado lote {completed}/{maximum}: {error[:180]}")
        adjustments = {**current["adjustments"], "_batch": updated_batch}
        values = [[enabled, current["interval_minutes"], next_run, now, status[:300], now,
                   execution_id, json.dumps(adjustments, ensure_ascii=False)]]
        self._retry_status_write(lambda: self._update(
            f"'{self.settings.google_automation_tab}'!C{current['row']}:J{current['row']}", values,
        ))

    @staticmethod
    def _int(value, fallback: int = 0) -> int:
        try:
            return int(float(str(value).replace(",", ".")))
        except (TypeError, ValueError):
            return fallback

    def access_records(self) -> list[AccessRecord]:
        # M links a second login to an existing client account. It never
        # carries another scrape allowance; the owner row remains canonical.
        rows = self._get(f"'{self.settings.google_access_tab}'!A2:M200")
        records: list[AccessRecord] = []
        for index, row in enumerate(rows, start=2):
            padded = row + [""] * (13 - len(row))
            email = str(padded[0]).strip().casefold()
            if not email:
                continue
            records.append(
                AccessRecord(
                    row=index,
                    email=email,
                    role=str(padded[1]).strip() or "Cliente",
                    state=str(padded[2]).strip() or "Inactivo",
                    assigned=self._int(padded[4], 0),
                    used=self._int(padded[5], 0),
                    renewed_at=str(padded[9]).strip(),
                    unlimited=_normalized_access_text(padded[4]) == "ilimitado",
                    account_email=str(padded[12]).strip().casefold(),
                )
            )
        return records

    @staticmethod
    def _renewal_month(value: str) -> tuple[int, int] | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        normalized = raw.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
            return parsed.year, parsed.month
        except ValueError:
            pass
        for pattern in ("%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(raw, pattern)
                return parsed.year, parsed.month
            except ValueError:
                continue
        return None

    def _renew_client_quota_if_needed(self, record: AccessRecord) -> AccessRecord:
        if record.unlimited:
            return record
        now = datetime.now(timezone.utc)
        current_month = (now.year, now.month)
        if record.assigned == CLIENT_MONTHLY_SCRAPES and self._renewal_month(record.renewed_at) == current_month:
            return record
        row = record.row
        formulas = [
            CLIENT_MONTHLY_SCRAPES,
            0,
            f'=IF(B{row}="Administrador";"Sin límite";MAX(E{row}-F{row};0))',
            f'=IF(B{row}="Administrador";"";IFERROR(G{row}/E{row};0))',
            f'=IF(B{row}="Administrador";"Ilimitado";IF(G{row}=0;"Agotado";IF(H{row}<=20%;"Crítico";IF(H{row}<=50%;"Atención";"Disponible"))))',
            now.date().isoformat(),
        ]
        self._update(f"'{self.settings.google_access_tab}'!E{row}:J{row}", [formulas])
        return AccessRecord(
            record.row,
            record.email,
            record.role,
            record.state,
            CLIENT_MONTHLY_SCRAPES,
            0,
            now.date().isoformat(),
        )

    def get_access(self, email: str) -> AccessRecord | None:
        normalized = email.strip().casefold()
        records = self.access_records()
        record = next(
            (item for item in records if item.email == normalized and is_active_access_state(item.state)),
            None,
        )
        if not record or not record.account_email:
            return record
        owner = next(
            (item for item in records if item.email == record.account_email and is_active_access_state(item.state)),
            None,
        )
        # An alias must not grant admin access, chain to another alias, or
        # outlive the original client's authorization.
        if (
            not owner
            or owner.account_email
            or is_admin_role(owner.role)
            or is_admin_role(record.role)
            or owner.email == record.email
        ):
            return None
        return record

    def reconciled_access(self, record: AccessRecord) -> AccessRecord:
        """Return the effective quota using successful executions in this renewal cycle.

        Older successful runs may exist in ``Ejecuciones`` even when the legacy
        counter in ``Accesos`` was not incremented.  The execution log is the
        auditable source for that gap.  Count every completed run attached to
        the account (including runs launched by an administrator), from the
        exact renewal boundary, while ignoring duplicate execution IDs.
        """
        if record.unlimited:
            return record
        raw_renewal = str(record.renewed_at or "").strip()
        renewal_start = None
        try:
            renewal_start = datetime.fromisoformat(raw_renewal.replace("Z", "+00:00"))
        except ValueError:
            # The Sheets Values API normally returns dates formatted with the
            # spreadsheet locale (es_ES), not as ISO strings.
            for pattern in ("%d/%m/%Y", "%Y-%m-%d", "%m/%d/%Y"):
                try:
                    renewal_start = datetime.strptime(raw_renewal, pattern)
                    break
                except ValueError:
                    continue
        if renewal_start is None:
            return record
        if renewal_start.tzinfo is None:
            renewal_start = renewal_start.replace(tzinfo=timezone.utc)
        else:
            renewal_start = renewal_start.astimezone(timezone.utc)
        successful_ids: set[str] = set()
        for execution in self.quota_executions(record.email):
            if not str(execution.get("status") or "").casefold().startswith("complet"):
                continue
            if execution.get("execution_origin") == "admin_diagnostic" and is_admin_role(execution.get("actor_role", "")):
                continue
            execution_id = str(execution.get("execution_id") or "").strip()
            if not execution_id:
                continue
            try:
                created_at = datetime.fromisoformat(str(execution.get("created_at") or "").strip().replace("Z", "+00:00"))
            except ValueError:
                continue
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            else:
                created_at = created_at.astimezone(timezone.utc)
            if created_at >= renewal_start:
                successful_ids.add(execution_id)
        # Never reopen quota merely because an older execution row is missing;
        # Sheets remains authoritative when its counter is already higher.
        effective_used = min(
            record.assigned,
            max(record.used, len(successful_ids) * SCRAPES_PER_SUCCESSFUL_RESEARCH),
        )
        return record if effective_used == record.used else replace(record, used=effective_used)

    def onboarding_sources(self, email: str | None = None, limit: int = 200) -> list[OnboardingSource]:
        rows = self._get(f"'{self.settings.google_onboarding_tab}'!A1:ZZ1000")
        if not rows:
            return []
        headers = [str(value).strip() for value in rows[0]]
        normalized_email = email.strip().lower() if email else None
        sources: list[OnboardingSource] = []
        seen_ids: set[str] = set()
        for row in reversed(rows[1:]):
            padded = row + [""] * max(0, len(headers) - len(row))
            record = dict(zip(headers, padded, strict=False))
            source = OnboardingSource.from_sheet_record(record)
            if not source.record_id or source.record_id in seen_ids:
                continue
            seen_ids.add(source.record_id)
            if normalized_email and source.email != normalized_email:
                continue
            sources.append(source)
            if len(sources) >= limit:
                break
        return sources

    def get_onboarding_source(self, record_id: str, email: str | None = None) -> OnboardingSource | None:
        normalized_id = record_id.strip()
        return next(
            (source for source in self.onboarding_sources(email=email) if source.record_id == normalized_id),
            None,
        )

    def update_onboarding_field(self, record_id: str, field: str, before: str, value: str,
                                *, owner_email: str) -> OnboardingSource:
        from app.prospecting_guide import INTAKE_EDITABLE

        if field not in INTAKE_EDITABLE:
            raise PermissionError("Este dato no se puede cambiar desde la ficha")
        if len(value) > 50000:
            raise ValueError("El campo admite como máximo 50.000 caracteres")
        table = f"'{self.settings.google_onboarding_tab}'"
        rows = self._get(f"{table}!A1:ZZ")
        headers = [str(item).strip() for item in rows[0]] if rows else []
        if headers.count("ID registro") != 1 or headers.count(field) != 1:
            raise OnboardingEditConflict("No se encontró una columna única para este dato. Recarga la ficha.")
        id_column, column = headers.index("ID registro"), headers.index(field)
        matches = [(number, row) for number, row in enumerate(rows[1:], 2)
                   if id_column < len(row) and str(row[id_column]).strip() == record_id]
        if len(matches) != 1:
            raise OnboardingEditConflict("No se encontró una ficha única. Recarga la página.")
        number, row = matches[0]
        record = dict(zip(headers, row + [""] * max(0, len(headers) - len(row))))
        source = OnboardingSource.from_sheet_record(record)
        if source.email != owner_email.strip().casefold():
            raise PermissionError("La ficha ya no pertenece a esta cuenta")
        current = str(record.get(field) or "").strip()
        value = value.strip()
        if current == value:
            return source
        if current != before:
            raise OnboardingEditConflict("Otra persona cambió este dato. Recarga la ficha antes de guardar.")
        candidate = OnboardingSource.from_sheet_record({**record, field: value})
        if candidate.email != source.email:
            raise PermissionError("El correo de acceso se gestiona con la administración")
        cell = f"{table}!{_column_letter(column + 1)}{number}"
        self._update_raw(cell, [[value]])
        self._read_cache = None
        persisted = self._get(cell)
        if not persisted or not persisted[0]:
            actual = ""
        else:
            actual = str(persisted[0][0])
        if actual != value:
            raise RuntimeError("No se pudo confirmar el dato guardado. Recarga la ficha antes de repetir.")
        record[field] = value
        return OnboardingSource.from_sheet_record(record)

    def _update_raw(self, a1_range: str, values: list[list]) -> None:
        """Store client text literally: leading '=' must never become a formula."""
        response = self._session().put(
            f"{self._base}/{quote(a1_range, safe='')}",
            params={"valueInputOption": "RAW"},
            json={"range": a1_range, "majorDimension": "ROWS", "values": values}, timeout=30,
        )
        response.raise_for_status()

    def update_short_onboarding_profile(self, record_id: str, profile: dict[str, str]) -> bool:
        """Update only allowlisted profile cells of a short signup, never an existing full form."""
        rows = self._get(f"'{self.settings.google_onboarding_tab}'!A1:ZZ1000")
        if not rows:
            return False
        headers = [str(value).strip() for value in rows[0]]
        index = {header: column for column, header in enumerate(headers)}
        required = {"ID registro", "Modalidad alta", "Estado perfil"}
        if not required.issubset(index):
            raise RuntimeError("Faltan encabezados del alta breve en Onboarding")
        for row_number, row in enumerate(rows[1:], start=2):
            value = lambda header: str(row[index[header]] if index[header] < len(row) else "").strip()
            if value("ID registro") != record_id:
                continue
            if value("Modalidad alta") != "Breve":
                raise PermissionError("La ficha no pertenece al alta breve")
            if value("Estado perfil") not in {"Pendiente", "Error análisis"}:
                return False
            allowed = {
                "Actividad", "Servicio prioritario", "Servicios", "Sectores", "Público",
                "Perfil ideal detallado", "Estado perfil", "Origen perfil", "Fecha perfil",
                "Preparación prospección",
            }
            updates = []
            for header, content in profile.items():
                if header not in allowed or header not in index:
                    continue
                column = _column_letter(index[header] + 1)
                clean = str(content or "")[:1000]
                if clean.startswith(("=", "+", "-", "@")):
                    clean = "'" + clean
                updates.append({"range": f"'{self.settings.google_onboarding_tab}'!{column}{row_number}", "values": [[clean]]})
            if not updates:
                return False
            session = self._session()
            response = session.post(
                f"{self._base}:batchUpdate",
                json={"valueInputOption": "USER_ENTERED", "data": updates},
                timeout=30,
            )
            response.raise_for_status()
            return True
        return False

    def check_scrape_limit(self, email: str) -> AccessRecord:
        with _quota_lock:
            record = self.get_access(email)
            if record and record.account_email:
                record = self.get_access(record.account_email)
            if not record:
                raise PermissionError("Correo no autorizado o inactivo")
            record = self.reconciled_access(record)
            if not record.unlimited and not record.has_available_scrape:
                raise ScrapeQuotaExceeded("Límite de raspados alcanzado. Contacta con soporte.")
            return record

    def consume_successful_scrape(self, email: str) -> AccessRecord:
        with _quota_lock:
            record = self.get_access(email)
            if record and record.account_email:
                record = self.get_access(record.account_email)
            if not record:
                raise PermissionError("Correo no autorizado o inactivo")
            record = self.reconciled_access(record)
            if not record.unlimited and not record.has_available_scrape:
                raise ScrapeQuotaExceeded("Límite de raspados alcanzado. Contacta con soporte.")
            used_after_scrape = record.used + SCRAPES_PER_SUCCESSFUL_RESEARCH
            self._update(f"'{self.settings.google_access_tab}'!F{record.row}", [[used_after_scrape]])
            return AccessRecord(
                record.row,
                record.email,
                record.role,
                record.state,
                record.assigned,
                used_after_scrape,
                record.renewed_at,
                record.unlimited,
            )

    def append_execution(
        self,
        *,
        execution_id: str,
        email: str,
        company: str,
        website: str,
        status: str,
        model: str,
        prompt_tokens: int,
        output_tokens: int,
        total_tokens: int,
        error: str = "",
        onboarding_id: str = "",
        productora: str = "",
        web_search_calls: int = 0,
        web_search_call_limit: int = 5,
        search_queries: list[str] | None = None,
        research_sources: list[dict] | None = None,
        no_prospect_reason: str = "",
        research_summary: str = "",
        search_configuration: dict | None = None,
        adjustments: dict | None = None,
        research_provider: str = "OpenAI Responses API + web_search",
        search_trace: list[dict] | None = None,
        duplicates_discarded: int = 0,
        actor_email: str = "",
        actor_role: str = "",
        execution_origin: str = "manual",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._append(
            f"'{self.settings.google_executions_tab}'!A:AA",
            [[
                execution_id, now, email, company, website, status, model, prompt_tokens, output_tokens,
                total_tokens, error, onboarding_id, productora, web_search_calls, web_search_call_limit,
                json.dumps(search_queries or [], ensure_ascii=False),
                json.dumps(research_sources or [], ensure_ascii=False), no_prospect_reason, research_summary,
                json.dumps(search_configuration or {}, ensure_ascii=False), json.dumps(adjustments or {}, ensure_ascii=False),
                research_provider, json.dumps(search_trace or [], ensure_ascii=False), duplicates_discarded,
                actor_email.strip().lower(), actor_role.strip(), execution_origin.strip() or "manual",
            ]],
        )

    def append_prospect(self, values: dict) -> None:
        evidence = values.get("evidence") or []
        social = values.get("social_links") or {}
        self._append(
            f"'{self.settings.google_sheet_tab}'!A:AT",
            [[
                values.get("execution_id", ""),
                values.get("email", ""),
                datetime.now(timezone.utc).isoformat(),
                values.get("company", ""),
                values.get("website", ""),
                values.get("title", ""),
                values.get("description", ""),
                values.get("sector", ""),
                values.get("business_model", ""),
                values.get("city", ""),
                values.get("employees", ""),
                values.get("score", ""),
                values.get("classification", ""),
                values.get("summary", ""),
                values.get("entry_angle", ""),
                social.get("linkedin", ""),
                social.get("instagram", ""),
                social.get("facebook", ""),
                social.get("x", ""),
                social.get("youtube", ""),
                social.get("tiktok", ""),
                "\n".join(evidence),
                "Nuevo",
                datetime.now(timezone.utc).isoformat(),
                values.get("onboarding_id", ""),
                values.get("productora", ""),
                json.dumps(values.get("search_queries") or [], ensure_ascii=False),
                values.get("web_search_calls", 0),
                values.get("web_search_call_limit", self.settings.web_search_call_limit),
                json.dumps(values.get("public_contacts") or [], ensure_ascii=False),
                json.dumps(values.get("research_sources") or [], ensure_ascii=False),
                values.get("no_contacts_reason", ""),
                bool(values.get("prospect_found", True)),
                values.get("no_prospect_reason", ""),
                values.get("crm_owner", ""),
                values.get("crm_notes", ""),
                values.get("crm_next_action", ""),
                values.get("crm_follow_up_date", ""),
                json.dumps(values.get("public_signals") or [], ensure_ascii=False),
                values.get("public_signals_status", "No encontrado públicamente"),
                values.get("country", ""),
                values.get("client_type", ""),
                json.dumps(values.get("decision_makers") or [], ensure_ascii=False),
                values.get("warmup_preparation", "No iniciada"),
                values.get("warmup_approval", "Pendiente"),
                json.dumps(values.get("dossier") or {}, ensure_ascii=False),
            ]],
        )

    @staticmethod
    def _json_list(value: object) -> list:
        if isinstance(value, list):
            return value
        try:
            parsed = json.loads(str(value or "[]"))
        except (json.JSONDecodeError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def _json_object(value: object) -> dict:
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(str(value or "{}"))
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _prospect_from_row(row: list) -> dict:
        padded = row + [""] * (len(PROSPECT_HEADERS) - len(row))
        return {
            "execution_id": padded[0],
            "email": padded[1],
            "created_at": padded[2],
            "company": padded[3],
            "website": padded[4],
            "title": padded[5],
            "description": padded[6],
            "sector": padded[7],
            "business_model": padded[8],
            "city": padded[9],
            "employees": padded[10],
            "score": padded[11],
            "classification": padded[12],
            "summary": padded[13],
            "entry_angle": padded[14],
            "social_links": {
                "linkedin": padded[15],
                "instagram": padded[16],
                "facebook": padded[17],
                "x": padded[18],
                "youtube": padded[19],
                "tiktok": padded[20],
            },
            "evidence": [line for line in str(padded[21]).splitlines() if line.strip()],
            "lead_status": normalized_kanban_status(padded[22]),
            "updated_at": padded[23] or padded[2],
            "onboarding_id": padded[24],
            "productora": padded[25],
            "search_queries": SheetStore._json_list(padded[26]),
            "web_search_calls": SheetStore._int(padded[27]),
            "web_search_call_limit": SheetStore._int(padded[28], 5),
            "public_contacts": SheetStore._json_list(padded[29]),
            "research_sources": SheetStore._json_list(padded[30]),
            "no_contacts_reason": padded[31],
            "prospect_found": str(padded[32]).strip().lower() not in {"false", "0", "no"},
            "no_prospect_reason": padded[33],
            "crm_owner": padded[34],
            "crm_notes": padded[35],
            "crm_next_action": padded[36],
            "crm_follow_up_date": padded[37],
            "public_signals": SheetStore._json_list(padded[38]),
            "public_signals_status": padded[39] or "No encontrado públicamente",
            "country": padded[40],
            "client_type": padded[41],
            "decision_makers": SheetStore._json_list(padded[42]),
            "warmup_preparation": padded[43] or "No iniciada",
            "warmup_approval": padded[44] or "Pendiente",
            "dossier": SheetStore._json_object(padded[45]),
        }

    def prospect_feedback_rows(self, email: str, onboarding_id: str) -> list[dict]:
        """Read only the fields used to learn from CRM decisions, excluding dossiers."""
        table = f"'{self.settings.google_sheet_tab}'"
        ranges = ("A2:B", "H2:H", "W2:Y", "AG2:AG", "AO2:AP")
        identifiers, sectors, states, found, markets = [self._get(f"{table}!{columns}") for columns in ranges]
        normalized = email.strip().casefold()
        result = []
        for index, row in enumerate(identifiers):
            if len(row) < 2 or str(row[1]).strip().casefold() != normalized:
                continue
            status = states[index] if index < len(states) else []
            if len(status) < 3 or status[2] != onboarding_id:
                continue
            place = markets[index] if index < len(markets) else []
            result.append({
                "execution_id": row[0], "email": row[1], "onboarding_id": status[2],
                "lead_status": status[0], "sector": sectors[index][0] if index < len(sectors) and sectors[index] else "",
                "country": place[0] if place else "", "client_type": place[1] if len(place) > 1 else "",
                "prospect_found": str(found[index][0]).casefold() not in {"false", "0", "no"}
                if index < len(found) and found[index] else True,
            })
        return result

    def recent_prospects(self, email: str | None, limit: int = 50) -> list[dict]:
        # Sheets appends keep growing; filter the complete table before limiting a client.
        normalized = email.strip().lower() if email else None
        rows = deque(maxlen=limit or None)
        for row in self._iter_values(f"'{self.settings.google_sheet_tab}'!A2:AT"):
            if normalized and (len(row) < 2 or str(row[1]).strip().lower() != normalized):
                continue
            rows.append(row)
        # Convert only the retained scope; release each raw row as its JSON
        # dossier becomes a dict. No other client's dossiers enter a cache.
        output = []
        while rows:
            output.append(self._prospect_from_row(rows.pop()))
        return output

    def get_prospect(self, execution_id: str, email: str | None = None) -> dict | None:
        normalized_id = execution_id.strip()
        return next(
            (item for item in self.recent_prospects(email, limit=1000) if str(item["execution_id"]).strip() == normalized_id),
            None,
        )

    def delete_prospect(self, execution_id: str) -> dict:
        """Delete one exact prospect row. Callers must enforce administrator authorization."""
        rows = self._get(f"'{self.settings.google_sheet_tab}'!A2:AT")
        matches = [
            (row_number, row)
            for row_number, row in enumerate(rows, start=2)
            if row and str(row[0]).strip() == execution_id.strip()
        ]
        if not matches:
            raise LookupError("No se encontro el lead solicitado")
        if len(matches) != 1:
            raise RuntimeError("El identificador del lead no es unico; no se elimino ninguna fila")
        row_number, row = matches[0]
        properties = next(
            (item for item in self._sheet_properties() if item.get("title") == self.settings.google_sheet_tab),
            None,
        )
        if not properties:
            raise RuntimeError("No se encontro la pestaña de prospectos")
        self._batch_update([{
            "deleteDimension": {
                "range": {
                    "sheetId": properties["sheetId"],
                    "dimension": "ROWS",
                    "startIndex": row_number - 1,
                    "endIndex": row_number,
                }
            }
        }])
        return self._prospect_from_row(row)

    def quota_executions(self, email: str) -> list[dict]:
        """Quota needs IDs, dates and outcomes, never research sources or traces."""
        table = f"'{self.settings.google_executions_tab}'"
        entries = self._get(f"{table}!A2:F1000")
        origins = self._get(f"{table}!Y2:AA1000")
        normalized = email.strip().casefold()
        result = []
        for index, row in enumerate(entries):
            if len(row) < 6 or str(row[2]).strip().casefold() != normalized:
                continue
            origin = origins[index] if index < len(origins) else []
            result.append({
                "execution_id": row[0], "created_at": row[1], "status": row[5],
                "actor_role": origin[1] if len(origin) > 1 else "",
                "execution_origin": origin[2] if len(origin) > 2 else "manual",
            })
        return result

    def recent_executions(self, email: str | None, limit: int = 20, *, hide_admin: bool = False) -> list[dict]:
        rows = self._get(f"'{self.settings.google_executions_tab}'!A2:AA1000")
        if email:
            normalized = email.strip().lower()
            rows = [row for row in rows if len(row) > 2 and str(row[2]).strip().lower() == normalized]
        if hide_admin:
            rows = [
                row for row in rows
                if "admin" not in str((row + [""] * 27)[25]).strip().lower()
            ]
        output = []
        seen_execution_ids: set[str] = set()
        for row in reversed(rows[-limit:]):
            padded = row + [""] * (27 - len(row))
            execution_id = str(padded[0]).strip()
            if not execution_id or execution_id in seen_execution_ids:
                continue
            seen_execution_ids.add(execution_id)
            output.append(self._execution_from_row(padded))
        return output

    @classmethod
    def _execution_from_row(cls, row: list) -> dict:
        padded = row + [""] * (27 - len(row))
        execution_id = str(padded[0]).strip()
        return {
            "execution_id": execution_id,
            "created_at": padded[1],
            "email": padded[2],
            "company": padded[3],
            "website": padded[4],
            "status": padded[5],
            "model": padded[6],
            "prompt_tokens": cls._int(padded[7]),
            "output_tokens": cls._int(padded[8]),
            "total_tokens": cls._int(padded[9]),
            "error": padded[10],
            "onboarding_id": padded[11],
            "productora": padded[12],
            "web_search_calls": cls._int(padded[13]),
            "web_search_call_limit": cls._int(padded[14], 5),
            "search_queries": cls._json_list(padded[15]),
            "research_sources": cls._json_list(padded[16]),
            "no_prospect_reason": padded[17],
            "research_summary": padded[18],
            "search_configuration": cls._json_object(padded[19]),
            "adjustments": cls._json_object(padded[20]),
            "research_provider": padded[21] or "OpenAI Responses API + web_search",
            "search_trace": cls._json_list(padded[22]),
            "duplicates_discarded": cls._int(padded[23]),
            "actor_email": str(padded[24]).strip().lower(),
            "actor_role": str(padded[25]).strip(),
            "execution_origin": str(padded[26]).strip() or "manual",
        }

    def prospect_metrics(self, email: str | None) -> dict:
        rows = self._get(f"'{self.settings.google_sheet_tab}'!A2:Y")
        if email:
            normalized = email.strip().casefold()
            rows = [row for row in rows if len(row) > 1 and str(row[1]).strip().casefold() == normalized]
        classifications = {"green": 0, "yellow": 0, "red": 0}
        statuses = {status: 0 for status in KANBAN_STATUSES}
        for row in rows:
            prospect = row + [""] * max(0, 25 - len(row))
            classification = str(prospect[12]).strip().lower()
            if classification in classifications:
                classifications[classification] += 1
            status = normalized_kanban_status(prospect[22])
            if status in statuses:
                statuses[status] += 1
        return {"total": len(rows), "classifications": classifications, "statuses": statuses}

    def update_prospect_status(self, execution_id: str, email: str, status: str, *, is_admin: bool = False) -> dict:
        raw_status = " ".join(str(status or "").split())
        if not raw_status or len(raw_status) > 40 or any(character in raw_status for character in "<>\r\n\t"):
            raise ValueError("Estado Kanban no válido")
        status = normalized_kanban_status(raw_status)
        rows = self._get(f"'{self.settings.google_sheet_tab}'!A2:AT")
        normalized_email = email.strip().lower()
        for row_number, row in enumerate(rows, start=2):
            padded = row + [""] * (len(PROSPECT_HEADERS) - len(row))
            if str(padded[0]).strip() != execution_id.strip():
                continue
            if not is_admin and str(padded[1]).strip().lower() != normalized_email:
                raise PermissionError("No puedes modificar un lead de otra cuenta")
            now = datetime.now(timezone.utc).isoformat()
            self._retry_status_write(
                lambda: self._update(f"'{self.settings.google_sheet_tab}'!W{row_number}:X{row_number}", [[status, now]])
            )
            padded[22] = status
            padded[23] = now
            return self._prospect_from_row(padded)
        raise LookupError("No se encontro el lead solicitado")

    def update_prospect_crm(
        self,
        execution_id: str,
        email: str,
        *,
        status: str,
        owner: str,
        notes: str,
        next_action: str,
        follow_up_date: str,
        warmup_preparation: str,
        warmup_approval: str,
        is_admin: bool = False,
    ) -> dict:
        rows = self._get(f"'{self.settings.google_sheet_tab}'!A2:AT")
        normalized_email = email.strip().lower()
        for row_number, row in enumerate(rows, start=2):
            padded = row + [""] * (len(PROSPECT_HEADERS) - len(row))
            if str(padded[0]).strip() != execution_id.strip():
                continue
            if not is_admin and str(padded[1]).strip().lower() != normalized_email:
                raise PermissionError("No puedes modificar un lead de otra cuenta")
            now = datetime.now(timezone.utc).isoformat()
            self._update(f"'{self.settings.google_sheet_tab}'!W{row_number}:X{row_number}", [[status, now]])
            self._update(
                f"'{self.settings.google_sheet_tab}'!AI{row_number}:AL{row_number}",
                [[owner, notes, next_action, follow_up_date]],
            )
            self._update(
                f"'{self.settings.google_sheet_tab}'!AR{row_number}:AS{row_number}",
                [[warmup_preparation, warmup_approval]],
            )
            padded[22:24] = [status, now]
            padded[34:38] = [owner, notes, next_action, follow_up_date]
            padded[43:45] = [warmup_preparation, warmup_approval]
            return self._prospect_from_row(padded)
        raise LookupError("No se encontro el lead solicitado")

    def latest_execution_for_onboarding(self, onboarding_id: str) -> dict | None:
        # Source cards need one execution, not 1,000 decoded traces per card.
        # Preserve the last-1,000 boundary and global execution-ID deduplication.
        rows = self._get(f"'{self.settings.google_executions_tab}'!A2:AA1000")
        seen = set()
        for row in reversed(rows[-1000:]):
            key = str(row[0]).strip() if row else ""
            if not key or key in seen:
                continue
            seen.add(key)
            if (row[11] if len(row) > 11 else "") == onboarding_id:
                return self._execution_from_row(row)
        return None

    def existing_prospect_keys(self, onboarding_id: str) -> set[str]:
        from app.dedupe import company_dedupe_key

        return {
            company_dedupe_key({"commercial_name": row[3], "website": row[4], "city": row[9]})
            for row in self._get(f"'{self.settings.google_sheet_tab}'!A2:Y")
            if len(row) > 24 and row[24] == onboarding_id
        }

    def refresh_dashboard_summary(self) -> dict:
        """Return the live summary without overwriting the formatted Sheets dashboard."""
        metrics = self.prospect_metrics(None)
        global_metrics = self.global_metrics()
        statuses = metrics["statuses"]
        return {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "active_users": global_metrics["active_users"],
            "prospects": metrics["total"],
            "new": statuses["Nuevo"],
            "approved": statuses["Aprobado para descarga"],
            "discarded": statuses["Descartado"],
            "executions_completed": global_metrics["openai_requests_used"],
            "executions_failed": global_metrics["failed_requests"],
            "web_search_calls": global_metrics["openai_web_search_calls_used"],
            "openai_configured": bool(self.settings.openai_api_key),
            "web_search_limit_per_execution": self.settings.web_search_call_limit,
        }

    def global_metrics(self) -> dict:
        records = [record for record in self.access_records() if record.state.lower() == "activo"]
        assigned = sum(record.assigned for record in records)
        used = sum(record.used for record in records)
        execution_rows = self._get(f"'{self.settings.google_executions_tab}'!F2:F1000")
        completed_requests = sum(
            1 for row in execution_rows if row and str(row[0]).strip().lower().startswith("completado")
        )
        failed_requests = sum(
            1 for row in execution_rows if row and str(row[0]).strip().lower() == "fallido"
        )
        remaining = max(0, assigned - used)
        ratio = remaining / assigned if assigned else 0
        state = "green" if ratio > 0.5 else "yellow" if ratio > 0.2 else "red"
        return {
            "active_users": len(records),
            "assigned": assigned,
            "used": used,
            "remaining": remaining,
            "remaining_ratio": ratio,
            "state": state,
            "openai_internal_budget": self.settings.openai_request_budget,
            "openai_requests_used": completed_requests,
            "openai_requests_remaining": max(0, self.settings.openai_request_budget - completed_requests),
            "openai_web_search_calls_used": sum(
                self._int(row[0]) for row in self._get(f"'{self.settings.google_executions_tab}'!N2:N1000") if row
            ),
            "failed_requests": failed_requests,
        }
