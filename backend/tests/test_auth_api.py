"""Sign-in, account and phone verification (docs/DESIGN.md sections 15.7 and 15.8).

Run against the real app on a throwaway schema. Google and the SMS provider are replaced (see
auth_helpers.py); no test makes a network call, and a guard fails any that tries.
"""

from __future__ import annotations

import json
import socket
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from .auth_helpers import (
    PHONE,
    PHONE_B,
    Env,
    cookie_header,
    digits_of,
    install_failing_exchange,
    other_code,
)

REDIRECTS = (302, 303, 307)
ME_KEYS = {"id", "email", "phone_masked", "phone_verified", "sms_opt_in"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch, base_settings):
    """Fail any test that resolves a host name other than the local Postgres and Redis.

    Google's metadata or token endpoints must never be reached from these tests.
    """
    allowed = {"localhost", "127.0.0.1", "::1", "testserver", None, ""}
    for url in (base_settings.database_url, base_settings.redis_url):
        if url:
            allowed.add(urlparse(url).hostname)
    attempts: list[str] = []
    real = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in allowed:
            return real(host, *args, **kwargs)
        attempts.append(str(name))
        raise OSError(f"network access is not allowed in tests: {name}")

    monkeypatch.setattr(socket, "getaddrinfo", guarded)
    yield
    assert not attempts, f"the code tried to reach the network: {attempts}"


@pytest.fixture
def env(loaded_settings, monkeypatch):
    e = Env(loaded_settings, monkeypatch)
    yield e
    e.close()


# --- login ------------------------------------------------------------------------------------


def test_login_is_503_when_the_client_id_is_not_configured(env):
    client = env.new_client(google_client_id=None)
    response = client.get("/api/auth/google/login", follow_redirects=False)
    assert response.status_code == 503


def test_login_redirects_to_google(env):
    client = env.new_client()
    response = client.get("/api/auth/google/login", follow_redirects=False)
    assert response.status_code in (302, 307)
    url = urlparse(response.headers["location"])
    assert (url.scheme, url.netloc) == ("https", "accounts.google.com")
    query = parse_qs(url.query)
    assert query["client_id"] == ["id"]
    assert query["response_type"] == ["code"]
    assert query["state"][0]
    redirect_uri = urlparse(query["redirect_uri"][0])
    assert redirect_uri.path == "/api/auth/google/callback"
    scopes = query["scope"][0].split()
    assert "openid" in scopes and "email" in scopes


def test_login_state_is_different_every_time(env):
    states = set()
    for _ in range(2):
        response = env.new_client().get("/api/auth/google/login", follow_redirects=False)
        states.add(parse_qs(urlparse(response.headers["location"]).query)["state"][0])
    assert len(states) == 2


# --- callback ---------------------------------------------------------------------------------


def test_first_callback_creates_the_user_and_signs_in(env):
    client = env.new_client()
    sub, email = env.fresh_identity()
    assert env.db.user_by_sub(sub) is None
    assert client.get("/api/me").status_code == 401

    response = env.sign_in(client, sub, email)

    assert response.status_code in REDIRECTS
    location = urlparse(response.headers["location"])
    assert location.path == "/" and not location.query
    row = env.db.user_by_sub(sub)
    assert row is not None and row["email"] == email
    assert env.db.count("app_user", "google_sub = %s", (sub,)) == 1
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["id"] == row["id"] and me.json()["email"] == email


def test_the_second_callback_reuses_the_user_and_updates_the_email(env):
    user = env.new_user()
    user.verified()
    user.client.post("/api/auth/logout", json={})

    other_browser = env.new_client()
    response = env.sign_in(other_browser, user.sub, "renamed@example.test")

    assert response.status_code in REDIRECTS
    assert env.db.count("app_user", "google_sub = %s", (user.sub,)) == 1
    me = other_browser.get("/api/me").json()
    assert me["id"] == user.id
    assert me["email"] == "renamed@example.test"
    assert env.db.user_by_sub(user.sub)["email"] == "renamed@example.test"
    assert me["phone_verified"] is True and me["sms_opt_in"] is True  # the account is the same


def test_signing_in_twice_in_one_browser_keeps_one_user(env):
    user = env.new_user()
    env.sign_in(user.client, user.sub, user.email)
    assert env.db.count("app_user", "google_sub = %s", (user.sub,)) == 1
    assert user.client.get("/api/me").json()["id"] == user.id


