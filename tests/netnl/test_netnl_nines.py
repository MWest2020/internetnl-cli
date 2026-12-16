"""Nines web unlock codes (MWest2020/nines #50 and #82; Mark, 15 Dec 2026):
the same issuer as Bazibo's with its own key, salt, limits, origins, tables,
Stripe Payment Link, mail and operator routes. Bazibo's own tests (the
rest of this directory) prove Bazibo's replies, mails and rows are what
they were; these prove Nines works and the two never cross.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging

import pytest
from starlette.testclient import TestClient

from netnl import admin_server, bazibo, bazibo_activation, bazibo_claim, mail, store
from netnl.api import create_app
from netnl.settings import load

from test_netnl_bazibo import DEVICE_SALT, TEST_SEED, TEST_SEED_B64, bazibo_env  # noqa: F401

# A throwaway seed of its own: never the production Nines key.
NINES_SEED = bytes(range(100, 132))
NINES_SEED_B64 = base64.b64encode(NINES_SEED).decode()
NINES_PUB = bazibo.public_key_from_seed(NINES_SEED)
NINES_SALT = "nines-test-device-salt-at-least-32-chars"
ORIGIN = "https://worldofnines.com"
WHSEC = "whsec_test_nines0123456789abcdefghijklmnop"
PLINK = "plink_1NinesTestLink"
API_KEY = "rk_test_nines0123456789"
BUYER = "speler@example.org"


@pytest.fixture(autouse=True)
def _reset():
    bazibo_activation.reset_state()
    bazibo_claim.reset_state()
    yield
    bazibo_activation.reset_state()
    bazibo_claim.reset_state()


@pytest.fixture
def nines_env(supporter_env) -> dict:
    env = dict(supporter_env)
    env["NETNL_NINES_SIGNING_KEY"] = NINES_SEED_B64
    env["NETNL_NINES_DEVICE_SALT"] = NINES_SALT
    return env


@pytest.fixture
def shop_env(nines_env) -> dict:
    return dict(
        nines_env,
        NETNL_NINES_STRIPE_WEBHOOK_SECRET=WHSEC,
        NETNL_NINES_STRIPE_PAYMENT_LINK_ID=PLINK,
        NETNL_NINES_STRIPE_ALLOW_TEST_MODE="1",
        NETNL_NINES_STRIPE_API_KEY=API_KEY,
    )


def _client(env, fake_opener, clock, sender, stripe_fetch=None):
    app = create_app(load(env), opener=fake_opener, now=clock, sender=sender, stripe_fetch=stripe_fetch)
    return TestClient(app, raise_server_exceptions=False), app


def _conn(app):
    return store.connect(app.state.settings.db)


def nines_code(day: int = 20437, code_id: bytes = b"\x01" * 10, seed: bytes = NINES_SEED) -> str:
    return bazibo.mint(seed, day=day, code_id=code_id, fmt=bazibo.NINES)


def device(n: int) -> str:
    return f"{n:032x}"


def activate(client, code, dev, origin=ORIGIN):
    return client.post("/nines/activate", content=json.dumps({"code": code, "device": dev}),
                       headers={"Origin": origin, "Content-Type": "application/json"})


# --- the code format -------------------------------------------------------


def test_a_nines_code_is_the_games_format_and_never_opens_bazibo():
    code = nines_code()
    assert code.startswith("NINES1.") and len(code) == 116 == bazibo.NINES.code_len
    assert bazibo.verify(NINES_PUB, code, bazibo.NINES).code_id == b"\x01" * 10
    # the same seed signing for Bazibo makes a code Nines refuses, and back
    bz = bazibo.mint(NINES_SEED, day=20437, code_id=b"\x01" * 10)
    assert bazibo.verify(NINES_PUB, bz, bazibo.NINES) is None
    assert bazibo.verify(NINES_PUB, code) is None
    # a Bazibo-shaped body under the Nines prefix: the domain string differs, so the signature fails
    forged = "NINES1." + bz[len("BZB1."):]
    assert bazibo.verify(NINES_PUB, forged, bazibo.NINES) is None
    assert bazibo.links(code, bazibo.NINES) == (
        "https://worldofnines.com/play/#unlock=" + code,
        "https://mwest2020.github.io/nines/#unlock=" + code,
    )


# --- settings -----------------------------------------------------------------


def test_no_key_no_nines(supporter_env):
    assert load(supporter_env).nines is None


def test_defaults_five_devices_fifty_to_revoke_the_website_only(nines_env):
    n = load(nines_env).nines
    assert n.product == "nines" and n.enabled
    assert (n.device_limit, n.auto_revoke_at, n.activate_per_minute) == (5, 50, 10)
    assert n.allowed_origins == ("https://worldofnines.com", "https://mwest2020.github.io")
    assert n.stripe_webhook_secret is None and n.mail.from_name == "Nines"
    assert "signing_seed" not in repr(n) and NINES_SALT not in repr(n)


@pytest.mark.parametrize("change", [
    {"NETNL_NINES_DEVICE_SALT": None},
    {"NETNL_NINES_DEVICE_SALT": "short"},
    {"NETNL_NINES_SIGNING_KEY": "not-a-key"},
    {"NETNL_NINES_PUBLIC_KEY": "A" * 43},
    {"NETNL_NINES_STRIPE_WEBHOOK_SECRET": WHSEC},
    {"NETNL_NINES_STRIPE_PAYMENT_LINK_ID": PLINK},
    {"NETNL_NINES_ALLOWED_ORIGINS": "capacitor://localhost"},
    {"NETNL_NINES_AUTO_REVOKE_AT": "5"},
])
def test_a_wrong_nines_setting_turns_nines_off_never_bazibo(bazibo_env, change, caplog):
    env = dict(bazibo_env, NETNL_NINES_SIGNING_KEY=NINES_SEED_B64, NETNL_NINES_DEVICE_SALT=NINES_SALT)
    for k, v in change.items():
        if v is None:
            env.pop(k)
        else:
            env[k] = v
    with caplog.at_level(logging.ERROR, logger="netnl.nines"):
        s = load(env)
    assert s.nines is None and s.bazibo is not None and s.bazibo.enabled
    assert "event=nines-config-error" in caplog.text
    assert NINES_SEED_B64 not in caplog.text and NINES_SALT not in caplog.text and WHSEC not in caplog.text


def test_a_live_full_secret_key_is_refused(shop_env):
    assert load(dict(shop_env, NETNL_NINES_STRIPE_API_KEY="sk_live_abc")).nines is None
    assert load(dict(shop_env, NETNL_NINES_STRIPE_ALLOW_TEST_MODE="0")).nines is None  # a test key without test mode
    assert load(shop_env).nines.stripe_api_key == API_KEY


# --- POST /nines/activate ---------------------------------------------------


def test_five_devices_then_limit_then_revoked_at_fifty(nines_env, fake_opener, clock, recording_sender, caplog):
    client, app = _client(nines_env, fake_opener, clock, recording_sender)
    code = nines_code()
    # the per-IP limit is 10 a minute: one IP key per call keeps it out of the way
    for i in range(1, 6):
        r = client.post("/nines/activate", content=json.dumps({"code": code, "device": device(i)}),
                        headers={"Origin": ORIGIN, "CF-Connecting-IP": f"10.0.0.{i}"})
        assert r.status_code == 200 and r.json() == {"status": "ok"}
        assert r.headers["access-control-allow-origin"] == ORIGIN and r.headers["cache-control"] == "no-store"
    # the same device again is still fine
    assert activate(client, code, device(3)).json() == {"status": "ok"}
    with caplog.at_level(logging.INFO):
        r = client.post("/nines/activate", content=json.dumps({"code": code, "device": device(6)}),
                        headers={"Origin": ORIGIN, "CF-Connecting-IP": "10.0.1.6"})
    assert r.status_code == 409 and r.json() == {"error": "limit"}
    assert "event=nines-device-limit" in caplog.text and code not in caplog.text
    for i in range(7, 50):
        r = client.post("/nines/activate", content=json.dumps({"code": code, "device": device(i)}),
                        headers={"Origin": ORIGIN, "CF-Connecting-IP": f"10.0.2.{i}"})
        assert r.json() == {"error": "limit"}
    r = client.post("/nines/activate", content=json.dumps({"code": code, "device": device(50)}),
                    headers={"Origin": ORIGIN, "CF-Connecting-IP": "10.0.3.50"})
    assert r.status_code == 410 and r.json() == {"error": "revoked"}
    # revoked for every device now, the first one too
    assert activate(client, code, device(1)).status_code == 410
    conn = _conn(app)
    try:
        assert store.count_bazibo_devices(conn, "01" * 10, "nines") == 50
        assert store.count_bazibo_devices(conn, "01" * 10) == 0  # Bazibo's table untouched
        assert store.bazibo_revocation(conn, "01" * 10, "nines")["reason"] == "auto"
        assert store.bazibo_revocation(conn, "01" * 10) is None
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert code not in dump and device(1) not in dump and "10.0.0.1" not in dump


def test_only_the_websites_origins_and_only_nines_codes(nines_env, bazibo_env, fake_opener, clock, recording_sender):
    env = dict(bazibo_env, NETNL_NINES_SIGNING_KEY=NINES_SEED_B64, NETNL_NINES_DEVICE_SALT=NINES_SALT)
    client, _ = _client(env, fake_opener, clock, recording_sender)
    code = nines_code()
    for origin in ("https://bazibo.nl", "https://localhost", "capacitor://localhost", "https://evil.example"):
        r = activate(client, code, device(1), origin)
        assert r.status_code == 403 and r.json() == {"error": "origin"}
        assert "access-control-allow-origin" not in r.headers
    assert activate(client, code, device(1), "https://mwest2020.github.io").status_code == 200
    # a Bazibo code is invalid here, and a Nines code is invalid on Bazibo's route
    bz = bazibo.mint(TEST_SEED, day=20437, code_id=b"\x02" * 10)
    assert activate(client, bz, device(2)).json() == {"error": "invalid"}
    r = client.post("/bazibo/activate", content=json.dumps({"code": code, "device": device(2)}),
                    headers={"Origin": "https://bazibo.nl"})
    assert r.json() == {"error": "invalid"}
    # a code signed by another key with the Nines prefix
    assert activate(client, nines_code(seed=TEST_SEED), device(3)).json() == {"error": "invalid"}
    # the preflight answers the website, nobody else
    pre = client.options("/nines/activate", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 204 and pre.headers["access-control-allow-methods"] == "POST, OPTIONS"
    pre = client.options("/nines/activate", headers={"Origin": "https://bazibo.nl"})
    assert "access-control-allow-methods" not in pre.headers


def test_a_preview_origin_is_set_by_the_operator(nines_env, fake_opener, clock, recording_sender):
    env = dict(nines_env, NETNL_NINES_ALLOWED_ORIGINS="https://worldofnines.com,https://nines-hints-preview.pages.dev")
    client, _ = _client(env, fake_opener, clock, recording_sender)
    assert activate(client, nines_code(), device(1), "https://nines-hints-preview.pages.dev").status_code == 200
    assert activate(client, nines_code(), device(2), "https://mwest2020.github.io").status_code == 403


def test_without_a_key_the_route_does_not_exist(supporter_env, fake_opener, clock, recording_sender):
    client, _ = _client(supporter_env, fake_opener, clock, recording_sender)
    assert activate(client, nines_code(), device(1)).status_code == 501


def test_nines_and_bazibo_rate_limits_are_separate(bazibo_env, fake_opener, clock, recording_sender):
    env = dict(bazibo_env, NETNL_NINES_SIGNING_KEY=NINES_SEED_B64, NETNL_NINES_DEVICE_SALT=NINES_SALT,
               NETNL_NINES_ACTIVATE_PER_MINUTE="1")
    client, _ = _client(env, fake_opener, clock, recording_sender)
    assert activate(client, nines_code(), device(1)).status_code == 200
    assert activate(client, nines_code(), device(1)).json() == {"error": "rate"}
    bz = bazibo.mint(TEST_SEED, day=20437, code_id=b"\x02" * 10)
    r = client.post("/bazibo/activate", content=json.dumps({"code": bz, "device": device(1)}),
                    headers={"Origin": "https://bazibo.nl"})
    assert r.json() == {"status": "ok", "devices": 1, "limit": 10, "home": "bazibo"}


# --- POST /webhooks/stripe/nines ---------------------------------------------


def session(*, sid="cs_test_n1", link=PLINK, live=False, email=BUYER, paid=True):
    return {
        "id": sid, "object": "checkout.session", "mode": "payment", "status": "complete",
        "payment_status": "paid" if paid else "unpaid", "payment_link": link, "livemode": live,
        "amount_total": 100, "currency": "eur", "customer_details": {"email": email},
        "line_items": {"data": [{"price": {"id": "price_1Nines"}}]},
    }


def post_event(client, clock, obj, *, path="/webhooks/stripe/nines", secret=WHSEC):
    event = {"id": "evt_n1", "type": "checkout.session.completed", "livemode": obj["livemode"],
             "data": {"object": obj}}
    body = json.dumps(event).encode()
    ts = int(clock().timestamp())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return client.post(path, content=body, headers={"Stripe-Signature": f"t={ts},v1={sig}",
                                                   "Content-Type": "application/json"})


def _code_in(m: mail.Mail) -> str:
    return next(line.strip() for line in m.body.splitlines() if line.strip().startswith("NINES1."))


def test_a_paid_test_session_mails_one_nines_code(shop_env, fake_opener, clock, recording_sender):
    client, app = _client(shop_env, fake_opener, clock, recording_sender)
    r = post_event(client, clock, session())
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    [m] = recording_sender.sent
    assert m.product == "nines" and m.to == BUYER and m.subject == "Je Nines-code / Your Nines code"
    code = _code_in(m)
    v = bazibo.verify(NINES_PUB, code, bazibo.NINES)
    assert v is not None
    assert f"https://worldofnines.com/play/#unlock={code}" in m.body
    assert "maximaal 5 apparaten" in m.body and "Google Play" in m.body
    assert "App Store" not in m.body and "iPhone" not in m.body
    assert m.html is not None and m.inline_images[0].cid == "nines-qr@worldofnines.com"
    # a replay is the same purchase: no second mail
    assert post_event(client, clock, session()).json() == {"status": "ok"}
    assert len(recording_sender.sent) == 1
    conn = _conn(app)
    try:
        row = store.find_bazibo_issuance(conn, "cs_test_n1", "nines")
        assert row["code_id"] == v.code_id_hex and row["state"] == store.SUPPORTER_DELIVERED
        assert store.find_bazibo_issuance(conn, "cs_test_n1") is None
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert code not in dump and BUYER not in dump


def test_the_nines_endpoint_takes_only_its_own_secret_link_and_mode(shop_env, bazibo_env, fake_opener, clock, recording_sender):
    env = dict(shop_env, NETNL_STRIPE_WEBHOOK_SECRET="whsec_bazibo0123456789", NETNL_STRIPE_PAYMENT_LINK_ID="plink_1Bazibo",
               NETNL_BAZIBO_SIGNING_KEY=TEST_SEED_B64, NETNL_BAZIBO_DEVICE_SALT=DEVICE_SALT)
    client, _ = _client(env, fake_opener, clock, recording_sender)
    # Bazibo's secret on the Nines endpoint
    assert post_event(client, clock, session(), secret="whsec_bazibo0123456789").status_code == 401
    # another link (Bazibo's) on the Nines endpoint is ignored, and a Nines session on Bazibo's endpoint too
    assert post_event(client, clock, session(link="plink_1Bazibo")).json() == {"status": "ignored"}
    assert post_event(client, clock, session(), path="/webhooks/stripe", secret="whsec_bazibo0123456789").json() == {"status": "ignored"}
    assert recording_sender.sent == []


def test_test_mode_sessions_mint_only_while_allowed(shop_env, fake_opener, clock, recording_sender):
    env = dict(shop_env, NETNL_NINES_STRIPE_ALLOW_TEST_MODE="0", NETNL_NINES_STRIPE_API_KEY="rk_live_nines012345")
    client, _ = _client(env, fake_opener, clock, recording_sender)
    assert post_event(client, clock, session(live=False)).json() == {"status": "ignored"}
    assert post_event(client, clock, session(sid="cs_live_n2", live=True)).json() == {"status": "ok"}


# --- GET /nines/claim ---------------------------------------------------------


def test_the_claim_page_shows_the_same_code_as_the_mail(shop_env, fake_opener, clock, recording_sender):
    seen = []

    def fake_stripe(key, sid):
        seen.append(key)
        return session(sid=sid)

    client, _ = _client(shop_env, fake_opener, clock, recording_sender, stripe_fetch=fake_stripe)
    r = client.get("/nines/claim", params={"session_id": "cs_test_n1"}, headers={"Origin": ORIGIN})
    assert r.status_code == 200 and seen == [API_KEY]
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-security-policy"] == bazibo_claim.CSP
    assert "access-control-allow-origin" not in r.headers  # no script may read a code off it
    page = r.text
    assert "<title>Nines</title>" in page and "Bazibo" not in page
    code = page.split('<div class="code">')[1].split("</div>")[0]
    assert bazibo.verify(NINES_PUB, code, bazibo.NINES) is not None
    assert f'href="https://worldofnines.com/play/#unlock={code}"' in page
    # the webhook that follows mails that same code
    post_event(client, clock, session())
    assert _code_in(recording_sender.sent[0]) == code


def test_the_claim_page_refuses_a_bazibo_session(shop_env, fake_opener, clock, recording_sender):
    client, _ = _client(shop_env, fake_opener, clock, recording_sender,
                        stripe_fetch=lambda key, sid: session(sid=sid, link="plink_1Bazibo"))
    r = client.get("/nines/claim", params={"session_id": "cs_test_n9"})
    assert r.status_code == 404 and "Nines" in r.text and "Bazibo" not in r.text


# --- the mail's sender --------------------------------------------------------


def test_the_nines_mail_comes_from_nines(shop_env, monkeypatch):
    made = []

    def fake_smtp_sender(**kw):
        made.append(kw)
        return lambda m: None

    monkeypatch.setattr(mail, "smtp_sender", fake_smtp_sender)
    env = dict(shop_env, NETNL_NINES_MAIL_FROM="mark@westerweel.work")
    mail.build_sender(load(env))
    froms = [kw["from_addr"] for kw in made]
    assert "Nines <mark@westerweel.work>" in froms


# --- netnl-admin-serve: nines-mint --------------------------------------------

TOKEN = "n" * 64
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _admin(env, clock):
    env = dict(env, **{admin_server.NINES_TOKEN_HASH_ENV: TOKEN_HASH})
    return TestClient(admin_server.create_admin_app(load(env), env, now=clock)), load(env)


def test_nines_mint_revoke_forget(nines_env, fake_opener, clock, recording_sender):
    admin, settings = _admin(nines_env, clock)
    r = admin.post("/nines/admin/mint", headers=AUTH, json={"ref": "apple-review"})
    assert r.status_code == 200
    body = r.json()
    assert bazibo.verify(NINES_PUB, body["code"], bazibo.NINES).code_id_hex == body["code_id"]
    assert body["links"][0] == "https://worldofnines.com/play/#unlock=" + body["code"]
    assert admin.post("/nines/admin/mint", headers=AUTH, json={"ref": "apple-review"}).json()["code"] == body["code"]
    # Bazibo's routes are off without Bazibo's own token, and the Nines token opens nothing there
    assert admin.post("/bazibo/admin/mint", headers=AUTH).status_code == 503

    client, _ = _client(nines_env, fake_opener, clock, recording_sender)
    assert activate(client, body["code"], device(1)).status_code == 200
    r = admin.post("/nines/admin/forget-devices", headers=AUTH, json={"code_id": body["code_id"]})
    assert r.json() == {"code_id": body["code_id"], "removed": 1}
    assert admin.post("/nines/admin/forget-devices", headers=AUTH, json={"code_id": "f" * 20}).status_code == 404
    r = admin.post("/nines/admin/revoke", headers=AUTH, json={"code_id": body["code_id"]})
    assert r.json() == {"code_id": body["code_id"], "revoked": True}
    assert activate(client, body["code"], device(1)).status_code == 410
    assert admin.post("/nines/admin/revoke", headers=AUTH, json={"code_id": body["code_id"]}).status_code == 409
    conn = store.connect(settings.db)
    try:
        events = [r["event"] for r in conn.execute("SELECT event FROM audit ORDER BY id")]
        assert store.find_bazibo_issuance(conn, "admin-ref-apple-review", "nines") is not None
        assert store.find_bazibo_issuance(conn, "admin-ref-apple-review") is None
    finally:
        conn.close()
    assert events[:1] == ["nines-admin-mint"] and "nines-forget-devices" in events and "nines-revoke" in events


def test_nines_admin_is_off_without_its_token_or_its_key(nines_env, supporter_env, clock):
    admin = TestClient(admin_server.create_admin_app(load(nines_env), nines_env, now=clock))
    assert admin.post("/nines/admin/mint", headers=AUTH).json() == {"error": "off"}
    admin, _ = _admin(supporter_env, clock)
    assert admin.post("/nines/admin/mint", headers=AUTH).json() == {"error": "off"}
    admin, _ = _admin(nines_env, clock)
    assert admin.post("/nines/admin/mint", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_a_preview_link_base_points_mail_and_claim_at_the_preview(shop_env, fake_opener, clock, recording_sender):
    base = "https://nines-hints-preview.pages.dev/#unlock="
    client, _ = _client(dict(shop_env, NETNL_NINES_LINK_BASE=base), fake_opener, clock, recording_sender,
                        stripe_fetch=lambda key, sid: session(sid=sid))
    page = client.get("/nines/claim", params={"session_id": "cs_test_p1"}).text
    code = page.split('<div class="code">')[1].split("</div>")[0]
    assert f'href="{base}{code}"' in page and "worldofnines.com/play" not in page
    post_event(client, clock, session(sid="cs_test_p1"))
    assert f"{base}{code}" in recording_sender.sent[0].body
    for bad in ("http://x.example/#unlock=", "https://x.example/", "https://x.example/#unlock=<x>"):
        assert load(dict(shop_env, NETNL_NINES_LINK_BASE=bad)).nines is None


def test_a_wrong_setting_logs_the_variable_never_its_value(nines_env, caplog):
    with caplog.at_level(logging.ERROR, logger="netnl.nines"):
        assert load(dict(nines_env, NETNL_NINES_MAIL_FROM="Nines <someone@example.org>")).nines is None
        assert load(dict(nines_env, NETNL_NINES_STRIPE_PAYMENT_LINK_ID="rk_live_pasted_secret",
                         NETNL_NINES_STRIPE_WEBHOOK_SECRET=WHSEC)).nines is None
    assert "var=NETNL_NINES_MAIL_FROM" in caplog.text and "var=NETNL_NINES_STRIPE_PAYMENT_LINK_ID" in caplog.text
    assert "someone@example.org" not in caplog.text and "rk_live_pasted_secret" not in caplog.text


def test_nines_claims_never_use_up_bazibos_global_window():
    import time
    now = time.monotonic()
    for _ in range(bazibo_claim.GLOBAL_LOOKUPS_PER_MINUTE):
        assert bazibo_claim._allow_global(bazibo_claim.GLOBAL_LOOKUPS_PER_MINUTE, now, "nines")
    assert not bazibo_claim._allow_global(bazibo_claim.GLOBAL_LOOKUPS_PER_MINUTE, now, "nines")
    assert bazibo_claim._allow_global(bazibo_claim.GLOBAL_LOOKUPS_PER_MINUTE, now)


def test_stripe_setup_for_nines_defaults_to_its_own_endpoint():
    from netnl import stripe_setup

    calls = []

    def req(method, path, params):
        calls.append((method, path, params))
        if method == "GET":
            return {"data": [], "has_more": False}
        return {"id": {"/v1/products": "prod_1", "/v1/prices": "price_1", "/v1/payment_links": "plink_1N",
                       "/v1/webhook_endpoints": "we_1"}[path], "livemode": False, "url": "https://buy.stripe.com/test_x",
                "secret": "whsec_x"}

    stripe_setup.ensure(req, which="nines")
    hook = next(p for m, path, p in calls if m == "POST" and path == "/v1/webhook_endpoints")
    assert ("url", "https://api.westerweel.work/webhooks/stripe/nines") in hook
    link = next(p for m, path, p in calls if m == "POST" and path == "/v1/payment_links")
    assert ("after_completion[redirect][url]", "https://api.westerweel.work/nines/claim?session_id={CHECKOUT_SESSION_ID}") in link
    assert ("metadata[nines]", "web-unlock") in link
