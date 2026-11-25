"""Signing in with Google, and who is signed in (design document 15.8).

Sign-in is the OAuth authorization code flow. The browser is sent to Google, which sends it back
with a code, and the code is exchanged, over TLS and straight with Google, for the user's identity.
That identity is a Google account id (`sub`) and a verified email. The session is a signed cookie
holding only the id of the user's row, so signing out, or deleting the account, ends it at once:
every request looks the user up again.

Google's addresses are written out here, not read from Google's discovery document, so building
the sign-in redirect needs no network.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import commute_repo
from .settings import Settings

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
CALLBACK_PATH = "/api/auth/google/callback"
SESSION_USER = "user_id"
_STATE = "oauth_state"


@dataclass(frozen=True)
class Identity:
    sub: str  # Google's id for the account, which never changes
    email: str


class SignInError(Exception):
    """Google's answer could not be turned into a signed-in user."""


def callback_url(settings: Settings) -> str:
    return settings.public_url.rstrip("/") + CALLBACK_PATH


def login_redirect(request: Request, settings: Settings) -> RedirectResponse:
    """Send the browser to Google, with a fresh `state` that the callback must hand back."""
    if not settings.google_client_id or not settings.google_client_secret:
        raise HTTPException(status_code=503, detail="Sign-in with Google is not set up")
    state = secrets.token_urlsafe(24)
    request.session[_STATE] = state
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": callback_url(settings),
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "prompt": "select_account",
        }
    )
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{query}")


def exchange_code(request: Request) -> Identity:
    """The identity of the user Google has sent back with a code. Raises SignInError."""
    settings: Settings = request.app.state.settings
    expected = request.session.pop(_STATE, None)
    given = request.query_params.get("state")
    if not expected or not given or not hmac.compare_digest(expected, given):
        raise SignInError("the sign-in was not started here")
    code = request.query_params.get("code")
    if not code:
        raise SignInError(request.query_params.get("error") or "Google sent no code")
    try:
        with httpx.Client(timeout=10.0) as http:
            token = http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": callback_url(settings),
                    "grant_type": "authorization_code",
                },
            )
            token.raise_for_status()
            info = http.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {token.json()['access_token']}"},
            )
            info.raise_for_status()
            who = info.json()
    except (httpx.HTTPError, KeyError, ValueError) as e:
        # Not the error text: it can hold the client secret or the code.
        raise SignInError(f"Google refused the sign-in ({type(e).__name__})") from None
    if not who.get("sub") or not who.get("email") or not who.get("email_verified"):
        raise SignInError("Google did not give a verified email")
    return Identity(sub=who["sub"], email=who["email"])


def current_user(request: Request) -> dict[str, Any]:
    """The signed-in user, from the session cookie, or a 401. Used as a dependency."""
    user_id = request.session.get(SESSION_USER)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Not signed in")
    with request.app.state.pool.connection() as conn:
        user = commute_repo.get_user(conn, user_id)
    if user is None:  # the account was deleted: its cookie must not work any more
        request.session.clear()
        raise HTTPException(status_code=401, detail="Not signed in")
    return user


CurrentUser = Annotated[dict[str, Any], Depends(current_user)]


def code_hash(secret: str, user_id: int, code: str) -> str:
    """What is kept of a phone code: a keyed hash, so the code is not in the database."""
    return hmac.new(secret.encode(), f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


class RequireJson:
    """Refuses a request that changes something unless it says it is JSON, with a 415.

    A page on another site cannot send JSON without the browser first asking this server for
    permission, so this, with the cookie's SameSite=Lax, keeps other sites from acting for a
    signed-in user.
    """

    _CHANGES = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in self._CHANGES:
            headers = dict(scope["headers"])
            kind = headers.get(b"content-type", b"").split(b";")[0].strip().lower()
            if kind != b"application/json":
                body = b'{"detail":"Send application/json"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 415,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