def test_different_google_accounts_are_different_users(env):
    a, b = env.new_user(), env.new_user()
    assert a.id != b.id
    assert a.me().json()["email"] == a.email
    assert b.me().json()["email"] == b.email


def test_a_callback_for_another_account_replaces_the_session(env):
    a = env.new_user()
    sub, email = env.fresh_identity()
    env.sign_in(a.client, sub, email)
    me = a.client.get("/api/me").json()
    assert me["email"] == email and me["id"] != a.id


@pytest.mark.parametrize("kind", ["runtime", "oauth", "network"])
def test_a_failed_exchange_is_a_400_and_signs_nobody_in(env, monkeypatch, kind):
    if kind == "oauth":
        authlib = pytest.importorskip("authlib.integrations.base_client")
        exc: BaseException = authlib.OAuthError(error="invalid_grant")
    elif kind == "network":
        exc = httpx.ConnectError("google is unreachable")
    else:
        exc = RuntimeError("bad state")
    client = env.new_client()
    sub, _ = env.fresh_identity()
    install_failing_exchange(monkeypatch, exc)

    response = client.get(
        "/api/auth/google/callback", params={"code": "c", "state": "s"}, follow_redirects=False
    )

    assert response.status_code == 400
    assert client.get("/api/me").status_code == 401
    assert env.db.user_by_sub(sub) is None


def test_the_session_cookie_is_http_only_and_same_site_lax(env):
    client = env.new_client()
    sub, email = env.fresh_identity()
    response = env.sign_in(client, sub, email)
    cookies = response.headers.get_list("set-cookie")
    assert cookies, "the callback must set the session cookie"
    for cookie in cookies:
        flags = [part.strip().lower() for part in cookie.split(";")]
        assert "httponly" in flags, cookie
        assert "samesite=lax" in flags, cookie


def test_a_tampered_cookie_is_not_a_session(env):
    user = env.new_user()
    tampered = []
    for c in user.client.cookies.jar:
        first = "A" if c.value[0] != "A" else "B"
        tampered.append(f"{c.name}={first}{c.value[1:]}")
    stranger = env.new_client()
    response = stranger.get("/api/me", headers={"Cookie": "; ".join(tampered)})
    assert response.status_code == 401
    good = stranger.get("/api/me", headers={"Cookie": cookie_header(user.client)})
    assert good.status_code == 200  # the untouched cookie does work


def test_a_cookie_signed_with_another_secret_is_not_a_session(env):
    forger = env.new_user(session_secret="another-secret")
    victim_app = env.new_client()
    response = victim_app.get("/api/me", headers={"Cookie": cookie_header(forger.client)})
    assert response.status_code == 401


def test_a_garbage_cookie_is_not_a_session(env):
    client = env.new_client()
    for value in ("session=garbage", "session=a.b.c", "session="):
        assert client.get("/api/me", headers={"Cookie": value}).status_code == 401


# --- logout -----------------------------------------------------------------------------------


def test_logout_ends_the_session(env):
    user = env.new_user()
    assert user.me().status_code == 200
    response = user.client.post("/api/auth/logout", json={})
    assert response.status_code == 204 and response.content == b""
    assert user.me().status_code == 401


def test_logout_keeps_the_account(env):
    user = env.new_user()
    user.client.post("/api/auth/logout", json={})
    assert env.db.count("app_user", "id = %s", (user.id,)) == 1


# --- no session -------------------------------------------------------------------------------

NEEDS_A_USER = [
    ("GET", "/api/me", None),
    ("DELETE", "/api/me", None),
    ("POST", "/api/me/phone", {"phone": PHONE}),
    ("POST", "/api/me/phone/verify", {"code": "123456", "consent": True}),
    ("DELETE", "/api/me/phone", None),
    ("GET", "/api/commutes", None),
    ("POST", "/api/commutes", {}),
    ("GET", "/api/commutes/1", None),
    ("PUT", "/api/commutes/1", {}),
    ("DELETE", "/api/commutes/1", None),
    ("GET", "/api/commutes/1/status", None),
]


@pytest.mark.parametrize(("method", "url", "body"), NEEDS_A_USER)
def test_without_a_session_the_endpoint_is_401(env, method, url, body):
    client = env.new_client()
    headers = {"content-type": "application/json"}
    response = client.request(method, url, json=body, headers=headers if body is None else None)
    assert response.status_code == 401
    assert env.notifier.sent == []


