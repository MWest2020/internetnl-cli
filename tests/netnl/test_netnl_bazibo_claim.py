"""`GET /bazibo/claim` (openspec/changes/add-bazibo-unlock D14): the code on
screen after a Stripe Payment Link checkout, verified with Stripe (a fake
fetch here), keyed on the session id like the webhook."""

from __future__ import annotations

import logging
import re

import pytest
from starlette.testclient import TestClient

from netnl import bazibo, bazibo_claim, store
from netnl.api import create_app
from netnl.errors import SettingsError
from netnl.settings import load

from test_netnl_bazibo import TEST_PUB, _code_from_mail, _reset_rate_limit, bazibo_env  # noqa: F401
from test_netnl_stripe import PLINK, WHSEC, codes, post, session_event

API_KEY = "rk_" + "live_" + "not-a-real-key"  # split: no key-shaped literal in git
PRICE = "price_1TestPriceAbc"
SID = "cs_live_a1Bc2De3"


def stripe_session(*, sid=SID, link=PLINK, paid=True, live=True, status="complete", mode="payment",
                   price=PRICE):
    return {
        "id": sid, "object": "checkout.session", "mode": mode, "status": status,
        "payment_status": "paid" if paid else "unpaid", "payment_link": link, "livemode": live,
        "amount_total": 100, "currency": "eur",
        "customer_details": {"email": "ouder@example.org"},
        "line_items": {"object": "list", "data": [{"price": {"id": price}, "quantity": 1}]},
    }


class FakeStripe:
    """`(api_key, session_id) -> dict`, like `bazibo_claim.urllib_fetch`."""

    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def __call__(self, api_key: str, session_id: str) -> dict:
        self.calls.append((api_key, session_id))
        if self.error is not None:
            raise self.error
        if session_id not in self.sessions:
            raise bazibo_claim.StripeNotFound()
        return self.sessions[session_id]


@pytest.fixture(autouse=True)
def _reset_claim_rate():
    bazibo_claim.reset_state()
    yield
    bazibo_claim.reset_state()


@pytest.fixture
def c_env(bazibo_env) -> dict:
    env = dict(bazibo_env, NETNL_STRIPE_WEBHOOK_SECRET=WHSEC, NETNL_STRIPE_PAYMENT_LINK_ID=PLINK,
               NETNL_STRIPE_API_KEY=API_KEY, NETNL_STRIPE_PRICE_ID=PRICE,
               NETNL_BAZIBO_MAIL_REPLY_TO="hallo@bazibo.nl")
    env.pop("NETNL_BAZIBO_EXTRA_ID")
    return env


@pytest.fixture
def fake_stripe() -> FakeStripe:
    f = FakeStripe()
    f.sessions[SID] = stripe_session()
    return f


@pytest.fixture
def c_app(c_env, fake_opener, clock, recording_sender, fake_stripe):
    return create_app(load(c_env), opener=fake_opener, now=clock, sender=recording_sender,
                      stripe_fetch=fake_stripe)


@pytest.fixture
def c_client(c_app):
    return TestClient(c_app, raise_server_exceptions=False)


@pytest.fixture
def c_conn(c_app):
    c = store.connect(c_app.state.settings.db)
    yield c
    c.close()


_CODE_RE = re.compile(r"BZB1\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{86}")


def page_code(resp) -> str | None:
    found = set(_CODE_RE.findall(resp.text))
    assert len(found) <= 1
    return found.pop() if found else None


def claim(client, sid=SID, **headers):
    return client.get("/bazibo/claim", params={"session_id": sid}, headers=headers)


# --- the happy path -----------------------------------------------------------


def test_paid_session_shows_a_valid_code_with_button_qr_and_mail_note(c_client, c_conn, fake_stripe):
    resp = claim(c_client)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    code = page_code(resp)
    verified = bazibo.verify(TEST_PUB, code)
    assert verified is not None
    assert f'href="https://bazibo.nl/#unlock={code}"' in resp.text
    assert "Ontgrendel Bazibo" in resp.text and "Unlock Bazibo" in resp.text
    assert "<svg" in resp.text
    assert "We also mailed it to you" in resp.text and "ook naar je gemaild" in resp.text
    assert "in de Android-app vanaf versie 1.17 (Instellingen › Al een code?), niet in de iPhone- en iPad-app" in resp.text
    assert "in the Android app from version 1.17 (Settings › Already have a code?), not in the iPhone and iPad app" in resp.text
    assert "hallo@bazibo.nl" in resp.text
    row = store.find_bazibo_issuance(c_conn, SID)
    assert row["state"] == store.BAZIBO_SHOWN and row["attempts"] == 0
    assert row["code_id"] == verified.code_id_hex
    assert fake_stripe.calls == [(API_KEY, SID)]


