"""Codes for store buyers and one code in several apps (Mark, 16 Dec 2026):
`POST /bazibo/store-claim` with Google Play and App Store answers mocked
(valid, refunded, pending, wrong product, test purchase, replay, store
down), the App Store notifications, Google's voided purchases, the home
app and the per-app device limits (10 at home, 3 in each other app), the
self-service forget, and the privacy of it all.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID
from starlette.testclient import TestClient

from netnl import admin, bazibo, bazibo_activation, bazibo_store, store, store_verify
from netnl import mail as mail_mod
from netnl.api import create_app
from netnl.errors import SettingsError
from netnl.settings import load

from test_netnl_bazibo import DEVICE_SALT, EXTRA_ID, TEST_PUB, TEST_SEED_B64

ORIGIN = "https://localhost"  # the Android app (Capacitor)
TOKEN = "opaque-purchase-token." + "x" * 120
ORDER = "GPA.3301-1234-5678-90123"


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    bazibo_activation.reset_state()
    yield
    bazibo_activation.reset_state()


# --- a fake Apple PKI and JWS ---------------------------------------------------------

LEAF_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
INTER_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject, issuer, pub, issuer_key, *, ca, marker=None, not_after=None):
    b = (
        x509.CertificateBuilder()
        .subject_name(_name(subject)).issuer_name(_name(issuer))
        .public_key(pub).serial_number(x509.random_serial_number())
        .not_valid_before(datetime(2025, 1, 1, tzinfo=timezone.utc))
        .not_valid_after(not_after or datetime(2030, 1, 1, tzinfo=timezone.utc))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if marker is not None:
        b = b.add_extension(x509.UnrecognizedExtension(marker, b"\x05\x00"), critical=False)
    return b.sign(issuer_key, hashes.SHA256())


class ApplePKI:
    def __init__(self, *, leaf_marker=True, inter_marker=True, leaf_expired=False):
        self.root_key = ec.generate_private_key(ec.SECP384R1())
        self.inter_key = ec.generate_private_key(ec.SECP256R1())
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())
        self.root = _cert("Test Root", "Test Root", self.root_key.public_key(), self.root_key, ca=True)
        self.inter = _cert("Test WWDR", "Test Root", self.inter_key.public_key(), self.root_key, ca=True,
                           marker=INTER_OID if inter_marker else None)
        self.leaf = _cert("Test Leaf", "Test WWDR", self.leaf_key.public_key(), self.inter_key, ca=False,
                          marker=LEAF_OID if leaf_marker else None,
                          not_after=datetime(2025, 6, 1, tzinfo=timezone.utc) if leaf_expired else None)

    @property
    def roots(self):
        return (self.root.public_bytes(serialization.Encoding.DER),)

    def jws(self, payload: dict, *, alg="ES256", key=None) -> str:
        der = lambda c: base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode()  # noqa: E731
        header = {"alg": alg, "x5c": [der(self.leaf), der(self.inter), der(self.root)]}
        b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()  # noqa: E731
        signing = b64(json.dumps(header).encode()) + "." + b64(json.dumps(payload).encode())
        r, s = decode_dss_signature((key or self.leaf_key).sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
        return signing + "." + b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def apple_txn(original="2000000123456789", *, bundle="work.westerweel.bazibo", product="unlock_all",
              env="Production", revoked=False):
    info = {"originalTransactionId": original, "transactionId": original, "bundleId": bundle,
            "productId": product, "environment": env, "type": "Non-Consumable",
            "inAppOwnershipType": "PURCHASED", "signedDate": 1767225600000}
    if revoked:
        info["revocationDate"] = 1767225600000
        info["revocationReason"] = 0
    return info


# --- a fake Google and App Store ----------------------------------------------------------


class FakeStores:
    """One `Fetch` for both stores: Google's token endpoint, purchases,
    voided purchases; Apple's transaction lookup."""

    def __init__(self, pki: ApplePKI):
        self.pki = pki
        self.purchases: dict[str, tuple[int, dict]] = {}
        self.voided: dict[str, list[dict]] = {}
        self.apple: dict[str, tuple[int, dict | None]] = {}
        self.apple_sandbox: dict[str, tuple[int, dict | None]] = {}
        self.token_status = 200
        self.voided_fail: set[str] = set()
        # package -> (status, raw body) for every Play call about that package
        self.play_package_error: dict[str, tuple[int, bytes]] = {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url))
        if url == store_verify.GOOGLE_TOKEN_URI:
            assert method == "POST" and b"assertion=" in body
            return self.token_status, json.dumps({"access_token": "ya29.test", "expires_in": 3600}).encode()
        if url.startswith(store_verify.PLAY_API):
            assert headers["Authorization"] == "Bearer ya29.test"
            path = urllib.parse.urlsplit(url).path
            package = path.split("/applications/")[1].split("/")[0]
            if package in self.play_package_error:
                return self.play_package_error[package]
            if "/voidedpurchases" in path:
                if package in self.voided_fail:
                    return 404, b"{}"
                return 200, json.dumps({"voidedPurchases": self.voided.get(package, [])}).encode()
            token = urllib.parse.unquote(path.rsplit("/tokens/", 1)[1])
            status, reply = self.purchases.get(token, (404, {}))
            return status, reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        for base, table in ((store_verify.APPLE_API, self.apple), (store_verify.APPLE_API_SANDBOX, self.apple_sandbox)):
            if url.startswith(base + "/inApps/v1/transactions/"):
                assert headers["Authorization"].startswith("Bearer ")
                tid = url.rsplit("/", 1)[1]
                status, info = table.get(tid, (404, None))
                if isinstance(info, bytes):  # a raw (error) body
                    return status, info
                body = {"signedTransactionInfo": self.pki.jws(info)} if info is not None else {}
                return status, json.dumps(body).encode()
        raise AssertionError(f"unexpected fetch {method} {url}")

    def play(self, token=TOKEN, *, state=0, order=ORDER, product=None, ptype=None, status=200):
        reply = {"kind": "androidpublisher#productPurchase", "purchaseState": state, "consumptionState": 0,
                 "acknowledgementState": 1, "purchaseTimeMillis": "1767225600000"}
        if order is not None:
            reply["orderId"] = order
        if product is not None:
            reply["productId"] = product
        if ptype is not None:
            reply["purchaseType"] = ptype
        self.purchases[token] = (status, reply)


def _service_account():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return {"type": "service_account", "client_email": "issuer@example.iam.gserviceaccount.com",
            "private_key": pem, "private_key_id": "k1", "token_uri": store_verify.GOOGLE_TOKEN_URI}