@pytest.mark.parametrize(("method", "url", "body"), NEEDS_A_USER)
def test_after_logout_the_endpoint_is_401(env, method, url, body):
    user = env.new_user()
    user.client.post("/api/auth/logout", json={})
    headers = {"content-type": "application/json"}
    response = user.client.request(
        method, url, json=body, headers=headers if body is None else None
    )
    assert response.status_code == 401


def test_endpoints_that_need_no_user_still_work_without_a_session(env):
    assert env.new_client().get("/api/health").json() == {"status": "ok"}


# --- GET /api/me ------------------------------------------------------------------------------


def test_me_of_a_new_user(env):
    user = env.new_user()
    body = user.me().json()
    assert set(body) == ME_KEYS
    assert isinstance(body["id"], int) and body["id"] == user.id
    assert body["email"] == user.email
    assert body["phone_masked"] is None
    assert body["phone_verified"] is False
    assert body["sms_opt_in"] is False


@pytest.mark.parametrize(
    ("phone", "last_two"),
    [
        (PHONE, "23"),
        ("+12345678", "78"),  # the shortest valid number
        ("+442071838750", "50"),
        ("+123456789012345", "45"),  # the longest valid number
    ],
)
def test_me_masks_a_verified_phone_to_its_last_two_digits(env, phone, last_two):
    user = env.verified_user(phone)
    body = user.me().json()
    assert set(body) == ME_KEYS
    assert body["phone_verified"] is True and body["sms_opt_in"] is True
    masked = body["phone_masked"]
    assert isinstance(masked, str) and masked.endswith(last_two)
    assert digits_of(masked) == last_two  # no other digit shows
    assert phone not in masked


def test_an_unverified_phone_does_not_show(env):
    user = env.new_user()
    user.ask_for_code()
    body = user.me().json()
    assert body["phone_masked"] is None
    assert body["phone_verified"] is False
    assert body["sms_opt_in"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None


# --- DELETE /api/me ---------------------------------------------------------------------------


def test_deleting_the_account_deletes_everything_of_the_user_and_only_theirs(env):
    doomed, bystander = env.new_user(), env.new_user()
    for user, phone in ((doomed, PHONE), (bystander, PHONE_B)):
        user.verified(phone)
        user.ask_for_code(phone)  # leaves a pending phone_verification row
        env.db.seed_commute_data(user.id)
    before = env.db.footprint(bystander.id)
    assert all(n >= 1 for n in env.db.footprint(doomed.id).values()), "seeding failed"

    response = doomed.client.delete("/api/me", headers={"content-type": "application/json"})

    assert response.status_code == 204 and response.content == b""
    assert env.db.footprint(doomed.id) == dict.fromkeys(before, 0)
    assert env.db.user_by_sub(doomed.sub) is None
    assert env.db.footprint(bystander.id) == before
    assert bystander.me().status_code == 200


def test_deleting_the_account_ends_the_session(env):
    user = env.new_user()
    user.client.delete("/api/me", headers={"content-type": "application/json"})
    assert user.me().status_code == 401


def test_the_old_cookie_of_a_deleted_user_is_not_a_session(env):
    user = env.new_user()
    old_cookie = cookie_header(user.client)
    user.client.delete("/api/me", headers={"content-type": "application/json"})
    replay = env.new_client().get("/api/me", headers={"Cookie": old_cookie})
    assert replay.status_code == 401


def test_signing_in_again_after_deletion_gives_a_fresh_user(env):
    user = env.new_user()
    user.verified()
    env.db.seed_commute_data(user.id)
    user.client.delete("/api/me", headers={"content-type": "application/json"})

    again = env.new_client()
    response = env.sign_in(again, user.sub, user.email)

    assert response.status_code in REDIRECTS
    me = again.get("/api/me").json()
    assert me["id"] != user.id
    assert me["email"] == user.email
    assert me["phone_masked"] is None
    assert me["phone_verified"] is False and me["sms_opt_in"] is False
    assert env.db.count("app_user", "google_sub = %s", (user.sub,)) == 1
    assert env.db.footprint(me["id"]) == {
        "app_user": 1,
        "phone_verification": 0,
        "commute": 0,
        "commute_leg": 0,
        "notify_state": 0,
        "notification_log": 0,
    }
    assert again.get("/api/commutes").json() == []


# --- POST /api/me/phone -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "phone",
    [
        "12125550123",  # no plus
        "+1234567",  # 7 digits, one too few
        "+1234567890123456",  # 16 digits, one too many
        "+1212555abc4",  # letters
        "+1 212 555 0123",  # spaces
        "+1-212-555-0123",  # dashes
        "(212) 555-0123",
        "+",
        "",
        "++12125550123",
        "+12125550123+",
        "abc",
    ],
)
def test_an_invalid_phone_is_422_and_sends_nothing(env, phone):
    user = env.new_user()
    assert user.request_code(phone).status_code == 422
    assert env.notifier.sent == []
    assert env.db.verification(user.id) is None