def test_security_headers_no_store_and_own_csp(c_client):
    resp = claim(c_client)
    assert resp.headers["cache-control"] == "no-store"
    csp = resp.headers["content-security-policy"]
    assert csp.startswith("default-src 'none'; style-src 'sha256-")
    assert "frame-ancestors 'none'" in csp and "script-src" not in csp
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "noindex" in resp.headers["x-robots-tag"]
    # The hash in the CSP matches the one inline stylesheet on the page.
    [style] = re.findall(r"<style>(.*?)</style>", resp.text, re.S)
    import base64
    import hashlib
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert f"'sha256-{digest}'" in csp
    assert "style=" not in resp.text and "<script" not in resp.text


def test_the_same_code_every_time(c_client, c_conn):
    first = page_code(claim(c_client))
    second = page_code(claim(c_client))
    assert first == second
    assert c_conn.execute("SELECT COUNT(*) AS n FROM bazibo_issuance").fetchone()["n"] == 1


def test_the_code_is_never_logged_or_stored(c_client, c_conn, caplog):
    caplog.set_level(logging.DEBUG)
    code = page_code(claim(c_client))
    assert code not in caplog.text
    assert "event=bazibo-claim outcome=issued" in caplog.text
    dump = "\n".join(c_conn.iterdump())
    assert code not in dump
    assert code.split(".")[1] not in dump


# --- the same code as the webhook --------------------------------------------


def test_webhook_first_then_claim_shows_the_mailed_code(c_client, c_conn, clock, recording_sender, fake_stripe):
    fake_stripe.sessions[SID] = stripe_session()
    assert post(c_client, clock, session_event(sid=SID)).status_code == 200
    [m] = codes(recording_sender)
    assert page_code(claim(c_client)) == _code_from_mail(m)
    assert store.find_bazibo_issuance(c_conn, SID)["state"] == "delivered"
    assert len(recording_sender.sent) == 1  # the claim mails nothing


def test_claim_first_then_webhook_mails_the_shown_code(c_client, c_conn, clock, recording_sender):
    shown = page_code(claim(c_client))
    assert recording_sender.sent == []
    assert post(c_client, clock, session_event(sid=SID)).status_code == 200
    [m] = codes(recording_sender)
    assert _code_from_mail(m) == shown
    row = store.find_bazibo_issuance(c_conn, SID)
    assert row["state"] == "delivered" and row["attempts"] == 1
    # and a replay of the webhook mails nothing more
    assert post(c_client, clock, session_event(sid=SID)).status_code == 200
    assert len(codes(recording_sender)) == 1


def test_claim_then_webhook_on_another_day_keeps_the_issued_day(c_client, clock, recording_sender):
    shown = page_code(claim(c_client))
    clock.advance(3 * 86400)
    post(c_client, clock, session_event(sid=SID))
    [m] = codes(recording_sender)
    assert _code_from_mail(m) == shown


def test_undeliverable_row_gets_a_code_id_once(c_client, c_conn, clock, recording_sender):
    assert post(c_client, clock, session_event(sid=SID, email=None)).status_code == 200
    assert store.find_bazibo_issuance(c_conn, SID)["code_id"] == ""
    first = page_code(claim(c_client))
    assert first is not None
    row = store.find_bazibo_issuance(c_conn, SID)
    assert row["state"] == "undeliverable" and row["code_id"] == bazibo.verify(TEST_PUB, first).code_id_hex
    assert page_code(claim(c_client)) == first
    assert recording_sender.sent == []


def test_a_failed_mail_row_shows_the_code_the_retry_will_send(c_client, c_conn, clock, recording_sender):
    store.insert_bazibo_issuance(
        c_conn, txn_id=SID, code_id="ab" * 10, state="failed", attempts=1,
        created_at="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
    )
    c_conn.commit()
    shown = page_code(claim(c_client))
    assert bazibo.verify(TEST_PUB, shown).code_id_hex == "ab" * 10
    post(c_client, clock, session_event(sid=SID))
    [m] = codes(recording_sender)
    assert _code_from_mail(m) == shown


# --- hand resends and revocation -----------------------------------------------


