"""The commutes of the signed-in user (design document 15.8)."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator

from . import auth, commute_repo, commutes
from .commute_rides import CommuteError, build_legs
from .watch import NEW_YORK, commute_spec

router = APIRouter(prefix="/api/commutes")

_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class RideIn(BaseModel):
    route_id: str
    from_station_id: str
    to_station_id: str
    transfer_walk_s: int | None = Field(default=None, ge=0, le=7200)  # the walk before this ride


class CommuteIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    days: list[int] = Field(min_length=1, max_length=7)
    leave_time: str = Field(pattern=_HHMM)
    arrive_by: str = Field(pattern=_HHMM)
    start_walk_s: int = Field(default=0, ge=0, le=7200)
    end_walk_s: int = Field(default=0, ge=0, le=7200)
    margin_s: int = Field(default=600, ge=0, le=7200)
    gap_s: int = Field(default=600, ge=0, le=7200)
    active: bool = True
    rides: list[RideIn] = Field(min_length=1, max_length=10)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        if any(d < 1 or d > 7 for d in v):
            raise ValueError("days are 1 (Monday) to 7 (Sunday)")
        return sorted(set(v))

    @model_validator(mode="after")
    def _order(self) -> CommuteIn:
        if self.arrive_by <= self.leave_time:
            raise ValueError("arrive_by must be later than leave_time")
        return self


def _stored(conn, body: CommuteIn) -> dict[str, Any]:
    try:
        legs = build_legs(conn, [r.model_dump() for r in body.rides])
    except CommuteError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return {**body.model_dump(exclude={"rides"}), "legs": legs}


def _find(conn, user: dict[str, Any], commute_id: int) -> dict[str, Any]:
    found = commute_repo.get_commute(conn, user["id"], commute_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such commute")
    return found


@router.get("")
def list_all(request: Request, user: auth.CurrentUser):
    with request.app.state.pool.connection() as conn:
        return commute_repo.list_commutes(conn, user["id"])


@router.post("", status_code=201)
def create(body: CommuteIn, request: Request, user: auth.CurrentUser) -> dict[str, Any]:
    with request.app.state.pool.connection() as conn:
        commute_id = commute_repo.create_commute(conn, user["id"], _stored(conn, body))
        return _find(conn, user, commute_id)


@router.get("/{commute_id}")
def read(commute_id: int, request: Request, user: auth.CurrentUser) -> dict[str, Any]:
    with request.app.state.pool.connection() as conn:
        return _find(conn, user, commute_id)


@router.put("/{commute_id}")
def replace(
    commute_id: int,
    body: CommuteIn,
    request: Request,
    user: auth.CurrentUser,
) -> dict[str, Any]:
    with request.app.state.pool.connection() as conn:
        _find(conn, user, commute_id)  # 404 before anything is checked about the body
        commute_repo.update_commute(conn, user["id"], commute_id, _stored(conn, body))
        return _find(conn, user, commute_id)


@router.delete("/{commute_id}", status_code=204)
def remove(commute_id: int, request: Request, user: auth.CurrentUser) -> Response:
    with request.app.state.pool.connection() as conn:
        if not commute_repo.delete_commute(conn, user["id"], commute_id):
            raise HTTPException(status_code=404, detail="No such commute")
    return Response(status_code=204)


def _next_leave(commute: dict[str, Any], now: float) -> tuple[date, int]:
    """The local date and the time of the next usual leave that is not yet past."""
    today = datetime.fromtimestamp(now, NEW_YORK).date()
    for ahead in range(8):
        day = today + timedelta(days=ahead)
        if day.isoweekday() in commute["days"]:
            leave_at = commutes.local_epoch(day, commute["leave_time"], NEW_YORK)
            if leave_at >= now:
                return day, leave_at
    raise AssertionError("a commute with at least one day always has a next leave")


@router.get("/{commute_id}/status")
def status(commute_id: int, request: Request, user: auth.CurrentUser) -> dict[str, Any]:
    """How the commute would go if the user left at the next usual time, on the trains as
    predicted now. Predictions reach only so far, so a leave time far off is `unknown`."""
    with request.app.state.pool.connection() as conn:
        commute = _find(conn, user, commute_id)
    day, leave_at = _next_leave(commute, time.time())
    spec = commute_spec(commute, leave_at, day, NEW_YORK)
    store = request.app.state.predictions
    trips = store.read_all() if store is not None else []
    verdict = commutes.evaluate(spec, trips)
    leave_by = commutes.suggest_leave_by(spec, trips) if verdict.status == "late" else None
    return {
        "status": verdict.status,
        "arrival": verdict.arrival,
        "slack_s": verdict.slack_s,
        "leave_at": leave_at,
        "arrive_by": spec.arrive_by,
        "leave_by": leave_by,
        "gap_leg": verdict.gap_leg,
        "unknown_leg": verdict.unknown_leg,
        "legs": [
            {
                "kind": r.leg.kind,
                "route_id": r.leg.route_id,
                "from_station_id": r.leg.from_station,
                "to_station_id": r.leg.to_station,
                "direction": r.leg.direction,
                "walk_s": r.leg.walk_s,
                "start": r.start,
                "board": r.board,
                "end": r.end,
                "wait_s": r.wait_s,
                "trip_id": r.trip_id,
            }
            for r in verdict.legs
        ],
    }