@pytest.mark.parametrize(
    "body",
    [{}, {"phone": None}, {"phone": 12125550123}, {"phone": ["+12125550123"]}, {"number": PHONE}],
)
def test_a_bad_phone_body_is_422_and_sends_nothing(env, body):
    user = env.new_user()
    assert user.client.post("/api/me/phone", json=body).status_code == 422
    assert env.notifier.sent == []


@pytest.mark.parametrize("phone", ["+12345678", "+123456789012345", "+442071838750"])
def test_the_shortest_and_longest_valid_numbers_are_accepted(env, phone):
    user = env.new_user()
    assert user.request_code(phone).status_code == 202
    assert [to for to, _ in env.notifier.sent] == [phone]


def test_a_valid_phone_sends_one_sms_with_a_six_digit_code(env):
    user = env.new_user()
    response = user.request_code(PHONE)
    assert response.status_code == 202
    assert len(env.notifier.sent) == 1
    to, body = env.notifier.sent[0]
    assert to == PHONE
    code = user.latest_code()
    assert len(code) == 6 and code.isdigit()
    assert len(body) <= 160  # one SMS


def test_a_requested_code_is_stored_for_ten_minutes_with_no_attempts(env):
    user = env.new_user()
    user.ask_for_code()
    row = env.db.verification(user.id)
    assert row["phone"] == PHONE
    assert row["attempts"] == 0 and row["sends"] == 1
    assert 9 * 60 <= env.db.seconds_from_now(user.id, "expires_at") <= 10 * 60 + 5
    assert abs(env.db.seconds_from_now(user.id, "window_started_at")) < 60


def test_the_code_is_stored_only_hashed(env):
    user = env.new_user()
    code = user.ask_for_code()
    stored = env.db.verification(user.id)["code_hash"]
    assert stored is not None
    if isinstance(stored, str):
        assert stored != code and len(stored) >= 32
    else:
        assert bytes(stored) != code.encode() and len(bytes(stored)) >= 16


def test_invalid_requests_do_not_use_up_the_hourly_allowance(env):
    user = env.new_user()
    for _ in range(4):
        assert user.request_code("12345").status_code == 422
    for _ in range(3):
        assert user.request_code().status_code == 202
    assert len(env.notifier.sent) == 3


def test_the_fourth_request_in_an_hour_is_429_and_sends_nothing(env):
    user = env.new_user()
    for _ in range(3):
        assert user.request_code().status_code == 202
    assert len(env.notifier.sent) == 3
    assert user.request_code().status_code == 429
    assert len(env.notifier.sent) == 3
    assert user.request_code(PHONE_B).status_code == 429  # it is per user, not per number
    assert len(env.notifier.sent) == 3
    assert env.db.verification(user.id)["sends"] == 3


def test_a_refused_request_leaves_the_last_code_working(env):
    user = env.new_user()
    for _ in range(3):
        user.ask_for_code()
    code = user.latest_code()
    assert user.request_code().status_code == 429
    assert user.verify(code).status_code in (200, 204)


def test_the_allowance_is_per_user(env):
    a, b = env.new_user(), env.new_user()
    for _ in range(3):
        assert a.request_code(PHONE).status_code == 202
    assert a.request_code(PHONE).status_code == 429
    assert b.request_code(PHONE_B).status_code == 202


def test_after_an_hour_the_user_can_ask_again(env):
    user = env.new_user()
    for _ in range(3):
        assert user.request_code().status_code == 202
    assert user.request_code().status_code == 429

    env.db.set_in_seconds(user.id, "window_started_at", -61 * 60)

    assert user.request_code().status_code == 202
    assert len(env.notifier.sent) == 4
    # a new hour has a new allowance of three
    assert user.request_code().status_code == 202
    assert user.request_code().status_code == 202
    assert user.request_code().status_code == 429
    assert len(env.notifier.sent) == 6


