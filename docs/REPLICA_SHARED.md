# Protected replica with an explicitly shared backend

This candidate starts from official main `518d303`. The user selected the SAME
active workbook on 14 December 2026. It is not the public fictional demo and it
is not an independently writable database or autonomous backup runtime.

## Runtime contract

The existing Render review service uses
`uvicorn app.connected_review_entrypoint:app --host 0.0.0.0 --port $PORT`.
Only that entry point activates this replica. `app.main` is unchanged.

The replica serves the current portal/templates/assets. All operational API and
authenticated logout requests use the fixed official backend. This is explicit,
not an unnoticed use of production in place of isolated QA. The official backend
continues to validate the current request's identity, roles, product access and
CSRF, and owns quota accounting, live jobs, guided state and Sheets writes. Only
the two application cookies on the current incoming request are forwarded;
no browser profile is read, and no credentials/session values are stored/logged.

The shared workbook's guide is serialized as one snapshot; two independent
writers could overwrite sessions. Likewise the jobs/quotas and background loops
must not be duplicated. Therefore this copy starts NO automation, short-profile
or keepalive loop. Its scheduling UI operates the shared configuration handled
by the existing official worker. Internal onboarding triggers are not forwarded;
the existing onboarding and original worker already process them.

The original AI/Sheets secrets remain in the original service. They are NOT
exported into this repository or copied into the review service for this design.
If the original backend is unavailable, operational calls fail explicitly. This
design must never be represented as an autonomous recovery service.

## Non-secret deployment gates

Leave `REPLICA_ACTIVE` unset or `0` until the existing host, identity/session
compatibility, intended service and readiness checks have been verified.

Required after verification:

- `REPLICA_ACTIVE=1`
- `REPLICA_DATA_MODE=shared`
- `REPLICA_SCHEDULER_OWNER=original`
- `REPLICA_STATE_OWNER=original`
- `REPLICA_EXPECTED_GOOGLE_SHEET_ID`: the exact approved active workbook ID
- `GOOGLE_SHEET_ID`: same approved workbook ID
- `GOOGLE_SHEETS_ENABLED=true`
- `APP_ENV=production`
- `CENTRAL_AUTH_ENABLED=true`
- `CENTRAL_AUTH_URL=https://onboarding.focusbusinesslab.es`
- `PUBLIC_BASE_URL`: VERIFIED existing HTTPS host compatible with the original
  `.focusbusinesslab.es` central session cookie; never the original portal host.

`RENDER_SERVICE_ID`, when provided by Render, must match the designated existing
review service. A missing/mismatched gate prevents serving real data.

Do not silently enable this on an `onrender.com` hostname: the existing central
cookie is not scoped there. No cookie extraction, new broad login permissions,
production auth change, or new DNS/domain resource is included automatically.
Inspect the existing service's custom host first. An absent compatible host is
a deployment dependency, not a reason to bypass authentication.

## Verification and release

Local tests use synthetic sessions and mocked HTTP transport. They verify the
fixed backend, rejection of anonymous calls before network, unchanged backend
CSRF rejection, only the two allowed cookies, no extra background task, strict
configuration, and a cold copy that discloses no clients. They do not prove live
Google login, a provider-backed search, or an external delivery.

Before enabling: confirm service identity and compatible host; branch/build;
anonymous API denial; legitimate administrator sees the expected company scope;
client sees only its allowed accounts; original/replica readonly data agree;
only one scheduled executor exists. Any provider QA must be bounded and cannot
change real client data/quotas in the shared original workbook. Do not label
read-only parity or mocked tests as a new end-to-end search.

Existing official limits, including its legacy prospect row limit, are preserved
by the common backend. Fixing those centrally is not hidden in this copy release.

Rollback: switch ONLY the review service back to its previously recorded branch
and deploy, or set `REPLICA_ACTIVE=0` and deploy. No data migration is needed.
Never roll back the official service or rewrite its workbook. Do not move or
replace the public fictional demo or the private local backup/QA work.
