"""Configuration boundary for the shared-Sheets replica, never the main app."""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import httpx

COPY_SERVICE_ID = "srv-dbtdgj1srm7s73avjjag"
ORIGINAL_WORKBOOK = "1FTWbZ1gDpA4RezEz89w9PmbRjwx_2bX2mhzF67V8wiE"
ORIGINAL_HOSTS = {"prospeccion.focusbusinesslab.es", "focus-prospeccion-fb.onrender.com"}
ORIGINAL_BACKEND = "https://prospeccion.focusbusinesslab.es"


def validate_replica(settings, environment):
    """Fail closed; only the explicitly authorized shared workbook is accepted."""
    service = environment.get("RENDER_SERVICE_ID")
    if service and service != COPY_SERVICE_ID:
        raise RuntimeError("REPLICA_SERVICE_MISMATCH")
    if (environment.get("REPLICA_DATA_MODE") != "shared"
            or environment.get("REPLICA_EXPECTED_GOOGLE_SHEET_ID") != ORIGINAL_WORKBOOK
            or settings.google_sheet_id != ORIGINAL_WORKBOOK):
        raise RuntimeError("REPLICA_WORKBOOK_NOT_CONFIRMED")
    if environment.get("REPLICA_SCHEDULER_OWNER") != "original":
        raise RuntimeError("REPLICA_REQUIRES_SINGLE_SCHEDULER")
    if (settings.app_env != "production" or not settings.central_auth_enabled
            or not settings.google_sheets_enabled):
        raise RuntimeError("REPLICA_REQUIRES_PRODUCTION_AUTH_AND_SHEETS")
    if environment.get("REPLICA_STATE_OWNER") != "original":
        raise RuntimeError("REPLICA_REQUIRES_SINGLE_STATE_WRITER")
    public = urlsplit(settings.public_base_url)
    central = urlsplit(settings.central_auth_url)
    # The existing central session cookie is restricted to this parent domain.
    # Never extract/copy a cookie to make an onrender.com host appear logged in.
    if (public.scheme != "https" or public.hostname in ORIGINAL_HOSTS
            or not (public.hostname or "").endswith(".focusbusinesslab.es")
            or public.path not in {"", "/"} or public.username or public.password
            or public.query or public.fragment):
        raise RuntimeError("REPLICA_NEEDS_EXISTING_COMPATIBLE_PRIVATE_HOST")
    if central.scheme != "https" or central.hostname != "onboarding.focusbusinesslab.es":
        raise RuntimeError("REPLICA_AUTH_SOURCE_MISMATCH")


@asynccontextmanager
async def shared_workbook_lifespan(_app):
    # The official service owns all scheduled work on the SAME workbook.
    # No second automation/profile/keepalive loop may run in this process.
    # UI/API scheduling remains the original implementation and shared state.
    yield


async def forward_operation(request: Request):
    """Use the declared common backend; never read/export a browser session.

    These are the current HTTP request's two normal application cookies. They
    are not copied from another browser/profile or stored, logged or exposed.
    The fixed same-project backend must validate identity, roles and CSRF.
    """
    if not request.cookies.get("focus_session"):
        return JSONResponse({"detail": "Inicia sesion para continuar"}, status_code=401)
    headers = {}
    for name in ("content-type", "x-csrf-token", "origin"):
        if request.headers.get(name):
            headers[name] = request.headers[name]
    cookies = {key: request.cookies[key] for key in ("focus_session", "focus_csrf")
               if key in request.cookies}
    url = ORIGINAL_BACKEND + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    try:
        async with httpx.AsyncClient(timeout=360.0, follow_redirects=False) as client:
            upstream = await client.request(request.method, url, headers=headers,
                                            cookies=cookies, content=await request.body())
    except httpx.HTTPError:
        return JSONResponse({"detail": "El motor compartido no respondió; consulta el estado antes de repetir."}, status_code=502)
    # No provider cookies, compression/content-length or incidental headers.
    response_headers = {key: upstream.headers[key] for key in
                        ("content-type", "content-disposition", "cache-control")
                        if key in upstream.headers}
    return Response(content=upstream.content, status_code=upstream.status_code, headers=response_headers)


def waiting_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"status": "ok", "replica": "awaiting_private_configuration", "ready": False}

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    def unavailable(path: str):
        return JSONResponse({"detail": "La réplica protegida está pendiente de configuración."}, status_code=503)

    return app


def activate_replica(settings, environment):
    validate_replica(settings, environment)
    from app import main
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app = main.app
    app.router.lifespan_context = shared_workbook_lifespan
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[
        urlsplit(settings.public_base_url).hostname,
        "focus-prospeccion-revision-20261116.onrender.com",
    ])

    @app.middleware("http")
    async def replica_boundary(request: Request, call_next):
        # The existing onboarding is already connected to the SAME workbook and
        # original processor. Do not duplicate its trigger/profile preparation.
        if request.url.path.startswith("/api/internal/"):
            return JSONResponse({"detail": "El servicio original procesa los disparadores compartidos."}, status_code=409)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/auth/"):
            response = await forward_operation(request)
        elif request.url.path == "/health":
            response = JSONResponse({"status": "ok", "replica": "shared-original-backend",
                                     "scheduler_owner": "original", "state_writer": "original"})
        else:
            response = await call_next(request)
        response.headers["X-Focus-Environment"] = "protected-shared-replica"
        response.headers["Cache-Control"] = "no-store"
        return response

    return app
