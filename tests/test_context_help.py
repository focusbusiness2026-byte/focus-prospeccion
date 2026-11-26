from types import SimpleNamespace

from starlette.requests import Request

from app import main
from app.auth import Identity


def portal():
    request = Request({"type": "http", "method": "GET", "path": "/portal", "headers": []})
    return main._template(request, "portal.html", identity=Identity("review@example.test", "Cliente", "test"), radar_portal_url="").body.decode()


def test_help_is_enabled_in_production_without_changing_portal_navigation(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(app_env="production"))
    body = portal()
    assert "/static/context-help.js?v=" in body
    assert "/static/context-help.css?v=" in body
    assert 'href="#dashboard"' in body
    assert 'href="#sources"' in body
    assert 'id="guide-start"' in body


def test_development_does_not_load_the_production_help_implicitly(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(app_env="development"))
    assert "/static/context-help.js" not in portal()
