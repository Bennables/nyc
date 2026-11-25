"""Sign-in, the signed-in user, and their phone (design document 15.8)."""

from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import auth, commute_repo
from .notify import NotifyError

log = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/api")

CODE_TTL_S = 600


class PhoneIn(BaseModel):
    phone: str = Field(pattern=r"^\+\d{8,15}$")  # E.164: a plus and 8 to 15 digits


class VerifyIn(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")
    consent: bool  # the user agrees to be messaged on this number


def _masked(phone: str) -> str:
    """The phone with all but the last two digits hidden."""
    return "+" + "*" * (len(phone) - 3) + phone[-2:]


def _me(user: dict[str, Any]) -> dict[str, Any]:
    verified = bool(user["phone_verified"] and user["phone"])
    return {
        "id": user["id"],
        "email": user["email"],
        "phone_masked": _masked(user["phone"]) if verified else None,
        "phone_verified": verified,
        "sms_opt_in": user["sms_opt_in"],
    }


@router.get("/auth/google/login")
def login(request: Request) -> RedirectResponse:
    return auth.login_redirect(request, request.app.state.settings)


@router.get("/auth/google/callback")
def callback(request: Request) -> RedirectResponse:
    try:
        identity = auth.exchange_code(request)  # looked up in the module, so tests can replace it
    except Exception as e:
        log.warning("Sign-in failed: %s", e)
        raise HTTPException(status_code=400, detail="Sign-in failed") from None
    with request.app.state.pool.connection() as conn:
        user = commute_repo.upsert_user(conn, identity.sub, identity.email)
    request.session.clear()  # nothing from before the sign-in carries over
    request.session[auth.SESSION_USER] = user["id"]
    return RedirectResponse(
        request.app.state.settings.public_url.rstrip("/") + "/", status_code=303
    )


@router.post("/auth/logout", status_code=204)
def logout(request: Request) -> Response:
    request.session.clear()
    return Response(status_code=204)


@router.get("/me")
def me(user: auth.CurrentUser) -> dict[str, Any]:
    return _me(user)


@router.delete("/me", status_code=204)
def delete_me(request: Request, user: auth.CurrentUser) -> Response:
    with request.app.state.pool.connection() as conn:
        commute_repo.delete_user(conn, user["id"])
    request.session.clear()
    return Response(status_code=204)


@router.post("/me/phone", status_code=202)
def send_phone_code(body: PhoneIn, request: Request, user: auth.CurrentUser) -> dict[str, int]:
    state = request.app.state
    code = f"{secrets.randbelow(1_000_000):06d}"
    limited = False
    try:
        # The message goes inside the transaction: if it cannot be sent, the code and the use of
        # the allowance are rolled back, as if the user had not asked.
        with state.pool.connection() as conn:
            hashed = auth.code_hash(state.secret, user["id"], code)
            if commute_repo.issue_phone_code(conn, user["id"], body.phone, hashed):
                state.notifier.send(
                    body.phone, f"Your NYC Transit code is {code}. It expires in 10 minutes."
                )
            else:
                limited = True
    except NotifyError as e:
        log.warning("Could not send a phone code: %s", e)
        raise HTTPException(status_code=502, detail="Could not send the message") from None
    if limited:
        raise HTTPException(status_code=429, detail="Too many codes asked for. Try again later")
    return {"expires_in_s": CODE_TTL_S}


@router.post("/me/phone/verify")
def verify_phone(body: VerifyIn, request: Request, user: auth.CurrentUser) -> dict[str, Any]:
    if not body.consent:
        raise HTTPException(status_code=422, detail="Agree to receive messages to continue")
    state = request.app.state
    with state.pool.connection() as conn:
        phone = commute_repo.verify_phone_code(
            conn, user["id"], auth.code_hash(state.secret, user["id"], body.code)
        )
    # Out here, so that a wrong guess is committed (and counted) before the refusal.
    if phone is None:
        raise HTTPException(status_code=400, detail="That code is wrong or has run out")
    with state.pool.connection() as conn:
        return _me(commute_repo.get_user(conn, user["id"]))


@router.delete("/me/phone", status_code=204)
def remove_phone(request: Request, user: auth.CurrentUser) -> Response:
    with request.app.state.pool.connection() as conn:
        commute_repo.clear_phone(conn, user["id"])
    return Response(status_code=204)