def _apple_p8():
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


@pytest.fixture
def store_env(supporter_env) -> dict:
    env = dict(supporter_env)
    env.update({
        "NETNL_BAZIBO_SIGNING_KEY": TEST_SEED_B64,
        "NETNL_BAZIBO_EXTRA_ID": EXTRA_ID,
        "NETNL_BAZIBO_DEVICE_SALT": DEVICE_SALT,
        "NETNL_BAZIBO_ACTIVATE_PER_MINUTE": "1000",
        "NETNL_BAZIBO_STORE_CLAIM": "1",
        "NETNL_BAZIBO_STORE_PER_MINUTE": "1000",
        "NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT": json.dumps(_service_account()),
        "NETNL_BAZIBO_APPLE_KEY_ID": "ABC123DEFG",
        "NETNL_BAZIBO_APPLE_ISSUER_ID": "57246542-96fe-1a63-e053-0824d011072a",
        "NETNL_BAZIBO_APPLE_PRIVATE_KEY": _apple_p8(),
    })
    return env


@pytest.fixture
def pki():
    return ApplePKI()


@pytest.fixture
def stores(pki):
    return FakeStores(pki)


def _client(env, fake_opener, clock, sender, stores, pki):
    app = create_app(load(env), opener=fake_opener, now=clock, sender=sender,
                     store_fetch=stores, apple_roots=pki.roots)
    return TestClient(app, raise_server_exceptions=False), app


@pytest.fixture
def sc(store_env, fake_opener, clock, recording_sender, stores, pki):
    return _client(store_env, fake_opener, clock, recording_sender, stores, pki)


def play_claim(client, token=TOKEN, package="work.westerweel.bazibo", product="unlock_all", **extra):
    body = {"store": "play", "package": package, "product": product, "token": token, **extra}
    return client.post(bazibo_store.CLAIM_PATH, json=body, headers={"Origin": ORIGIN, "CF-Connecting-IP": "203.0.113.9"})


def apple_claim(client, transaction="2000000123456789", bundle="work.westerweel.bazibo", product="unlock_all"):
    body = {"store": "apple", "bundle": bundle, "product": product, "transaction": transaction}
    return client.post(bazibo_store.CLAIM_PATH, json=body, headers={"Origin": "capacitor://localhost"})


def _conn(app):
    return store.connect(app.state.settings.db)


# --- switches and input ----------------------------------------------------------------------


def test_route_absent_without_the_switch(store_env, fake_opener, clock, recording_sender, stores, pki):
    env = dict(store_env)
    del env["NETNL_BAZIBO_STORE_CLAIM"]
    client, _ = _client(env, fake_opener, clock, recording_sender, stores, pki)
    assert play_claim(client).status_code in (404, 405, 501)
    assert stores.calls == []


def test_each_store_is_off_until_its_credentials_are_set(store_env, fake_opener, clock, recording_sender, stores, pki):
    env = {k: v for k, v in store_env.items() if "PLAY_SERVICE" not in k and "APPLE_" not in k}
    client, _ = _client(env, fake_opener, clock, recording_sender, stores, pki)
    assert play_claim(client).json() == {"error": "off"}
    assert apple_claim(client).status_code == 503
    assert stores.calls == []


@pytest.mark.parametrize("body", [
    {"store": "play", "package": "work.westerweel.bazibo", "product": "unlock_all"},
    {"store": "play", "package": "work.westerweel.bazibo", "product": "unlock_all", "token": "short"},
    {"store": "play", "package": "work.westerweel.bazibo", "product": "unlock_all", "token": TOKEN, "device": "x"},
    {"store": "apple", "bundle": "work.westerweel.bazibo", "product": "unlock_all", "transaction": "12ab"},
    {"store": "steam", "package": "x.y", "product": "p", "token": TOKEN},
    {"store": "play", "package": "work.westerweel.bazibo", "product": "unlock_all", "token": 5},
])
def test_strict_body(sc, stores, body):
    client, _ = sc
    r = client.post(bazibo_store.CLAIM_PATH, json=body, headers={"Origin": ORIGIN})
    assert r.status_code == 400 and r.json() == {"error": "invalid"}
    assert stores.calls == []


def test_foreign_origin_and_foreign_product_are_refused_before_any_store_call(sc, stores):
    client, _ = sc
    r = client.post(bazibo_store.CLAIM_PATH, headers={"Origin": "https://evil.example"},
                    json={"store": "play", "package": "work.westerweel.bazibo", "product": "unlock_all", "token": TOKEN})
    assert r.status_code == 403
    assert play_claim(client, package="com.other.app").json() == {"error": "product"}
    assert play_claim(client, product="coins_100").json() == {"error": "product"}
    assert stores.calls == []


# --- Google Play -----------------------------------------------------------------------------------


def test_play_purchase_gets_one_code_and_asking_again_gives_the_same(sc, stores):
    client, app = sc
    stores.play()
    r1 = play_claim(client)
    assert r1.status_code == 200
    code = r1.json()["code"]
    assert r1.json()["home"] == "bazibo"
    assert bazibo.verify(TEST_PUB, code) is not None
    # Replay, and a second purchase token for the same order: the same code.
    assert play_claim(client).json()["code"] == code
    stores.play("another-token-for-the-same-order." + "y" * 40)
    assert play_claim(client, "another-token-for-the-same-order." + "y" * 40).json()["code"] == code
    conn = _conn(app)
    rows = conn.execute("SELECT * FROM bazibo_issuance").fetchall()
    assert len(rows) == 1 and rows[0]["txn_id"] == f"play:{ORDER}" and rows[0]["state"] == "store"
    # Google's token is fetched once and cached.
    assert sum(1 for _, u in stores.calls if u == store_verify.GOOGLE_TOKEN_URI) == 1


def test_play_promo_code_without_order_id_is_keyed_on_a_token_hash(sc, stores):
    client, app = sc
    stores.play(order=None, ptype=1)
    code = play_claim(client).json()["code"]
    assert play_claim(client).json()["code"] == code
    row = _conn(app).execute("SELECT txn_id FROM bazibo_issuance").fetchone()
    assert row["txn_id"] == store_verify.play_token_key(TOKEN) and TOKEN not in row["txn_id"]


