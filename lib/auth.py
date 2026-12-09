"""Single-user password gate. HMAC-signed session cookie, no extra deps."""
import os, time, hmac, hashlib, base64
from fastapi import Request, Response
from fastapi.responses import RedirectResponse, JSONResponse

SESSION_COOKIE = "yomie_session"
SESSION_TTL = 30 * 24 * 3600  # 30 days


def _secret() -> bytes:
    s = os.getenv("SESSION_SECRET")
    if not s:
        raise RuntimeError("SESSION_SECRET env var required for auth")
    return s.encode()


def make_token(ttl: int = SESSION_TTL) -> str:
    exp = int(time.time()) + ttl
    payload = str(exp).encode()
    sig = hmac.new(_secret(), payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload + b"." + sig).decode().rstrip("=")


def verify_token(token: str) -> bool:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode())
        payload, sig = raw.rsplit(b".", 1)
        expected = hmac.new(_secret(), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return False
        return int(payload.decode()) > int(time.time())
    except Exception:
        return False


def password_matches(submitted: str) -> bool:
    expected = os.getenv("APP_PASSWORD")
    if not expected:
        raise RuntimeError("APP_PASSWORD env var required for auth")
    return hmac.compare_digest(submitted.encode(), expected.encode())


def auth_enabled() -> bool:
    return bool(os.getenv("APP_PASSWORD") and os.getenv("SESSION_SECRET"))


# Paths that bypass auth (the login flow itself, plus the favicon/etc.)
_PUBLIC = {"/login", "/favicon.ico", "/robots.txt", "/health",
           "/ankiconnect"}   # key-authenticated (api/main.py _anki_key) — extensions have no cookie


async def auth_middleware(request: Request, call_next):
    # If auth env vars aren't configured (e.g. local dev), let everything through.
    # Set APP_PASSWORD and SESSION_SECRET in your deploy env to enforce.
    if not auth_enabled():
        return await call_next(request)

    path = request.url.path
    if path in _PUBLIC or path.startswith("/login"):
        return await call_next(request)

    token = request.cookies.get(SESSION_COOKIE)
    if token and verify_token(token):
        return await call_next(request)

    # API calls get 401; page navigations get redirected to /login
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return RedirectResponse("/login", status_code=302)