def _row(conn, txn, code_id, created):
    store.insert_bazibo_issuance(conn, txn_id=txn, code_id=code_id, state="delivered", attempts=1,
                                 created_at=created, updated_at=created)
    conn.commit()


def test_a_hand_resend_is_the_code_shown(c_client, c_conn):
    _row(c_conn, SID, "11" * 10, "2026-01-01T11:52:23+00:00")
    _row(c_conn, SID + "-resend1", "22" * 10, "2026-01-01T12:10:44+00:00")
    _row(c_conn, SID + "X", "33" * 10, "2026-01-01T13:00:00+00:00")          # another session
    _row(c_conn, SID + "-resend1x", "44" * 10, "2026-01-01T13:00:00+00:00")  # not a resend ref
    assert bazibo.verify(TEST_PUB, page_code(claim(c_client))).code_id_hex == "22" * 10


def test_a_revoked_resend_falls_back_to_the_original(c_client, c_conn):
    _row(c_conn, SID, "11" * 10, "2026-01-01T11:52:23+00:00")
    _row(c_conn, SID + "-resend1", "22" * 10, "2026-01-01T12:10:44+00:00")
    store.revoke_bazibo_code(c_conn, "22" * 10, reason="manual", at="2026-01-01T13:00:00+00:00")
    c_conn.commit()
    assert bazibo.verify(TEST_PUB, page_code(claim(c_client))).code_id_hex == "11" * 10


def test_all_codes_revoked_is_a_page_without_a_code(c_client, c_conn):
    _row(c_conn, SID, "11" * 10, "2026-01-01T11:52:23+00:00")
    store.revoke_bazibo_code(c_conn, "11" * 10, reason="manual", at="2026-01-01T13:00:00+00:00")
    c_conn.commit()
    resp = claim(c_client)
    assert resp.status_code == 410 and page_code(resp) is None
    assert "hallo@bazibo.nl" in resp.text
    assert c_conn.execute("SELECT COUNT(*) AS n FROM bazibo_issuance").fetchone()["n"] == 1


# --- Stripe verification --------------------------------------------------------


@pytest.mark.parametrize("change", [
    {"link": "plink_1SomeOtherLink"},
    {"mode": "subscription"},
    {"live": False},
    {"price": "price_1Other"},
    {"sid": "cs_live_other"},
])
def test_foreign_sessions_get_no_code(c_client, c_conn, fake_stripe, change):
    fake_stripe.sessions[SID] = stripe_session(**change)
    resp = claim(c_client)
    assert resp.status_code == 404 and page_code(resp) is None
    assert store.find_bazibo_issuance(c_conn, SID) is None


def test_a_session_without_line_items_fails_the_price_check(c_client, c_conn, fake_stripe):
    s = stripe_session()
    del s["line_items"]
    fake_stripe.sessions[SID] = s
    assert claim(c_client).status_code == 404
    assert store.find_bazibo_issuance(c_conn, SID) is None


@pytest.mark.parametrize("change,refresh", [({"paid": False}, True), ({"paid": False, "status": "open"}, False)])
def test_unpaid_sessions_get_a_waiting_page_without_a_code(c_client, c_conn, fake_stripe, change, refresh):
    fake_stripe.sessions[SID] = stripe_session(**change)
    resp = claim(c_client)
    assert resp.status_code == 200 and page_code(resp) is None
    assert ('http-equiv="refresh"' in resp.text) is refresh
    assert store.find_bazibo_issuance(c_conn, SID) is None
    assert c_conn.execute("SELECT COUNT(*) AS n FROM bazibo_watch").fetchone()["n"] == 0


def test_an_expired_session_is_unknown_and_does_not_refresh(c_client, c_conn, fake_stripe):
    fake_stripe.sessions[SID] = stripe_session(paid=False, status="expired")
    resp = claim(c_client)
    assert resp.status_code == 404 and page_code(resp) is None
    assert 'http-equiv="refresh"' not in resp.text


def test_unknown_session_is_404_without_a_code(c_client, c_conn, fake_stripe):
    resp = claim(c_client, sid="cs_live_unknown1")
    assert resp.status_code == 404 and page_code(resp) is None
    assert "kennen we niet" in resp.text and "do not know this payment" in resp.text
    assert store.find_bazibo_issuance(c_conn, "cs_live_unknown1") is None