@pytest.mark.parametrize("setup,status,label", [
    (dict(state=2), 402, "not-paid"),              # pending
    (dict(ptype=0), 402, "not-paid"),              # license tester's test purchase
    (dict(ptype=2), 402, "not-paid"),              # rewarded
    (dict(product="other_product"), 400, "product"),
    (dict(status=404), 402, "not-paid"),
    (dict(status=400), 402, "not-paid"),
    (dict(status=500), 502, "store"),
    (dict(status=401), 502, "store"),              # our service account refused
])
def test_play_answers(sc, stores, setup, status, label):
    client, app = sc
    stores.play(**setup)
    r = play_claim(client)
    assert (r.status_code, r.json()) == (status, {"error": label})
    assert _conn(app).execute("SELECT COUNT(*) AS n FROM bazibo_issuance").fetchone()["n"] == 0


def test_play_test_purchases_only_with_the_switch(store_env, fake_opener, clock, recording_sender, stores, pki):
    client, _ = _client(dict(store_env, NETNL_BAZIBO_PLAY_ALLOW_TEST="1"), fake_opener, clock, recording_sender, stores, pki)
    stores.play(ptype=0)
    assert play_claim(client).status_code == 200


def test_google_token_refused_is_502(sc, stores):
    client, _ = sc
    stores.token_status = 401
    stores.play()
    assert play_claim(client).json() == {"error": "store"}


def test_refunded_play_order_revokes_its_code(sc, stores):
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.play(state=1)
    r = play_claim(client)
    assert (r.status_code, r.json()) == (410, {"error": "refunded"})
    code_id = bazibo.verify(TEST_PUB, code).code_id_hex
    assert store.bazibo_revocation(_conn(app), code_id)["reason"] == bazibo_store.REFUND_REASON
    # Even if Google later said "purchased" again, the refunded code stays refused here.
    stores.play()
    assert play_claim(client).status_code == 410
    act = client.post("/bazibo/activate", json={"code": code, "device": "ab" * 16}, headers={"Origin": ORIGIN})
    assert act.json() == {"error": "revoked"}


def test_zirabo_purchase_gets_a_code_with_home_zirabo(sc, stores):
    client, app = sc
    stores.play()
    r = play_claim(client, package="work.westerweel.zirabo", product="full_unlock")
    assert r.status_code == 200 and r.json()["home"] == "zirabo"
    code = r.json()["code"]
    # 10 in Zirabo, 3 in Bazibo.
    a = activate(client, code, 1, app="zirabo").json()
    b = activate(client, code, 2, app="bazibo").json()
    assert (a["limit"], a["home"], b["limit"], b["home"]) == (10, "zirabo", 3, "zirabo")


def test_store_hourly_cap(store_env, fake_opener, clock, recording_sender, stores, pki):
    client, _ = _client(dict(store_env, NETNL_BAZIBO_STORE_MAX_PER_HOUR="2"), fake_opener, clock, recording_sender, stores, pki)
    for n in range(3):
        stores.play(f"token-number-{n}-" + "z" * 30, order=f"GPA.0000-0000-0000-0000{n}")
    assert play_claim(client, "token-number-0-" + "z" * 30).status_code == 200
    assert play_claim(client, "token-number-1-" + "z" * 30).status_code == 200
    assert play_claim(client, "token-number-2-" + "z" * 30).json() == {"error": "rate"}
    # An order that already has its code still gets it.
    assert play_claim(client, "token-number-0-" + "z" * 30).status_code == 200


def test_per_ip_rate_limit(store_env, fake_opener, clock, recording_sender, stores, pki):
    client, _ = _client(dict(store_env, NETNL_BAZIBO_STORE_PER_MINUTE="1"), fake_opener, clock, recording_sender, stores, pki)
    stores.play()
    assert play_claim(client).status_code == 200
    assert play_claim(client).json() == {"error": "rate"}


def test_store_prefixes_never_come_from_a_web_purchase(store_env):
    from netnl import bazibo_issuance
    from decimal import Decimal

    from netnl.bmc import Decision, Delivery

    settings = load(store_env)
    delivery = Delivery(event="checkout.session.completed", live_mode=True, transaction_id=f"play:{ORDER}",
                        amount=Decimal("1"), currency="EUR", email="buyer@example.org")
    assert bazibo_issuance._process(settings, delivery, Decision.ISSUE, datetime.now(timezone.utc),
                                    lambda m: None, "x") == ("ignored", "")


# --- App Store ------------------------------------------------------------------------------------


def test_apple_purchase_gets_one_code(sc, stores):
    client, app = sc
    stores.apple["2000000123456789"] = (200, apple_txn())
    stores.apple["2000000999999999"] = (200, apple_txn())  # a restore: another transaction, same original
    code = apple_claim(client).json()["code"]
    assert bazibo.verify(TEST_PUB, code) is not None
    assert apple_claim(client, "2000000999999999").json()["code"] == code
    rows = _conn(app).execute("SELECT txn_id FROM bazibo_issuance").fetchall()
    assert [r["txn_id"] for r in rows] == ["apple:2000000123456789"]


@pytest.mark.parametrize("info,status,label", [
    (apple_txn(revoked=True), 410, "refunded"),
    (apple_txn(bundle="com.other.app"), 400, "product"),
    (apple_txn(product="other"), 400, "product"),
    (apple_txn(env="Sandbox"), 402, "not-paid"),
])
def test_apple_answers(sc, stores, info, status, label):
    client, _ = sc
    stores.apple["2000000123456789"] = (200, info)
    r = apple_claim(client)
    assert (r.status_code, r.json()) == (status, {"error": label})


def test_apple_unknown_transaction_and_sandbox_switch(store_env, fake_opener, clock, recording_sender, stores, pki):
    client, _ = _client(store_env, fake_opener, clock, recording_sender, stores, pki)
    stores.apple_sandbox["2000000123456789"] = (200, apple_txn(env="Sandbox"))
    assert apple_claim(client).json() == {"error": "not-paid"}
    assert not any(store_verify.APPLE_API_SANDBOX in u for _, u in stores.calls)
    client2, _ = _client(dict(store_env, NETNL_BAZIBO_APPLE_ALLOW_SANDBOX="1"), fake_opener, clock,
                         recording_sender, stores, pki)
    assert apple_claim(client2).status_code == 200


def test_apple_answer_not_signed_by_the_pinned_root_is_502(store_env, fake_opener, clock, recording_sender, pki):
    other = ApplePKI()
    stores = FakeStores(other)  # signs with a chain to another root
    stores.apple["2000000123456789"] = (200, apple_txn())
    client, _ = _client(store_env, fake_opener, clock, recording_sender, stores, pki)
    assert apple_claim(client).json() == {"error": "store"}


