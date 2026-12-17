"""Login gate: one admin user from environment values, signed session cookie, default-deny middleware.

No default password exists. ADMIN_USER, ADMIN_PASSWORD_HASH and SECRET_KEY must be set or the app refuses to start.
Create the hash with:  python -m app.cli hash-password
"""
from __future__ import annotations
import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.config import Settings

COOKIE = "shorts_session"
ITERATIONS = 600_000
PUBLIC_EXACT = {"/login", "/health", "/theme.css"}
PUBLIC_PREFIX = ("/static/",)
INTEGRATE_PREFIX = "/api/integrate/"  # the only surface a bearer token can reach
MAX_FAILS, FAIL_WINDOW_S = 5, 300


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256:{iterations}:{salt.hex()}:{dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, want = stored.split(":")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), want)
    except (ValueError, TypeError):
        return False


def require_config(s: Settings) -> None:
    missing = [n for n, v in (("ADMIN_USER", s.admin_user), ("ADMIN_PASSWORD_HASH", s.admin_password_hash)) if not v]
    if len(s.secret_key) < 32:
        missing.append("SECRET_KEY (at least 32 characters)")
    if missing:
        raise RuntimeError("Login is required and not configured. Set: " + ", ".join(missing)
                           + ". Create a password hash with: python -m app.cli hash-password")
    if not s.admin_password_hash.startswith("pbkdf2_sha256:"):
        raise RuntimeError("ADMIN_PASSWORD_HASH is not a pbkdf2_sha256 hash. Create one with: python -m app.cli hash-password")


def _fingerprint(s: Settings) -> str:
    return hashlib.sha256(s.admin_password_hash.encode()).hexdigest()[:16]  # a new password invalidates old sessions


def make_token(s: Settings, now: float | None = None) -> str:
    body = {"u": s.admin_user, "f": _fingerprint(s), "exp": int((now or time.time()) + s.session_hours * 3600)}
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).decode()
    sig = hmac.new(s.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def valid_token(s: Settings, token: str | None, now: float | None = None) -> bool:
    if not token or "." not in token:
        return False
    raw, sig = token.rsplit(".", 1)
    want = hmac.new(s.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return False
    try:
        body = json.loads(base64.urlsafe_b64decode(raw.encode()))
    except (ValueError, TypeError):
        return False
    return (body.get("u") == s.admin_user and body.get("f") == _fingerprint(s)
            and body.get("exp", 0) > (now or time.time()))


def safe_next(value: str) -> str:
    return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else "/"


def bearer_ok(s: Settings, request: Request) -> bool:
    """Trusted server-to-server callers authenticate with `Authorization: Bearer <SHORTS_API_TOKEN>`.
    Constant-time compare; the token comes from the environment only and is never logged."""
    if not s.shorts_api_token:
        return False
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(auth[7:].strip().encode(), s.shorts_api_token.encode())


def install(api: FastAPI, s: Settings, tpl) -> None:
    require_config(s)
    fails: dict[str, list[float]] = {}

    def locked(ip: str) -> bool:
        now = time.time()
        fails[ip] = [t for t in fails.get(ip, []) if now - t < FAIL_WINDOW_S]
        return len(fails[ip]) >= MAX_FAILS

    @api.middleware("http")
    async def gate(request: Request, call_next):
        path = request.url.path
        integration = path.startswith(INTEGRATE_PREFIX)
        if integration:
            resp = (await call_next(request) if bearer_ok(s, request)
                    else JSONResponse({"detail": "integration authorization required"}, status_code=401))
        elif path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIX) or valid_token(s, request.cookies.get(COOKIE)):
            resp = await call_next(request)
        elif request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            target = path + (f"?{request.url.query}" if request.url.query else "")
            resp = RedirectResponse(f"/login?next={quote(target, safe='')}", 303)
        else:
            resp = JSONResponse({"detail": "login required"}, status_code=401)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
                                "style-src 'self' 'unsafe-inline'; script-src 'self'; "
                                "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
        if integration or path == "/login" or resp.status_code in (401, 303):
            resp.headers["Cache-Control"] = "no-store"
        elif path.startswith(PUBLIC_PREFIX) or path == "/theme.css":
            resp.headers["Cache-Control"] = "no-cache"  # revalidate every load: a deploy must not leave stale js/css in browsers
        return resp

    def page(request: Request, nxt: str, error: str = "", status: int = 200):
        return tpl.TemplateResponse(request, "login.html", {"next": safe_next(nxt), "error": error}, status_code=status)

    @api.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        if valid_token(s, request.cookies.get(COOKIE)):
            return RedirectResponse(safe_next(next), 303)
        return page(request, next)

    @api.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
        ip = request.client.host if request.client else "?"
        if locked(ip):
            return page(request, next, "Too many failed attempts. Try again in a few minutes.", 429)
        user_ok = hmac.compare_digest(username.encode(), s.admin_user.encode())
        pass_ok = verify_password(password, s.admin_password_hash)  # always run: no timing hint about the user name
        if not (user_ok and pass_ok):
            fails.setdefault(ip, []).append(time.time())
            return page(request, next, "Wrong user name or password.", 401)
        fails.pop(ip, None)
        resp = RedirectResponse(safe_next(next), 303)
        resp.set_cookie(COOKIE, make_token(s), max_age=s.session_hours * 3600, httponly=True, samesite="lax",
                        secure=s.cookie_secure, path="/")
        return resp

    @api.post("/logout")
    def logout():
        resp = RedirectResponse("/login", 303)
        resp.delete_cookie(COOKIE, path="/")
        return resp