@pytest.mark.parametrize("sid", [
    "", "pi_123", "cs_live_", "cs_live_a/../b", "cs_live_a?b", "cs_live_a*", "cs_live_a-resend1",
    "cs_prod_abc", "cs_live_" + "a" * 201, "cs_live_abcé",
])
def test_malformed_session_ids_never_reach_stripe(c_client, fake_stripe, sid):
    resp = claim(c_client, sid=sid)
    assert resp.status_code == 404 and page_code(resp) is None
    assert fake_stripe.calls == []


def test_missing_or_repeated_session_id_never_reaches_stripe(c_client, fake_stripe):
    assert c_client.get("/bazibo/claim").status_code == 404
    assert c_client.get(f"/bazibo/claim?session_id={SID}&session_id={SID}").status_code == 404
    assert fake_stripe.calls == []


def test_stripe_unavailable_is_503_without_a_code(c_client, c_conn, fake_stripe):
    fake_stripe.error = bazibo_claim.StripeUnavailable("http 500")
    resp = claim(c_client)
    assert resp.status_code == 503 and page_code(resp) is None
    assert resp.headers["retry-after"] == "60"
    assert store.find_bazibo_issuance(c_conn, SID) is None


def test_check_session_rejects_non_dicts_and_bad_livemode(c_app):
    bz = c_app.state.settings.bazibo
    assert bazibo_claim.check_session(None, session_id=SID, bz=bz) == "foreign"
    assert bazibo_claim.check_session([], session_id=SID, bz=bz) == "foreign"
    s = stripe_session()
    s["livemode"] = "true"
    assert bazibo_claim.check_session(s, session_id=SID, bz=bz) == "foreign"
    assert bazibo_claim.check_session(stripe_session(), session_id=SID, bz=bz) == "paid"


def test_without_a_price_id_the_link_check_is_enough(c_env, fake_opener, clock, recording_sender, fake_stripe):
    env = dict(c_env)
    env.pop("NETNL_STRIPE_PRICE_ID")
    app = create_app(load(env), opener=fake_opener, now=clock, sender=recording_sender,
                     stripe_fetch=fake_stripe)
    s = stripe_session()
    del s["line_items"]
    fake_stripe.sessions[SID] = s
    assert page_code(claim(TestClient(app))) is not None


def test_test_mode_sessions_only_with_test_mode_allowed(c_env, fake_opener, clock, recording_sender, fake_stripe):
    env = dict(c_env, NETNL_STRIPE_ALLOW_TEST_MODE="1", NETNL_STRIPE_API_KEY="rk_" + "test_" + "not-a-real-key")
    app = create_app(load(env), opener=fake_opener, now=clock, sender=recording_sender,
                     stripe_fetch=fake_stripe)
    fake_stripe.sessions["cs_test_a1"] = stripe_session(sid="cs_test_a1", live=False)
    assert page_code(claim(TestClient(app), sid="cs_test_a1")) is not None


# --- rate limits -----------------------------------------------------------------


def test_per_ip_rate_limit(c_client, fake_stripe):
    for _ in range(10):
        assert claim(c_client, **{"CF-Connecting-IP": "198.51.100.7"}).status_code == 200
    resp = claim(c_client, **{"CF-Connecting-IP": "198.51.100.7"})
    assert resp.status_code == 429 and page_code(resp) is None
    assert resp.headers["retry-after"] == "60"
    assert len(fake_stripe.calls) == 10
    # another client is not affected
    assert claim(c_client, **{"CF-Connecting-IP": "198.51.100.8"}).status_code == 200


def test_malformed_ids_count_towards_the_limit(c_client, fake_stripe):
    for _ in range(10):
        claim(c_client, sid="nope", **{"CF-Connecting-IP": "198.51.100.9"})
    assert claim(c_client, **{"CF-Connecting-IP": "198.51.100.9"}).status_code == 429


def test_global_lookup_cap_cannot_be_evicted_by_many_ip_keys(c_client, fake_stripe, monkeypatch):
    monkeypatch.setattr(bazibo_claim, "GLOBAL_LOOKUPS_PER_MINUTE", 3)
    monkeypatch.setattr(bazibo_claim, "_MAX_BUCKETS", 2)
    for i in range(3):
        sid = f"cs_live_fresh{i}"
        fake_stripe.sessions[sid] = stripe_session(sid=sid)
        assert claim(c_client, sid=sid, **{"CF-Connecting-IP": f"203.0.113.{i}"}).status_code == 200
    resp = claim(c_client, **{"CF-Connecting-IP": "203.0.113.200"})  # SID: not seen yet
    assert resp.status_code == 429
    assert len(fake_stripe.calls) == 3