def test_apple_api_token_is_es256_for_the_bundle():
    key = store_verify.AppleKey("ABC123DEFG", "issuer-uuid", _apple_p8().encode())
    token = store_verify.apple_api_token(key, "work.westerweel.bazibo", 1767225600)
    header, claims, _ = token.split(".")
    pad = lambda v: base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))  # noqa: E731
    assert json.loads(pad(header)) == {"alg": "ES256", "kid": "ABC123DEFG", "typ": "JWT"}
    c = json.loads(pad(claims))
    assert c["aud"] == "appstoreconnect-v1" and c["bid"] == "work.westerweel.bazibo" and c["exp"] - c["iat"] <= 3600
    assert "issuer-uuid" not in repr(key) and "PRIVATE" not in repr(key)


# --- the JWS check itself -----------------------------------------------------------------------------

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_jws_good(pki):
    assert store_verify.verify_apple_jws(pki.jws({"a": 1}), roots=pki.roots, now=NOW) == {"a": 1}


@pytest.mark.parametrize("make", [
    lambda p: p.jws({"a": 1}, alg="HS256"),
    lambda p: p.jws({"a": 1}, key=ec.generate_private_key(ec.SECP256R1())),
    lambda p: ApplePKI(leaf_marker=False).jws({"a": 1}),
    lambda p: ApplePKI(inter_marker=False).jws({"a": 1}),
    lambda p: ".".join(p.jws({"a": 1}).split(".")[:1] + [base64.urlsafe_b64encode(b'{"a":2}').decode().rstrip("=")] + p.jws({"a": 1}).split(".")[2:]),
    lambda p: "not.a.jws",
    lambda p: None,
    lambda p: "x" * 20000,
])
def test_jws_bad(pki, make):
    jws = make(pki)
    roots = pki.roots
    with pytest.raises(store_verify.BadSignedData):
        store_verify.verify_apple_jws(jws, roots=roots, now=NOW)


def test_jws_from_another_chain_or_expired_leaf(pki):
    other = ApplePKI()
    with pytest.raises(store_verify.BadSignedData):
        store_verify.verify_apple_jws(other.jws({"a": 1}), roots=pki.roots, now=NOW)
    expired = ApplePKI(leaf_expired=True)
    with pytest.raises(store_verify.BadSignedData):
        store_verify.verify_apple_jws(expired.jws({"a": 1}), roots=expired.roots, now=NOW)


def test_pinned_root_is_apple_root_ca_g3():
    (der,) = store_verify.apple_roots()
    assert hashlib.sha256(der).hexdigest().upper() == (
        "63343ABFB89A6A03EBB57E9B3F5FA7BE7C4F5C756F3017B3A8C488C3653E9179"
    )


# --- App Store Server Notifications V2 ----------------------------------------------------------------


def _notify(client, pki, kind, info, bundle="work.westerweel.bazibo"):
    payload = {"notificationType": kind, "notificationUUID": "u1",
               "data": {"bundleId": bundle, "environment": "Production",
                        "signedTransactionInfo": pki.jws(info)}}
    return client.post(bazibo_store.APPLE_NOTIFY_PATH, json={"signedPayload": pki.jws(payload)})


def test_apple_refund_notification_revokes_and_reversal_lifts(sc, stores, pki):
    client, app = sc
    stores.apple["2000000123456789"] = (200, apple_txn())
    code = apple_claim(client).json()["code"]
    code_id = bazibo.verify(TEST_PUB, code).code_id_hex
    assert _notify(client, pki, "REFUND", apple_txn(revoked=True)).json() == {"status": "ok"}
    assert store.bazibo_revocation(_conn(app), code_id)["reason"] == bazibo_store.REFUND_REASON
    assert apple_claim(client).status_code == 410
    assert _notify(client, pki, "REFUND_REVERSED", apple_txn()).status_code == 200
    assert store.bazibo_revocation(_conn(app), code_id) is None


def test_refund_reversal_never_lifts_another_revocation(sc, stores, pki, clock):
    client, app = sc
    stores.apple["2000000123456789"] = (200, apple_txn())
    code_id = bazibo.verify(TEST_PUB, apple_claim(client).json()["code"]).code_id_hex
    conn = _conn(app)
    store.revoke_bazibo_code(conn, code_id, reason="manual", at=store.utcnow_iso(clock))
    _notify(client, pki, "REFUND_REVERSED", apple_txn())
    assert store.bazibo_revocation(conn, code_id)["reason"] == "manual"


def test_apple_notifications_unsigned_foreign_or_other_kinds(sc, pki):
    client, _ = sc
    other = ApplePKI()
    assert _notify(client, other, "REFUND", apple_txn()).status_code == 400
    assert client.post(bazibo_store.APPLE_NOTIFY_PATH, content=b"{}").status_code == 400
    assert _notify(client, pki, "CONSUMPTION_REQUEST", apple_txn()).json() == {"status": "ignored"}
    assert _notify(client, pki, "REFUND", apple_txn(), bundle="com.other").json() == {"status": "ignored"}
    # A refund for an order we never issued a code for: fine, nothing to do.
    assert _notify(client, pki, "REFUND", apple_txn("2000000000000001")).json() == {"status": "ok"}


# --- Google Play voided purchases (CronJob) --------------------------------------------------------------


def test_store_voided_revokes_refunded_play_orders(sc, stores, store_env):
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.play("promo-token-without-order-" + "q" * 30, order=None, ptype=1)
    promo = play_claim(client, "promo-token-without-order-" + "q" * 30).json()["code"]
    stores.voided["work.westerweel.bazibo"] = [
        {"orderId": ORDER, "purchaseToken": TOKEN},
        {"purchaseToken": "promo-token-without-order-" + "q" * 30},
        {"orderId": "GPA.not-ours"},
    ]
    out = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stdout=out, store_fetch=stores) == 0
    assert out.getvalue().strip() == "voided 3\trevoked now 2"
    conn = _conn(app)
    for c in (code, promo):
        assert store.bazibo_revocation(conn, bazibo.verify(TEST_PUB, c).code_id_hex) is not None
    # Idempotent: the next day nothing new.
    out = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stdout=out, store_fetch=stores) == 0
    assert out.getvalue().strip() == "voided 3\trevoked now 0"
    # Both packages were asked.
    assert any("work.westerweel.zirabo" in u for _, u in stores.calls)


def test_store_voided_fails_loudly_when_google_cannot_be_asked(store_env, stores):
    stores.token_status = 500
    err = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stderr=err, store_fetch=stores) == 1
    assert "could not be asked" in err.getvalue()


# --- one code, several apps: 10 at home, 3 in each other app; forget --------------------------------------


def _code(n=1):
    return bazibo.mint(bytes(range(32)), day=20784, code_id=bytes([n]) * 10)


