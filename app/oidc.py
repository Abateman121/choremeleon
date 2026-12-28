"""Sign in with OpenID Connect (v0.29.0), e.g. Authentik.

The admin sets it up on /admin (issuer URL, client ID and secret, groups).
"Sign in with ..." on /login sends the browser to the provider; on the way
back the ID token is checked (signature, issuer, audience, nonce, PKCE via
Authlib) and the groups claim decides what the person gets:

* a member of the parent group: the parent session, exactly like the PIN;
* anyone else the provider lets through (or only members of the family
  group, when one is set): a family session, which gets past the internet
  gate below but not into the parent area.

Internet gate: with "remote_signin_required" on, a visitor from a public
address must sign in before seeing any page. LAN, Docker, VPN and Tailscale
addresses never have to (`auth.is_internet_ip`), so the kids' tablet at home
works as before. This replaces a password prompt in the reverse proxy, which
password managers can't fill and nobody can log out of.

Log out ends the app session and, when it came from the provider, the
provider's session too (its end_session_endpoint).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import notify
from app.auth import (
    FAMILY_SESSION_KEY,
    FAMILY_SUB_KEY,
    SESSION_KEY,
    client_ip,
    family_stamp,
    is_authenticated,
    is_family,
    is_internet_ip,
    parent_stamp,
)
from app.database import SessionLocal, get_db
from app.web import redirect, render

log = logging.getLogger("summer")
router = APIRouter()

OIDC_SESSION_KEY = "oidc_signed_in"
_NEXT_KEY = "oidc_next"

# Paths an internet visitor may load before signing in.
_GATE_FREE = ("/static/", "/auth/oidc/", "/healthz", "/favicon.ico", "/manifest.webmanifest", "/signin")


@dataclass(frozen=True)
class Config:
    enabled: bool
    issuer: str
    client_id: str
    client_secret: str
    button_text: str
    groups_claim: str
    parent_group: str
    family_group: str
    auto_launch: bool
    remote_required: bool

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.issuer and self.client_id and self.client_secret)


def config(db: Session) -> Config:
    get = lambda key: notify.get_setting(db, key).strip()  # noqa: E731
    return Config(
        enabled=get("oidc_enabled") == "true",
        issuer=get("oidc_issuer"),
        client_id=get("oidc_client_id"),
        client_secret=get("oidc_client_secret"),
        button_text=get("oidc_button_text") or "Sign in with SSO",
        groups_claim=get("oidc_groups_claim") or "groups",
        parent_group=get("oidc_parent_group"),
        family_group=get("oidc_family_group"),
        auto_launch=get("oidc_auto_launch") == "true",
        remote_required=get("remote_signin_required") == "true",
    )


# One Authlib client per configuration; rebuilt when the admin changes it.
_client_lock = threading.Lock()
_client_cache: dict[tuple, object] = {}


def _client(cfg: Config):
    from authlib.integrations.starlette_client import OAuth  # imported late: only needed when enabled

    key = (cfg.issuer, cfg.client_id, cfg.client_secret)
    with _client_lock:
        if key not in _client_cache:
            _client_cache.clear()
            oauth = OAuth()
            oauth.register(
                "provider",
                server_metadata_url=cfg.issuer.rstrip("/") + "/.well-known/openid-configuration",
                client_id=cfg.client_id,
                client_secret=cfg.client_secret,
                client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
            )
            _client_cache[key] = oauth.provider
        return _client_cache[key]


async def exchange(request: Request, cfg: Config) -> dict:
    """Trade the callback's code for checked ID-token claims (+ userinfo).
    A separate function so tests can replace the provider."""
    client = _client(cfg)
    token = await client.authorize_access_token(request)
    claims = dict(token.get("userinfo") or {})
    if cfg.groups_claim not in claims:
        try:
            claims.update(await client.userinfo(token=token))
        except Exception:  # noqa: BLE001 - groups are optional; the ID token was already checked
            log.warning("OIDC: could not read userinfo for the groups claim")
    return claims


async def end_session_url(cfg: Config, back_to: str) -> str | None:
    try:
        meta = await _client(cfg).load_server_metadata()
    except Exception:  # noqa: BLE001
        return None
    url = meta.get("end_session_endpoint")
    if not url:
        return None
    return url + ("&" if "?" in url else "?") + urlencode({"client_id": cfg.client_id, "post_logout_redirect_uri": back_to})


def _groups(claims: dict, claim: str) -> set[str]:
    value = claims.get(claim) or []
    if isinstance(value, str):
        value = [value]
    return {str(g) for g in value}


def role_for(claims: dict, cfg: Config) -> str | None:
    """'parent', 'family' or None (not allowed in)."""
    groups = _groups(claims, cfg.groups_claim)
    if cfg.parent_group and cfg.parent_group in groups:
        return "parent"
    if cfg.family_group and cfg.family_group not in groups:
        return None
    return "family"


def _safe_next(path: str) -> str:
    if path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return "/"


def signed_in(request: Request) -> bool:
    return is_authenticated(request) or is_family(request)


# ---------------------------------------------------------------------------
# Internet gate (middleware, added in main.py)
# ---------------------------------------------------------------------------


def gate_redirect(request: Request) -> RedirectResponse | HTMLResponse | None:
    """None to let the request through, else where to send it."""
    path = request.url.path
    if path.startswith(_GATE_FREE) or not is_internet_ip(client_ip(request)):
        return None
    # API keys are checked by the API routes themselves.
    if path.startswith("/api/") and (request.headers.get("x-api-key") or request.headers.get("authorization")):
        return None
    db = SessionLocal()
    try:
        cfg = config(db)
    finally:
        db.close()
    if not cfg.remote_required or signed_in(request):
        return None
    if request.method != "GET":
        return HTMLResponse("Sign in first.", status_code=403)
    target = path + (f"?{request.url.query}" if request.url.query else "")
    if cfg.ready and cfg.auto_launch:
        return RedirectResponse("/auth/oidc/login?" + urlencode({"next": target}), status_code=303)
    return RedirectResponse("/signin?" + urlencode({"next": target}), status_code=303)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/signin", response_class=HTMLResponse)
def signin_page(request: Request, next: str = "/", db: Session = Depends(get_db)) -> HTMLResponse:  # noqa: A002
    cfg = config(db)
    return render(request, "signin.html", next=_safe_next(next), oidc=cfg)


@router.get("/auth/oidc/login")
async def oidc_login(request: Request, next: str = "/", db: Session = Depends(get_db)):  # noqa: A002
    cfg = config(db)
    if not cfg.ready:
        return redirect("/login", error="Sign-in with OpenID Connect isn't set up. The admin does that on /admin.")
    request.session[_NEXT_KEY] = _safe_next(next)
    try:
        return await _client(cfg).authorize_redirect(request, str(request.url_for("oidc_callback")))
    except Exception:  # noqa: BLE001 - provider down or wrong issuer
        log.exception("OIDC: could not start sign-in")
        return redirect("/login", error="Couldn't reach the sign-in provider. Try again in a minute.")


@router.get("/auth/oidc/callback", name="oidc_callback")
async def oidc_callback(request: Request, db: Session = Depends(get_db)):
    cfg = config(db)
    if not cfg.ready:
        return redirect("/login", error="Sign-in with OpenID Connect isn't set up.")
    if request.query_params.get("error"):
        return redirect("/signin", error="Sign-in was cancelled or refused.")
    try:
        claims = await exchange(request, cfg)
    except Exception:  # noqa: BLE001 - bad state, expired code, wrong signature...
        log.exception("OIDC: sign-in failed")
        return redirect("/signin", error="Sign-in failed. Please try again.")
    role = role_for(claims, cfg)
    who = claims.get("preferred_username") or claims.get("email") or claims.get("sub", "?")
    if role is None:
        log.warning("OIDC: %s is not in the allowed group", who)
        return redirect("/signin", error="Your account isn't allowed into Choremeleon. Ask a parent to add you.")
    next_path = request.session.pop(_NEXT_KEY, "/")
    request.session[FAMILY_SESSION_KEY] = family_stamp(str(claims.get("sub", "")))
    request.session[FAMILY_SUB_KEY] = str(claims.get("sub", ""))
    request.session[OIDC_SESSION_KEY] = True
    if role == "parent":
        request.session[SESSION_KEY] = parent_stamp()
    log.info("OIDC: %s signed in as %s", who, role)
    return redirect(next_path if next_path != "/" or role != "parent" else "/parent",
                    msg=f"Welcome, {claims.get('given_name') or claims.get('name') or who}!")


async def logout_target(request: Request) -> str:
    """Where Log out goes: the provider's sign-out page when signed in through it."""
    if not request.session.get(OIDC_SESSION_KEY):
        return "/"
    db = SessionLocal()
    try:
        cfg = config(db)
    finally:
        db.close()
    if not cfg.ready:
        return "/"
    return await end_session_url(cfg, str(request.base_url)) or "/"


def clear(request: Request) -> None:
    for key in (FAMILY_SESSION_KEY, FAMILY_SUB_KEY, OIDC_SESSION_KEY, _NEXT_KEY, SESSION_KEY):
        request.session.pop(key, None)