# --- the route's existence and settings -------------------------------------------


def test_no_route_without_an_api_key(c_env, fake_opener, clock, recording_sender, fake_stripe):
    env = dict(c_env)
    env.pop("NETNL_STRIPE_API_KEY")
    app = create_app(load(env), opener=fake_opener, now=clock, sender=recording_sender,
                     stripe_fetch=fake_stripe)
    resp = TestClient(app).get("/bazibo/claim", params={"session_id": SID})
    assert resp.status_code == 501 and fake_stripe.calls == []


def test_post_is_not_a_route(c_client):
    assert c_client.post("/bazibo/claim", params={"session_id": SID}).status_code == 501


@pytest.mark.parametrize("key", ["sk_bogus", "pk_live_abc", "rk_live_has space", "whsec_abc",
                                 "sk_" + "live_" + "full-secret-key"])
def test_bad_api_key_is_refused_without_echo(c_env, key):
    with pytest.raises(SettingsError) as exc:
        load(dict(c_env, NETNL_STRIPE_API_KEY=key))
    assert key not in str(exc.value)


def test_a_test_key_needs_test_mode(c_env):
    with pytest.raises(SettingsError):
        load(dict(c_env, NETNL_STRIPE_API_KEY="rk_test_abc123"))
    assert load(dict(c_env, NETNL_STRIPE_API_KEY="rk_test_abc123", NETNL_STRIPE_ALLOW_TEST_MODE="1"))


def test_api_key_without_the_webhook_is_refused(bazibo_env):
    with pytest.raises(SettingsError):
        load(dict(bazibo_env, NETNL_STRIPE_API_KEY=API_KEY))


@pytest.mark.parametrize("price", ["prod_123", "price_", "price_a-b"])
def test_bad_price_id_is_refused(c_env, price):
    with pytest.raises(SettingsError):
        load(dict(c_env, NETNL_STRIPE_PRICE_ID=price))


def test_api_key_is_not_in_the_settings_repr(c_env):
    assert API_KEY not in repr(load(c_env))


# --- the watch ---------------------------------------------------------------------


def test_a_claim_without_webhook_is_watched(c_client, c_conn):
    claim(c_client)
    [w] = c_conn.execute("SELECT * FROM bazibo_watch").fetchall()
    assert w["txn_id"] == SID
    [cand] = store.bazibo_alert_candidates(c_conn, "9999")
    assert cand["state"] == store.BAZIBO_SHOWN


def test_session_rows_refuses_glob_metacharacters(c_conn):
    with pytest.raises(ValueError):
        store.bazibo_session_rows(c_conn, "cs_live_*")


# --- the real fetch, against a fake HTTP layer ----------------------------------------


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_urllib_fetch_builds_the_request_and_maps_errors(monkeypatch):
    import io
    import json
    import urllib.error

    seen = {}

    def ok(req, timeout):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["timeout"] = timeout
        return _Resp(json.dumps({"id": SID}).encode())

    monkeypatch.setattr(bazibo_claim.urllib.request, "urlopen", ok)
    assert bazibo_claim.urllib_fetch(API_KEY, SID) == {"id": SID}
    assert seen["url"] == f"https://api.stripe.com/v1/checkout/sessions/{SID}?expand%5B%5D=line_items"
    assert seen["auth"] == f"Bearer {API_KEY}" and seen["timeout"] == 10

    def http(code):
        def raise_(req, timeout):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b"{}"))
        return raise_

    monkeypatch.setattr(bazibo_claim.urllib.request, "urlopen", http(404))
    with pytest.raises(bazibo_claim.StripeNotFound):
        bazibo_claim.urllib_fetch(API_KEY, SID)
    for code in (401, 403, 429, 500):
        monkeypatch.setattr(bazibo_claim.urllib.request, "urlopen", http(code))
        with pytest.raises(bazibo_claim.StripeUnavailable) as exc:
            bazibo_claim.urllib_fetch(API_KEY, SID)
        assert API_KEY not in str(exc.value)

    def down(req, timeout):
        raise urllib.error.URLError(OSError("no route"))

    monkeypatch.setattr(bazibo_claim.urllib.request, "urlopen", down)
    with pytest.raises(bazibo_claim.StripeUnavailable):
        bazibo_claim.urllib_fetch(API_KEY, SID)


# --- review round 1 -------------------------------------------------------------