def activate(client, code, device, *, app=None):
    body = {"code": code, "device": f"{device:032x}"}
    if app is not None:
        body["app"] = app
    return client.post("/bazibo/activate", json=body, headers={"Origin": ORIGIN})


def forget(client, code, device, *, app="bazibo", scope=None):
    body = {"code": code, "device": f"{device:032x}", "app": app}
    if scope is not None:
        body["scope"] = scope
    return client.post(bazibo_activation.FORGET_PATH, json=body, headers={"Origin": ORIGIN})


def test_a_bazibo_code_counts_10_in_bazibo_and_3_in_zirabo(sc):
    client, _ = sc
    code = _code()
    assert [activate(client, code, n).status_code for n in range(1, 12)] == [200] * 10 + [409]
    z = [activate(client, code, 100 + n, app="zirabo") for n in range(1, 5)]
    assert [r.status_code for r in z] == [200, 200, 200, 409]
    assert z[3].json() == {"error": "limit", "devices": 3, "limit": 3, "home": "bazibo"}
    assert z[0].json() == {"status": "ok", "devices": 1, "limit": 3, "home": "bazibo"}


def test_app_registry_is_config(store_env, fake_opener, clock, recording_sender, stores, pki):
    env = dict(store_env, NETNL_BAZIBO_APP_LIMITS="bazibo:10:3,zirabo:10:3,attago:10:2")
    client, _ = _client(env, fake_opener, clock, recording_sender, stores, pki)
    code = _code()
    assert [activate(client, code, n, app="attago").status_code for n in range(1, 4)] == [200, 200, 409]
    client2, _ = _client(store_env, fake_opener, clock, recording_sender, stores, pki)
    assert activate(client2, code, 9, app="attago").json() == {"error": "invalid"}


@pytest.mark.parametrize("value", ["zirabo:10:3", "bazibo:0:3", "bazibo:10:3,bazibo:10:3", "bazibo:60:3", "Bazibo:1:1"])
def test_bad_app_registry_is_refused(store_env, value):
    with pytest.raises(SettingsError):
        load(dict(store_env, NETNL_BAZIBO_APP_LIMITS=value))


def test_forget_others_frees_the_places_and_this_device_counts(sc):
    client, _ = sc
    code = _code()
    for n in range(1, 12):
        activate(client, code, n)
    assert activate(client, code, 11).status_code == 409
    r = forget(client, code, 11)
    assert r.json() == {"status": "ok", "forgotten": 10, "devices": 1, "limit": 10, "home": "bazibo"}
    assert activate(client, code, 11).status_code == 200
    # Another app's devices are not touched.
    activate(client, code, 50, app="zirabo")
    forget(client, code, 11)
    assert activate(client, code, 50, app="zirabo").json()["devices"] == 1


def test_forget_this_device(sc):
    client, _ = sc
    code = _code()
    activate(client, code, 1)
    activate(client, code, 2)
    assert forget(client, code, 1, scope="this").json() == {
        "status": "ok", "forgotten": 1, "devices": 1, "limit": 10, "home": "bazibo"}
    r = forget(client, code, 1, scope="this")
    assert r.status_code == 404 and r.json()["error"] == "unknown"
    assert forget(client, code, 2, app="zirabo", scope="this").status_code == 404


def test_coming_back_after_forget_counts_towards_the_auto_revoke(store_env, fake_opener, clock, recording_sender, stores, pki):
    env = dict(store_env, NETNL_BAZIBO_AUTO_REVOKE_AT="12")
    client, app = _client(env, fake_opener, clock, recording_sender, stores, pki)
    code = _code()
    for n in range(1, 11):
        assert activate(client, code, n).status_code == 200
    # Two devices take turns forgetting each other: every return is one more activation.
    assert forget(client, code, 11).status_code == 200            # 11th activation
    # 12th: back after being forgotten, and that crosses the cap.
    assert activate(client, code, 1).json() == {"error": "revoked"}
    assert activate(client, code, 11).json() == {"error": "revoked"}
    conn = _conn(app)
    assert store.total_activations(conn, bazibo.verify(TEST_PUB, code).code_id_hex) == 12


def test_forget_input_and_revoked(sc, clock):
    client, app = sc
    code = _code()
    bad = client.post(bazibo_activation.FORGET_PATH, headers={"Origin": ORIGIN},
                      json={"code": code, "device": "00" * 16, "app": "bazibo", "scope": "all"})
    assert bad.status_code == 400
    assert forget(client, code[:-2] + "AA", 1).status_code == 400
    assert forget(client, code, 1, app="nines").status_code == 400
    store.revoke_bazibo_code(_conn(app), bazibo.verify(TEST_PUB, code).code_id_hex, reason="manual",
                             at=store.utcnow_iso(clock))
    assert forget(client, code, 1).json() == {"error": "revoked"}


