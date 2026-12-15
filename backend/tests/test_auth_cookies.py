from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.core.cookies import clear_auth_cookies, set_auth_cookies
from starlette.responses import Response


def _headers(response: Response) -> dict[str, str]:
    return {c.split(";", 1)[0].split("=", 1)[0]: c for c in response.headers.getlist("set-cookie")}


def _set(monkeypatch, *, secure: bool) -> dict[str, str]:
    monkeypatch.setattr(settings, "cookie_secure", secure)
    monkeypatch.setattr(settings, "cookie_samesite", "lax")
    now = datetime.now(timezone.utc)
    response = Response()
    set_auth_cookies(
        response,
        access_token="access-value",
        refresh_token="refresh-value",
        access_expires_at=now + timedelta(minutes=15),
        refresh_expires_at=now + timedelta(days=7),
    )
    return _headers(response)


def test_auth_cookies_flags_and_paths_in_production(monkeypatch) -> None:
    cookies = _set(monkeypatch, secure=True)
    access = cookies[settings.access_cookie_name]
    refresh = cookies[settings.refresh_cookie_name]

    for header in (access, refresh):
        assert "HttpOnly" in header
        assert "Secure" in header
        assert "SameSite=lax" in header
        assert "Max-Age=" in header and int(header.split("Max-Age=")[1].split(";")[0]) > 0

    assert "Path=/" in access
    assert "Path=/api/v1/auth" in refresh
    assert "access-value" in access and "refresh-value" in refresh


def test_auth_cookies_not_secure_when_configured(monkeypatch) -> None:
    cookies = _set(monkeypatch, secure=False)
    assert "Secure" not in cookies[settings.access_cookie_name]
    assert "HttpOnly" in cookies[settings.access_cookie_name]


def test_clear_auth_cookies_empties_with_matching_paths(monkeypatch) -> None:
    monkeypatch.setattr(settings, "cookie_secure", True)
    response = Response()
    clear_auth_cookies(response)
    cookies = _headers(response)

    for name, path in (
        (settings.access_cookie_name, "Path=/;"),
        (settings.refresh_cookie_name, "Path=/api/v1/auth"),
    ):
        header = cookies[name]
        # Exact empty value: a stale non-empty value must fail here.
        assert header.split(";", 1)[0] == f'{name}=""', header
        assert "Max-Age=0" in header
        assert path in header
        assert "HttpOnly" in header
        assert "Secure" in header
        assert "SameSite=lax" in header


def test_auth_cookie_defaults_are_secure_and_lax() -> None:
    # Defaults pinned without monkeypatch wiring (review nit).
    assert settings.cookie_secure is True
    assert settings.cookie_samesite == "lax"