def test_a_revoked_resend_is_never_replaced_by_a_fresh_code(c_client, c_conn, clock):
    # webhook: no address -> undeliverable row without a code id
    post(c_client, clock, session_event(sid=SID, email=None))
    _row(c_conn, SID + "-resend1", "22" * 10, "2026-01-01T12:10:44+00:00")
    store.revoke_bazibo_code(c_conn, "22" * 10, reason="auto", at="2026-01-01T13:00:00+00:00")
    c_conn.commit()
    resp = claim(c_client)
    assert resp.status_code == 410 and page_code(resp) is None
    assert store.find_bazibo_issuance(c_conn, SID)["code_id"] == ""


def test_a_resend_without_the_session_row_ties_a_late_webhook_to_it(c_client, c_conn, clock, recording_sender):
    _row(c_conn, SID + "-resend1", "22" * 10, "2025-12-30T12:10:44+00:00")
    shown = page_code(claim(c_client))
    assert bazibo.verify(TEST_PUB, shown).code_id_hex == "22" * 10
    row = store.find_bazibo_issuance(c_conn, SID)
    assert row["state"] == store.BAZIBO_SHOWN and row["code_id"] == "22" * 10
    post(c_client, clock, session_event(sid=SID))
    [m] = codes(recording_sender)
    assert _code_from_mail(m) == shown


def test_known_sessions_are_not_charged_to_the_global_cap(c_client, c_conn, fake_stripe, monkeypatch):
    monkeypatch.setattr(bazibo_claim, "GLOBAL_LOOKUPS_PER_MINUTE", 2)
    _row(c_conn, SID, "11" * 10, "2026-01-01T11:52:23+00:00")
    for i in range(2):  # random ids use up the cap
        claim(c_client, sid=f"cs_live_random{i}", **{"CF-Connecting-IP": f"203.0.113.{i}"})
    assert claim(c_client, sid="cs_live_random9", **{"CF-Connecting-IP": "203.0.113.9"}).status_code == 429
    resp = claim(c_client, **{"CF-Connecting-IP": "198.51.100.1"})
    assert resp.status_code == 200 and page_code(resp) is not None
    assert fake_stripe.calls[-1] == (API_KEY, SID)  # still verified with Stripe


def test_no_cors_read_of_the_claim_page(c_client):
    resp = claim(c_client, Origin="https://bazibo.nl")
    assert "access-control-allow-origin" not in resp.headers
    assert resp.headers["cache-control"] == "no-store"


def test_a_locked_database_is_a_friendly_503(c_client, monkeypatch):
    import sqlite3

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bazibo_claim, "_claim_blocking", locked)
    resp = claim(c_client)
    assert resp.status_code == 503 and page_code(resp) is None
    assert resp.headers["content-type"].startswith("text/html")


def test_claim_and_webhook_in_threads_agree(c_env, fake_opener, recording_sender, fake_stripe, tmp_path):
    """Real threads, one database: claim and webhook race for a fresh session."""
    import threading
    from datetime import datetime, timezone

    from conftest import Clock

    clock = Clock(datetime.now(timezone.utc))
    app = create_app(load(c_env), opener=fake_opener, now=clock, sender=recording_sender,
                     stripe_fetch=fake_stripe)
    client = TestClient(app)
    for n in range(8):
        sid = f"cs_live_race{n}"
        fake_stripe.sessions[sid] = stripe_session(sid=sid)
        shown = []
        t1 = threading.Thread(target=lambda: shown.append(page_code(claim(client, sid=sid))))
        t2 = threading.Thread(target=lambda: post(client, clock, session_event(sid=sid)))
        t1.start(); t2.start(); t1.join(); t2.join()
        mailed = [_code_from_mail(m) for m in codes(recording_sender) if m.to == "ouder@example.org"]
        assert shown[0] == mailed[-1]
    assert len(codes(recording_sender)) == 8


def test_only_revoked_resends_and_a_late_webhook_mail_no_fresh_code(c_client, c_conn, clock, recording_sender):
    _row(c_conn, SID + "-resend1", "22" * 10, "2025-12-30T12:10:44+00:00")
    store.revoke_bazibo_code(c_conn, "22" * 10, reason="manual", at="2025-12-31T00:00:00+00:00")
    c_conn.commit()
    assert claim(c_client).status_code == 410
    assert store.find_bazibo_issuance(c_conn, SID)["state"] == "undeliverable"
    post(c_client, clock, session_event(sid=SID))
    assert codes(recording_sender) == []
    assert claim(c_client).status_code == 410