def test_old_device_rows_migrate_in_place(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    raw = sqlite3.connect(path)
    raw.executescript("""
        CREATE TABLE bazibo_device (id INTEGER PRIMARY KEY, code_id TEXT NOT NULL, device_hash TEXT NOT NULL,
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, UNIQUE (code_id, device_hash));
        INSERT INTO bazibo_device (code_id, device_hash, first_seen, last_seen) VALUES ('aa', 'h', '2026-01-01', '2026-01-01');
    """)
    raw.commit()
    raw.close()
    conn = store.connect(path)
    store.migrate(conn)
    store.migrate(conn)  # idempotent
    row = conn.execute("SELECT app, forgotten_on, activations FROM bazibo_device").fetchone()
    assert (row["app"], row["forgotten_on"], row["activations"]) == ("bazibo", None, 1)
    assert "home" in {r["name"] for r in conn.execute("PRAGMA table_info(bazibo_issuance)")}


def test_admin_show_prints_per_app_counts(sc, store_env):
    client, _ = sc
    code = _code()
    activate(client, code, 1)
    activate(client, code, 2, app="zirabo")
    out = io.StringIO()
    code_id = bazibo.verify(TEST_PUB, code).code_id_hex
    assert admin.main(["bazibo", "show", code_id], env=store_env, stdout=out) == 0
    assert "home bazibo\tbazibo 1/10\tzirabo 1/3\tactivations 2\tauto-revoke at 50" in out.getvalue()


# --- privacy ----------------------------------------------------------------------------------------------


def test_no_purchase_token_or_key_in_logs_or_db(sc, stores, caplog, store_env):
    caplog.set_level(logging.DEBUG)
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.apple["2000000123456789"] = (200, apple_txn())
    apple_claim(client)
    c = _conn(app)
    dump = "\n".join(c.iterdump())
    for secret in (TOKEN, code, "ya29.test"):
        assert secret not in caplog.text
        assert secret not in dump
    settings = load(store_env)
    text = repr(settings)
    assert "PRIVATE KEY" not in text and "issuer@example" not in text


# --- the wording ------------------------------------------------------------------------------------------


def test_all_apps_lines_in_five_languages():
    lines = dict(mail_mod.all_apps_lines((("bazibo", 10, 3), ("zirabo", 10, 3))))
    assert lines["nl"] == ("Werkt op 10 apparaten in Bazibo. In onze andere apps "
                           "op 3 apparaten per app. Zijn alle apparaten al in gebruik? Mail naar hallo@bazibo.nl, "
                           "dan helpen we je. "
                           "Deze code werkt in meerdere apps van ons. Zie welke: westerweel.work/code/")
    assert lines["en"].startswith("Works on 10 devices in Bazibo.")
    assert lines["en"].endswith("This code works in several of our apps. See which ones: westerweel.work/en/code/")
    assert set(lines) == {"nl", "en", "de", "fr", "es"}
    for lang in ("de", "fr", "es"):
        assert lines[lang].endswith("westerweel.work/en/code/"), lang
    # Mark, 24 Dec 2026: "Niet 1 app noemen": only the code's home app, never another app as an example
    for lang, text in lines.items():
        for other in ("Cortibo", "Zirabo", "Nines", "Attago"):
            assert other not in text, (lang, other)
    # Forgetting devices is off for players (24 Dec 2026): no line promises it, each says where to get help
    for lang, text in lines.items():
        for promise in ("weghalen", "remove old devices", "entfernen", "retirer", "quitar"):
            assert promise not in text, (lang, promise)
        assert "hallo@bazibo.nl" in text, lang
    mirror = dict(mail_mod.all_apps_lines((("bazibo", 10, 3), ("zirabo", 10, 3)), home="zirabo"))
    assert mirror["nl"].startswith("Werkt op 10 apparaten in Cortibo. In onze andere apps op 3")
    assert "Bazibo" not in mirror["nl"]
    assert mail_mod.all_apps_lines((("nines", 5, 5),), home="nines") == []


def test_mail_carries_the_lines_only_with_the_switch():
    kw = dict(to="b@example.org", code=_code(), link="https://bazibo.nl/#unlock=x",
              link_pages="https://mwest2020.github.io/bazibo/#unlock=x", device_limit=10)
    before = mail_mod.build_bazibo_mail(**kw)
    for word in ("Zirabo", "Cortibo", "westerweel.work/code"):
        assert word not in before.body and word not in before.html, word
    lines = mail_mod.all_apps_lines((("bazibo", 10, 3), ("zirabo", 10, 3)))
    after = mail_mod.build_bazibo_mail(**kw, apps=lines)
    for _, text in lines:
        assert text in after.body
    assert 'lang="de"' in after.html and "Sind schon alle Geräte belegt? Schreib uns an hallo@bazibo.nl" in after.html
    assert "weghalen" not in after.body and "weghalen" not in after.html
    assert "westerweel.work/code/" in after.html and "westerweel.work/en/code/" in after.body


def test_settings_switch_for_the_mail_lines(store_env):
    assert load(store_env).bazibo.mail_all_apps is False
    assert load(dict(store_env, NETNL_BAZIBO_MAIL_ALL_APPS="1")).bazibo.mail_all_apps is True
    with pytest.raises(SettingsError):
        load(dict(store_env, NETNL_BAZIBO_MAIL_ALL_APPS="yes"))


def test_store_voided_sweeps_the_other_packages_when_one_fails(sc, stores, store_env):
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.voided["work.westerweel.bazibo"] = [{"orderId": ORDER}]
    stores.voided_fail.add("work.westerweel.zirabo")
    err = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stderr=err, store_fetch=stores) == 1
    assert "work.westerweel.zirabo" in err.getvalue()
    assert store.bazibo_revocation(_conn(app), bazibo.verify(TEST_PUB, code).code_id_hex) is not None


def test_store_voided_is_a_quiet_no_op_without_the_play_key(store_env, stores):
    env = {k: v for k, v in store_env.items() if k != "NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT"}
    out = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=env, stdout=out, store_fetch=stores) == 0
    assert out.getvalue().startswith("skipped") and stores.calls == []


# --- review round 1 (agy) -----------------------------------------------------------------------------------


def test_one_device_id_is_a_different_device_in_every_app(sc):
    # A device first seen in Bazibo cannot ride its Bazibo place into Zirabo's 3.
    client, _ = sc
    code = _code()
    for n in range(1, 11):
        assert activate(client, code, n).status_code == 200
    z = [activate(client, code, n, app="zirabo").status_code for n in range(1, 11)]
    assert z == [200, 200, 200] + [409] * 7
    # Forgetting "others" in Zirabo touches only Zirabo's devices.
    r = forget(client, code, 1, app="zirabo")
    assert r.json()["forgotten"] == 9 and r.json()["limit"] == 3
    assert activate(client, code, 10).json()["devices"] == 10


def test_a_returning_device_joins_the_end_of_the_queue(store_env, fake_opener, clock, recording_sender, stores, pki):
    env = dict(store_env, NETNL_BAZIBO_APP_LIMITS="bazibo:3:2,zirabo:3:2")
    client, _ = _client(env, fake_opener, clock, recording_sender, stores, pki)
    code = _code()
    for n in (1, 2, 3):
        assert activate(client, code, n).status_code == 200
    assert forget(client, code, 1, scope="this").status_code == 200
    assert activate(client, code, 4).status_code == 200      # takes the freed place
    assert activate(client, code, 1).status_code == 409      # back, but behind device 4
    assert activate(client, code, 4).status_code == 200      # 4 keeps its place


def test_unacknowledged_play_purchase_gets_no_code_yet(sc, stores):
    client, _ = sc
    stores.play()
    token, reply = stores.purchases[TOKEN][0], dict(stores.purchases[TOKEN][1], acknowledgementState=0)
    stores.purchases[TOKEN] = (token, reply)
    assert play_claim(client).json() == {"error": "not-paid"}


def test_family_shared_transaction_gets_no_code_of_its_own(sc, stores):
    client, _ = sc
    stores.apple["2000000123456789"] = (200, dict(apple_txn(), inAppOwnershipType="FAMILY_SHARED"))
    assert apple_claim(client).json() == {"error": "not-paid"}