def test_within_the_hour_the_user_cannot_ask_again(env):
    user = env.new_user()
    for _ in range(3):
        assert user.request_code().status_code == 202
    env.db.set_in_seconds(user.id, "window_started_at", -59 * 60)
    assert user.request_code().status_code == 429
    assert len(env.notifier.sent) == 3


def test_when_the_sms_cannot_be_sent_the_answer_is_502(env):
    user = env.new_user()
    env.notifier.fail()
    response = user.request_code()
    assert response.status_code == 502
    assert env.notifier.sent == []
    body = user.me().json()
    assert body["phone_verified"] is False and body["phone_masked"] is None
    assert body["sms_opt_in"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None


def test_the_user_can_try_again_once_the_sms_provider_is_back(env):
    user = env.new_user()
    env.notifier.fail()
    assert user.request_code().status_code == 502
    env.notifier.recover()
    code = user.ask_for_code()
    assert user.verify(code).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


# --- POST /api/me/phone/verify ----------------------------------------------------------------


def test_the_right_code_with_consent_verifies_and_opts_in(env):
    user = env.new_user()
    code = user.ask_for_code()
    response = user.verify(code, consent=True)
    assert response.status_code in (200, 204)
    body = user.me().json()
    assert body["phone_verified"] is True and body["sms_opt_in"] is True
    assert digits_of(body["phone_masked"]) == "23"
    row = env.db.user_by_sub(user.sub)
    assert row["phone"] == PHONE
    assert row["phone_verified_at"] is not None
    assert row["sms_opt_in"] is True


@pytest.mark.parametrize("consent", [False, None])
def test_without_consent_the_verification_is_422_and_does_nothing(env, consent):
    user = env.new_user()
    code = user.ask_for_code()
    assert user.verify(code, consent=consent).status_code == 422
    body = user.me().json()
    assert body["phone_verified"] is False and body["sms_opt_in"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None
    # the code was not used up: it still works with consent
    assert user.verify(code, consent=True).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


def test_a_missing_consent_is_422_and_does_nothing(env):
    user = env.new_user()
    code = user.ask_for_code()
    response = user.client.post("/api/me/phone/verify", json={"code": code})
    assert response.status_code == 422
    assert user.me().json()["phone_verified"] is False
    assert user.verify(code).status_code in (200, 204)


def test_a_missing_code_is_422(env):
    user = env.new_user()
    user.ask_for_code()
    response = user.client.post("/api/me/phone/verify", json={"consent": True})
    assert response.status_code == 422
    assert user.me().json()["phone_verified"] is False


def test_a_wrong_code_is_400_and_counts_as_an_attempt(env):
    user = env.new_user()
    code = user.ask_for_code()
    for n in (1, 2):
        assert user.verify(other_code(code)).status_code == 400
        assert env.db.verification(user.id)["attempts"] == n
    body = user.me().json()
    assert body["phone_verified"] is False and body["sms_opt_in"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None


@pytest.mark.parametrize("bad", ["12345", "1234567", "abcdef", "12 456", ""])
def test_a_code_that_is_not_six_digits_never_verifies(env, bad):
    user = env.new_user()
    user.ask_for_code()
    assert user.verify(bad).status_code in (400, 422)
    assert user.me().json()["phone_verified"] is False


def test_the_fifth_try_can_still_be_right(env):
    user = env.new_user()
    code = user.ask_for_code()
    user.wrong_tries(code, 4)
    assert user.verify(code).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


def test_after_five_wrong_tries_even_the_right_code_fails(env):
    user = env.new_user()
    code = user.ask_for_code()
    user.wrong_tries(code, 5)
    assert user.verify(code).status_code == 400
    assert user.verify(code).status_code == 400
    body = user.me().json()
    assert body["phone_verified"] is False and body["sms_opt_in"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None


def test_an_expired_code_fails(env):
    user = env.new_user()
    code = user.ask_for_code()
    env.db.set_in_seconds(user.id, "expires_at", -1)
    assert user.verify(code).status_code == 400
    assert user.me().json()["phone_verified"] is False
    assert env.db.user_by_sub(user.sub)["phone_verified_at"] is None


def test_a_code_that_has_not_yet_expired_works(env):
    user = env.new_user()
    code = user.ask_for_code()
    env.db.set_in_seconds(user.id, "expires_at", 60)
    assert user.verify(code).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


def test_an_expired_code_is_replaced_by_asking_again(env):
    user = env.new_user()
    old = user.ask_for_code()
    env.db.set_in_seconds(user.id, "expires_at", -1)
    new = user.ask_for_code()
    if new == old:
        pytest.skip("the same code was drawn twice")
    assert 9 * 60 <= env.db.seconds_from_now(user.id, "expires_at") <= 10 * 60 + 5
    assert user.verify(new).status_code in (200, 204)


def test_a_code_is_single_use(env):
    user = env.new_user()
    code = user.ask_for_code()
    assert user.verify(code).status_code in (200, 204)
    assert user.verify(code).status_code == 400
    assert user.me().json()["phone_verified"] is True  # and the first use still stands


def test_a_code_cannot_be_reused_after_the_phone_was_removed(env):
    user = env.new_user()
    code = user.ask_for_code()
    assert user.verify(code).status_code in (200, 204)
    user.client.delete("/api/me/phone", headers={"content-type": "application/json"})
    assert user.verify(code).status_code == 400
    assert user.me().json()["phone_verified"] is False


def test_verifying_without_asking_for_a_code_is_400(env):
    user = env.new_user()
    assert user.verify("123456").status_code == 400
    assert user.me().json()["phone_verified"] is False


def test_a_new_code_replaces_the_old_one(env):
    user = env.new_user()
    old = user.ask_for_code()
    new = user.ask_for_code()
    if new == old:
        pytest.skip("the same code was drawn twice")
    assert len(env.notifier.sent) == 2
    assert user.verify(old).status_code == 400
    assert user.me().json()["phone_verified"] is False
    assert user.verify(new).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


def test_a_new_code_for_another_number_replaces_the_number_too(env):
    user = env.new_user()
    first = user.ask_for_code(PHONE)
    second = user.ask_for_code(PHONE_B)
    if first == second:
        pytest.skip("the same code was drawn twice")
    assert user.verify(first).status_code == 400
    assert user.verify(second).status_code in (200, 204)
    body = user.me().json()
    assert digits_of(body["phone_masked"]) == "87"  # PHONE_B, not PHONE
    assert env.db.user_by_sub(user.sub)["phone"] == PHONE_B


def test_a_new_code_replaces_a_code_voided_by_wrong_tries(env):
    user = env.new_user()
    old = user.ask_for_code()
    user.wrong_tries(old, 5)
    new = user.ask_for_code()
    assert user.verify(new).status_code in (200, 204)
    assert user.me().json()["phone_verified"] is True


def test_a_new_code_starts_with_a_fresh_count_of_tries(env):
    user = env.new_user()
    user.ask_for_code()
    user.wrong_tries(user.latest_code(), 4)
    new = user.ask_for_code()
    assert env.db.verification(user.id)["attempts"] == 0
    user.wrong_tries(new, 4)
    assert user.verify(new).status_code in (200, 204)


def test_a_pending_number_does_not_replace_the_verified_one(env):
    user = env.verified_user(PHONE)
    code = user.ask_for_code(PHONE_B)
    body = user.me().json()
    assert digits_of(body["phone_masked"]) == "23"
    assert body["phone_verified"] is True
    assert user.verify(code).status_code in (200, 204)
    body = user.me().json()
    assert digits_of(body["phone_masked"]) == "87"
    assert body["phone_verified"] is True and body["sms_opt_in"] is True


def test_one_user_cannot_verify_with_another_users_code(env):
    a, b = env.new_user(), env.new_user()
    code_a = a.ask_for_code(PHONE)
    code_b = b.ask_for_code(PHONE_B)
    if code_a == code_b:
        pytest.skip("the same code was drawn for both users")
    assert b.verify(code_a).status_code == 400
    assert b.me().json()["phone_verified"] is False
    assert a.me().json()["phone_verified"] is False
    assert a.verify(code_a).status_code in (200, 204)
    assert b.verify(code_b).status_code in (200, 204)
    assert digits_of(a.me().json()["phone_masked"]) == "23"
    assert digits_of(b.me().json()["phone_masked"]) == "87"


def test_a_user_with_no_pending_code_cannot_use_anothers(env):
    a, b = env.new_user(), env.new_user()
    code = a.ask_for_code()
    assert b.verify(code).status_code == 400
    assert b.me().json()["phone_verified"] is False
    assert a.verify(code).status_code in (200, 204)


def test_wrong_tries_of_one_user_do_not_void_another_users_code(env):
    a, b = env.new_user(), env.new_user()
    code = a.ask_for_code(PHONE)
    b.ask_for_code(PHONE_B)
    for _ in range(6):
        assert b.verify(code).status_code == 400
    assert env.db.verification(a.id)["attempts"] == 0
    assert a.verify(code).status_code in (200, 204)


# --- DELETE /api/me/phone ---------------------------------------------------------------------


def test_removing_the_phone_removes_the_opt_in_too(env):
    user = env.verified_user()
    response = user.client.delete("/api/me/phone", headers={"content-type": "application/json"})
    assert response.status_code == 204 and response.content == b""
    body = user.me().json()
    assert body["phone_masked"] is None
    assert body["phone_verified"] is False
    assert body["sms_opt_in"] is False
    row = env.db.user_by_sub(user.sub)
    assert row["phone"] is None and row["phone_verified_at"] is None
    assert row["sms_opt_in"] is False


def test_removing_a_phone_that_is_not_there_is_204(env):
    user = env.new_user()
    response = user.client.delete("/api/me/phone", headers={"content-type": "application/json"})
    assert response.status_code == 204
    assert user.me().json()["phone_verified"] is False


def test_removing_the_phone_keeps_the_account_and_other_users(env):
    a, b = env.verified_user(PHONE), env.verified_user(PHONE_B)
    a.client.delete("/api/me/phone", headers={"content-type": "application/json"})
    assert a.me().status_code == 200
    assert b.me().json()["phone_verified"] is True
    assert digits_of(b.me().json()["phone_masked"]) == "87"


def test_a_removed_phone_can_be_verified_again(env):
    user = env.verified_user()
    user.client.delete("/api/me/phone", headers={"content-type": "application/json"})
    user.verified(PHONE)
    body = user.me().json()
    assert body["phone_verified"] is True and body["sms_opt_in"] is True


# --- content type -----------------------------------------------------------------------------

MUTATING = [
    ("POST", "/api/auth/logout", None, {204}),
    ("DELETE", "/api/me", None, {204}),
    ("POST", "/api/me/phone", {"phone": PHONE}, {202}),
    ("POST", "/api/me/phone/verify", {"code": "123456", "consent": True}, {400}),
    ("DELETE", "/api/me/phone", None, {204}),
    ("POST", "/api/commutes", {}, {400, 422}),
    ("PUT", "/api/commutes/999999", {}, {404, 422}),
    ("DELETE", "/api/commutes/999999", None, {404}),
]
NOT_JSON = ["text/plain", "application/x-www-form-urlencoded", "text/html", "application/xml"]


@pytest.mark.parametrize("content_type", NOT_JSON)
def test_every_mutating_endpoint_rejects_a_body_that_is_not_json_with_415(env, content_type):
    user = env.new_user()
    for method, url, _, _ in MUTATING:
        response = user.client.request(
            method, url, content=b"phone=%2B12125550123", headers={"content-type": content_type}
        )
        assert response.status_code == 415, f"{method} {url} with {content_type}"
    # nothing happened: the user is still there and signed in, and no SMS went out
    assert user.me().status_code == 200
    assert env.notifier.sent == []
    assert env.db.count("app_user", "id = %s", (user.id,)) == 1


def test_a_json_body_sent_with_a_form_content_type_is_still_415(env):
    user = env.new_user()
    response = user.client.post(
        "/api/me/phone",
        content=b'{"phone": "+12125550123"}',
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 415
    assert env.notifier.sent == []


@pytest.mark.parametrize(("method", "url", "body", "expected"), MUTATING)
def test_every_mutating_endpoint_accepts_application_json(env, method, url, body, expected):
    user = env.new_user()
    headers = {"content-type": "application/json"}
    response = user.client.request(
        method, url, json=body, headers=headers if body is None else None
    )
    assert response.status_code in expected, response.text


@pytest.mark.parametrize(("method", "url", "body", "expected"), MUTATING)
def test_a_json_content_type_with_a_charset_is_accepted(env, method, url, body, expected):
    user = env.new_user()
    response = user.client.request(
        method,
        url,
        content=b"" if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json; charset=utf-8"},
    )
    assert response.status_code in expected, response.text


def test_a_get_needs_no_content_type(env):
    user = env.new_user()
    assert user.client.get("/api/me").status_code == 200
    assert user.client.get("/api/commutes").status_code == 200
