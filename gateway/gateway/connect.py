from __future__ import annotations
import base64
import hashlib
import secrets
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import session
from .auth import TokenValidator
from .config import Settings
from .db import Store

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def wire(cfg: Settings, store: Store, validator: TokenValidator):
    router.cfg = cfg
    router.store = store
    router.validator = validator

    base = cfg.issuer.rstrip("/")
    router.authorize_url = f"{base}/authorize/"
    router.token_url = f"{base}/token/"
    router.client_id = cfg.oidc_client_id
    router.client_secret = cfg.oidc_client_secret
    router.redirect_uri = f"{cfg.public_url}/connect/callback"


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


@router.get("/connect", response_class=HTMLResponse)
async def connect_page(request: Request, ok: str = "", removed: str = ""):
    sess = session.read(router.cfg, request)
    if not sess:
        return RedirectResponse("/connect/login", status_code=303)
    cred = await router.store.get_credential(sess["sub"], "github")
    hint = ""
    if cred and len(cred) > 12:
        hint = cred[:4] + "…" + cred[-4:]
    return templates.TemplateResponse(
        request,
        "connect.html",
        {
            "user": sess["name"],
            "github_connected": cred is not None,
            "github_hint": hint,
            "ok": bool(ok),
            "removed": bool(removed),
        },
    )


@router.get("/connect/login")
async def login(request: Request):
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    q = urlencode(
        {
            "response_type": "code",
            "client_id": router.client_id,
            "redirect_uri": router.redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    resp = RedirectResponse(f"{router.authorize_url}?{q}", status_code=303)
    resp.set_cookie("gw_pkce", verifier, httponly=True, secure=True, samesite="lax", max_age=600)
    resp.set_cookie("gw_state", state, httponly=True, secure=True, samesite="lax", max_age=600)
    return resp


@router.get("/connect/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    if state != request.cookies.get("gw_state"):
        raise HTTPException(400, "state mismatch")
    verifier = request.cookies.get("gw_pkce")
    if not verifier:
        raise HTTPException(400, "missing pkce verifier")

    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            router.token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": router.redirect_uri,
                "client_id": router.client_id,
                "client_secret": router.client_secret,
                "code_verifier": verifier,
            },
        )
    if r.status_code != 200:
        raise HTTPException(400, f"token exchange failed: {r.text}")
    id_token = r.json().get("id_token")
    if not id_token:
        raise HTTPException(400, "no id_token")

    try:
        claims = router.validator.validate_for_audience(id_token, router.client_id)
    except Exception as exc:
        raise HTTPException(401, f"id_token invalid: {exc}") from exc

    resp = RedirectResponse("/connect", status_code=303)
    resp.set_cookie(
        session.COOKIE,
        session.issue(router.cfg, claims),
        httponly=True, secure=True, samesite="lax", max_age=session.TTL,
    )
    resp.delete_cookie("gw_pkce", path="/")
    resp.delete_cookie("gw_state", path="/")
    return resp


@router.post("/connect/github", response_class=HTMLResponse)
async def save_github(request: Request, token: str = Form(...)):
    sess = session.read(router.cfg, request)
    if not sess:
        return RedirectResponse("/connect/login", status_code=303)

    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )
    if r.status_code != 200:
        return templates.TemplateResponse(
            request,
            "connect.html",
            {
                "user": sess["name"],
                "github_connected": False,
                "github_hint": "",
                "ok": False,
                "removed": False,
                "error": "GitHub rejected that token.",
            },
            status_code=400,
        )

    await router.store.put_credential(sess["sub"], "github", token)
    return RedirectResponse("/connect?ok=1", status_code=303)


@router.post("/connect/github/remove")
async def remove_github(request: Request):
    sess = session.read(router.cfg, request)
    if not sess:
        return RedirectResponse("/connect/login", status_code=303)
    await router.store.delete_credential(sess["sub"], "github")
    return RedirectResponse("/connect?removed=1", status_code=303)


@router.post("/connect/logout")
async def logout(request: Request):
    resp = RedirectResponse("/connect", status_code=303)
    session.clear(resp)
    return resp