def test_refund_notification_before_the_claim_blocks_the_claim(sc, stores, pki):
    client, app = sc
    # Apple's notification wins the race against a claim that already passed its check.
    assert _notify(client, pki, "REFUND", apple_txn(revoked=True)).json() == {"status": "ok"}
    stores.apple["2000000123456789"] = (200, apple_txn())   # the API still said "paid"
    assert apple_claim(client).json() == {"error": "refunded"}
    # Reversed: the order may claim.
    _notify(client, pki, "REFUND_REVERSED", apple_txn())
    assert apple_claim(client).status_code == 200


def test_voided_start_time_stays_inside_googles_30_days(sc, stores, store_env, clock):
    admin.main(["bazibo", "store-voided"], env=store_env, stdout=io.StringIO(), store_fetch=stores)
    starts = [int(urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["startTime"][0])
              for _, u in stores.calls if "voidedpurchases" in u]
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    assert starts and all(now_ms - s < 29.5 * 86400 * 1000 for s in starts)


def test_apple_notifications_are_rate_limited(sc, pki):
    client, _ = sc
    codes = [client.post(bazibo_store.APPLE_NOTIFY_PATH, content=b"{}").status_code for _ in range(61)]
    assert codes[:60] == [400] * 60 and codes[60] == 429


# --- "we cannot ask the store" is 502 store, never 402 not-paid (17 Dec 2026) ----------------------


def google_error(code, reason=None, message="x", status=None):
    err = {"code": code, "message": message}
    if reason:
        err["errors"] = [{"message": message, "domain": "global", "reason": reason}]
    if status:
        err["status"] = status
    return json.dumps({"error": err}).encode()


APP_NOT_FOUND = google_error(404, "applicationNotFound", "No application was found for the given package name.")


@pytest.mark.parametrize("status,body,want", [
    # About our access to the app or Google itself: 502 store.
    (404, APP_NOT_FOUND, (502, "store")),
    (401, google_error(401, "permissionDenied", "The current user has insufficient permissions"), (502, "store")),
    (403, google_error(403, "projectNotLinked"), (502, "store")),
    (403, google_error(403, "forbidden"), (502, "store")),
    (403, b"", (502, "store")),
    (400, google_error(400, None, status="PERMISSION_DENIED"), (502, "store")),
    (403, google_error(403, "userRateLimitExceeded"), (502, "store")),
    (429, google_error(429, "rateLimitExceeded"), (502, "store")),
    (503, b"", (502, "store")),
    (404, google_error(404, "productNotFound"), (502, "store")),   # our config, not the buyer's token
    # About the purchase token: 402 not-paid.
    (400, google_error(400, "invalid", "Invalid Value"), (402, "not-paid")),
    (404, google_error(404, "notFound", "The purchase token was not found."), (402, "not-paid")),
    (410, google_error(410, "purchaseTokenNoLongerValid"), (402, "not-paid")),
    (404, b"{}", (402, "not-paid")),
    (400, b"not json", (402, "not-paid")),
    (400, b"[]", (402, "not-paid")),
    (400, b"null", (402, "not-paid")),
    (400, b'{"error": "invalid_grant"}', (402, "not-paid")),
    # google.rpc.ErrorInfo in error.details, and the newer status field.
    (403, json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED",
                                "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                             "reason": "SERVICE_DISABLED"}]}}).encode(), (502, "store")),
    (403, json.dumps({"error": {"code": 403, "status": "RESOURCE_EXHAUSTED",
                                "details": [{"reason": "QUOTA_EXCEEDED"}]}}).encode(), (502, "store")),
])
def test_play_errors_about_us_are_store_and_about_the_token_not_paid(sc, stores, status, body, want):
    client, app = sc
    stores.purchases[TOKEN] = (status, body)
    r = play_claim(client)
    assert (r.status_code, r.json()) == (want[0], {"error": want[1]})
    assert _conn(app).execute("SELECT COUNT(*) AS n FROM bazibo_issuance").fetchone()["n"] == 0


def test_play_app_without_access_is_502_while_the_other_app_still_answers(sc, stores):
    client, _ = sc
    stores.play_package_error["work.westerweel.zirabo"] = (404, APP_NOT_FOUND)
    r = play_claim(client, "bogus-token-" + "z" * 40, package="work.westerweel.zirabo", product="full_unlock")
    assert (r.status_code, r.json()) == (502, {"error": "store"})
    r = play_claim(client, "bogus-token-" + "b" * 40)
    assert (r.status_code, r.json()) == (402, {"error": "not-paid"})


def test_play_check_raises_no_access_naming_the_package():
    def fetch(method, url, headers, body):
        if url == store_verify.GOOGLE_TOKEN_URI:
            return 200, json.dumps({"access_token": "ya29.test", "expires_in": 3600}).encode()
        return 404, APP_NOT_FOUND
    auth = store_verify.GoogleAuth(_service_account(), fetch)
    with pytest.raises(store_verify.StoreNoAccess) as exc:
        store_verify.play_check(auth, fetch, package="work.westerweel.zirabo", product="unlock_all",
                                purchase_token=TOKEN)
    assert exc.value.package == "work.westerweel.zirabo" and "applicationNotFound" in str(exc.value)
    assert TOKEN not in str(exc.value)


def apple_error(code):
    return json.dumps({"errorCode": code, "errorMessage": "x"}).encode()


@pytest.mark.parametrize("status,body,want", [
    (401, b"", (502, "store")),                          # our key refused
    (403, b"", (502, "store")),
    (404, apple_error(4040003), (502, "store")),         # AppNotFoundError
    (404, apple_error(4040001), (502, "store")),         # AccountNotFoundError
    (404, apple_error(4040004), (502, "store")),         # AppNotFoundRetryableError: later
    (400, apple_error(4000002), (502, "store")),         # InvalidAppIdentifierError
    (429, apple_error(4290000), (502, "store")),
    (500, b"", (502, "store")),
    (404, apple_error(4040010), (402, "not-paid")),      # TransactionIdNotFoundError
    (404, apple_error(4040005), (402, "not-paid")),      # OriginalTransactionIdNotFoundError
    (404, b"", (402, "not-paid")),
    (400, apple_error(4000006), (402, "not-paid")),      # InvalidTransactionIdError
    (400, apple_error(4000008), (402, "not-paid")),      # InvalidOriginalTransactionIdError
    (400, apple_error(4000000), (502, "store")),         # GeneralBadRequestError: not about the id
])
def test_apple_errors_about_us_are_store_and_about_the_transaction_not_paid(sc, stores, status, body, want):
    client, _ = sc
    stores.apple["2000000123456789"] = (status, body)
    r = apple_claim(client)
    assert (r.status_code, r.json()) == (want[0], {"error": want[1]})


def test_apple_app_unknown_in_production_still_tries_the_sandbox(store_env, fake_opener, clock, recording_sender, stores, pki):
    client, _ = _client(dict(store_env, NETNL_BAZIBO_APPLE_ALLOW_SANDBOX="1"), fake_opener, clock,
                        recording_sender, stores, pki)
    stores.apple["2000000123456789"] = (404, apple_error(4040003))
    stores.apple_sandbox["2000000123456789"] = (200, apple_txn(env="Sandbox"))
    assert apple_claim(client).status_code == 200
    # Neither environment knows the app: still "we cannot ask".
    stores.apple["2000000999999999"] = (404, apple_error(4040003))
    stores.apple_sandbox["2000000999999999"] = (404, apple_error(4040003))
    assert apple_claim(client, "2000000999999999").json() == {"error": "store"}
    # Production knows the app but not the id, the sandbox does not know the app: not paid.
    stores.apple["2000000888888888"] = (404, apple_error(4040010))
    stores.apple_sandbox["2000000888888888"] = (404, apple_error(4040003))
    assert apple_claim(client, "2000000888888888").json() == {"error": "not-paid"}


@pytest.mark.parametrize("body", [
    (404, APP_NOT_FOUND),
    (401, google_error(401, "permissionDenied", "The current user has insufficient permissions")),
    (403, google_error(403, "projectNotLinked")),
])
def test_store_voided_warns_and_exits_0_for_a_package_without_access(sc, stores, store_env, body):
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.voided["work.westerweel.bazibo"] = [{"orderId": ORDER}]
    stores.play_package_error["work.westerweel.zirabo"] = body
    out, err = io.StringIO(), io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stdout=out, stderr=err, store_fetch=stores) == 0
    assert out.getvalue().strip() == "voided 1\trevoked now 1"
    warning = err.getvalue()
    assert warning.startswith("warning: no Play access for work.westerweel.zirabo")
    assert "grant the service account access" in warning and "error" not in warning
    assert store.bazibo_revocation(_conn(app), bazibo.verify(TEST_PUB, code).code_id_hex) is not None


@pytest.mark.parametrize("body", [
    (500, b""),
    (403, google_error(403, "userRateLimitExceeded")),
    (400, google_error(400, "invalid", "Invalid Value")),
])
def test_store_voided_still_fails_on_a_real_failure_of_a_reachable_package(sc, stores, store_env, body):
    stores.voided["work.westerweel.bazibo"] = []
    stores.play_package_error["work.westerweel.zirabo"] = body
    err = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stderr=err, store_fetch=stores) == 1
    assert "could not be asked" in err.getvalue() and "work.westerweel.zirabo" in err.getvalue()


def test_store_voided_fails_when_no_package_can_be_reached(sc, stores, store_env):
    for package in ("work.westerweel.bazibo", "work.westerweel.zirabo"):
        stores.play_package_error[package] = (401, google_error(401, "permissionDenied"))
    err = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=store_env, stderr=err, store_fetch=stores) == 1
    assert "no package could be reached" in err.getvalue()


def _token_fetch(play):
    def fetch(method, url, headers, body):
        if url == store_verify.GOOGLE_TOKEN_URI:
            return 200, json.dumps({"access_token": "ya29.test", "expires_in": 3600}).encode()
        return play(url)
    return fetch


def test_apple_check_raises_no_access_naming_the_bundle(pki):
    key = store_verify.AppleKey("ABC123DEFG", "issuer", _apple_p8().encode())
    def fetch(method, url, headers, body):
        return 404, apple_error(4040003)
    with pytest.raises(store_verify.StoreNoAccess) as exc:
        store_verify.apple_check(key, fetch, bundle="work.westerweel.zirabo", product="full_unlock",
                                 transaction_id="2000000123456789", roots=pki.roots, now=NOW)
    assert exc.value.package == "work.westerweel.zirabo" and "4040003" in str(exc.value)
    assert "2000000123456789" not in str(exc.value)


def test_voided_quota_or_status_errors_are_not_no_access():
    for body in (
        json.dumps({"error": {"code": 403, "details": [{"reason": "QUOTA_EXCEEDED"}]}}).encode(),
        json.dumps({"error": {"code": 403, "status": "RESOURCE_EXHAUSTED"}}).encode(),
    ):
        fetch = _token_fetch(lambda url, body=body: (403, body))
        auth = store_verify.GoogleAuth(_service_account(), fetch)
        with pytest.raises(store_verify.StoreUnavailable) as exc:
            store_verify.play_voided(auth, fetch, package="work.westerweel.bazibo", start_ms=0)
        assert not isinstance(exc.value, store_verify.StoreNoAccess)


def test_voided_permission_error_on_a_later_page_is_a_failure_not_no_access():
    def play(url):
        if "token=next" in url:
            return 401, google_error(401, "permissionDenied")
        return 200, json.dumps({"voidedPurchases": [{"orderId": "GPA.1"}],
                                "tokenPagination": {"nextPageToken": "next"}}).encode()
    fetch = _token_fetch(play)
    auth = store_verify.GoogleAuth(_service_account(), fetch)
    with pytest.raises(store_verify.StoreUnavailable) as exc:
        store_verify.play_voided(auth, fetch, package="work.westerweel.bazibo", start_ms=0)
    assert not isinstance(exc.value, store_verify.StoreNoAccess) and "permissionDenied" in str(exc.value)


def test_store_voided_no_access_plus_a_real_failure_exits_1_and_sweeps_the_rest(sc, stores, store_env):
    client, app = sc
    stores.play()
    code = play_claim(client).json()["code"]
    stores.voided["work.westerweel.bazibo"] = [{"orderId": ORDER}]
    stores.play_package_error["work.westerweel.zirabo"] = (404, APP_NOT_FOUND)
    stores.play_package_error["work.westerweel.third"] = (500, b"")
    env = dict(store_env, NETNL_BAZIBO_PLAY_PRODUCTS=(
        "work.westerweel.bazibo:unlock_all:bazibo,work.westerweel.zirabo:full_unlock:zirabo,"
        "work.westerweel.third:full_unlock:zirabo"))
    err = io.StringIO()
    assert admin.main(["bazibo", "store-voided"], env=env, stderr=err, store_fetch=stores) == 1
    assert "work.westerweel.third" in err.getvalue()
    assert store.bazibo_revocation(_conn(app), bazibo.verify(TEST_PUB, code).code_id_hex) is not None
