"""`netnl-admin-serve` (`netnl.admin_server`): the operator's mint and
revoke over HTTP, for when no host with a kubeconfig is at hand (Mark,
14 Dec 2026). Token by SHA-256 only, off without it, capped, idempotent
by `ref`, the normal issuance record, and never a code in a log line.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from netnl import admin_server, api, bazibo, store
from netnl.settings import load

from conftest import post_webhook
from test_netnl_bazibo import TEST_PUB, bazibo_env, bz_app, bz_client, bz_conn, extra_payload  # noqa: F401

TOKEN = "a" * 64
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class Mono:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def admin_env(bazibo_env):
    env = dict(bazibo_env)
    env[admin_server.TOKEN_HASH_ENV] = TOKEN_HASH
    return env


def _client(env, clock=None, mono=None):
    app = admin_server.create_admin_app(
        load(env), env, now=clock, monotonic=mono or Mono()
    )
    return TestClient(app)


@pytest.fixture
def client(admin_env, clock):
    return _client(admin_env, clock)


@pytest.fixture
def conn(admin_env):
    c = store.connect(load(admin_env).db)
    store.migrate(c)
    yield c
    c.close()


def test_mint_writes_the_normal_issuance_record_and_a_valid_code(client, conn):
    r = client.post("/bazibo/admin/mint", headers=AUTH)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    verified = bazibo.verify(TEST_PUB, body["code"])
    assert verified is not None and verified.code_id_hex == body["code_id"]
    assert body["links"] == list(bazibo.links(body["code"]))
    assert body["replayed"] is False
    row = store.find_bazibo_issuance(conn, f"admin-{body['code_id']}")
    assert row["code_id"] == body["code_id"] and row["state"] == store.SUPPORTER_DELIVERED
    audit = [r["detail"] for r in conn.execute("SELECT detail FROM audit WHERE event = 'bazibo-admin-mint'")]
    assert audit == [f"code_id={body['code_id']}"]
    # The code is stored nowhere.
    dump = "\n".join(conn.iterdump())
    assert body["code"] not in dump


def test_ref_makes_a_mint_idempotent(client, conn, clock):
    first = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "app-review-1.19.2"}).json()
    clock.advance(3 * 86400)  # another day: the re-derived code keeps its issued day
    again = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "app-review-1.19.2"}).json()
    assert again["code"] == first["code"] and again["code_id"] == first["code_id"]
    assert again["replayed"] is True
    assert conn.execute("SELECT COUNT(*) FROM bazibo_issuance").fetchone()[0] == 1
    other = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "teacher-1"}).json()
    assert other["code_id"] != first["code_id"]


@pytest.mark.parametrize("body", [
    {"ref": "Has Spaces"}, {"ref": "UPPER"}, {"ref": ""}, {"ref": 5}, {"ref": "x" * 65},
    {"ref": "ok", "mail": "a@b.c"}, [1, 2], {"ref": "pilot-1\n"},
])
def test_bad_bodies_are_refused_and_mint_nothing(client, conn, body):
    r = client.post("/bazibo/admin/mint", headers=AUTH, json=body)
    assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM bazibo_issuance").fetchone()[0] == 0


def test_not_json_and_oversized(client):
    assert client.post("/bazibo/admin/mint", headers=AUTH, content=b"{nope").status_code == 400
    big = b'{"ref": "' + b"a" * 2000 + b'"}'
    assert client.post("/bazibo/admin/mint", headers=AUTH, content=big).status_code == 413
    deep = b"[" * 100000 + b"]" * 100000
    assert client.post("/bazibo/admin/mint", headers=AUTH, content=deep).status_code == 413


def test_a_ref_can_never_replay_a_plain_mint(client, conn):
    plain = client.post("/bazibo/admin/mint", headers=AUTH).json()
    other = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": plain["code_id"]}).json()
    assert other["replayed"] is False and other["code"] != plain["code"]
    txns = sorted(r[0] for r in conn.execute("SELECT txn_id FROM bazibo_issuance"))
    assert txns == sorted([f"admin-{plain['code_id']}", f"admin-ref-{plain['code_id']}"])


def test_a_ref_row_without_a_code_id_is_refused_not_a_crash(client, conn, clock):
    at = store.utcnow_iso(clock)
    store.insert_bazibo_issuance(conn, txn_id="admin-ref-broken", code_id="", state="undeliverable",
                                 attempts=0, created_at=at, updated_at=at)
    assert client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "broken"}).status_code == 409


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong"},
    {"Authorization": f"Basic {TOKEN}"}, {"Authorization": TOKEN},
    {"Authorization": f"Bearer {TOKEN_HASH}"},  # the published hash is not the token
])
def test_wrong_or_missing_token_is_401(client, conn, headers):
    r = client.post("/bazibo/admin/mint", headers=headers)
    assert r.status_code == 401 and r.json() == {"error": "unauthorized"}
    assert conn.execute("SELECT COUNT(*) FROM bazibo_issuance").fetchone()[0] == 0


def test_failed_auth_is_capped_per_minute_even_for_the_right_token(admin_env, clock):
    mono = Mono()
    client = _client(admin_env, clock, mono)
    for _ in range(admin_server.DEFAULT_AUTH_FAILURES_PER_MINUTE):
        assert client.post("/bazibo/admin/mint", headers={"Authorization": "Bearer x"}).status_code == 401
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 429
    mono.t += 61
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 200


def test_failure_window_slides(admin_env, clock):
    """A valid request does not anchor the window, and no burst of twice the
    limit fits across a minute boundary."""
    mono = Mono()
    client = _client(admin_env, clock, mono)
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 200
    mono.t += 59
    for _ in range(admin_server.DEFAULT_AUTH_FAILURES_PER_MINUTE):
        client.post("/bazibo/admin/mint", headers={"Authorization": "Bearer x"})
    mono.t += 2  # 61 s after the valid request, 2 s after the failures
    assert client.post("/bazibo/admin/mint", headers={"Authorization": "Bearer x"}).status_code == 429
    mono.t += 59
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 200


@pytest.mark.parametrize("value", [None, "", "not-hex", "A" * 63, TOKEN_HASH + "0"])
def test_without_a_valid_hash_the_routes_are_off_but_the_server_runs(bazibo_env, clock, value):
    env = dict(bazibo_env)
    if value is not None:
        env[admin_server.TOKEN_HASH_ENV] = value
    client = _client(env, clock)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 503
    assert client.post("/bazibo/admin/revoke", headers=AUTH, json={"code_id": "0" * 20}).status_code == 503


def test_uppercase_hash_is_accepted(bazibo_env, clock):
    env = dict(bazibo_env, **{admin_server.TOKEN_HASH_ENV: TOKEN_HASH.upper()})
    assert _client(env, clock).post("/bazibo/admin/mint", headers=AUTH).status_code == 200


def test_without_the_signing_key_the_routes_are_off(settings_env, clock):
    env = dict(settings_env, **{admin_server.TOKEN_HASH_ENV: TOKEN_HASH})
    assert _client(env, clock).post("/bazibo/admin/mint", headers=AUTH).status_code == 503


def test_hourly_and_daily_caps_count_from_the_database(admin_env, clock, conn):
    env = dict(admin_env, **{admin_server.PER_HOUR_ENV: "2", admin_server.PER_DAY_ENV: "3"})
    client = _client(env, clock)
    first = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "kept"}).json()
    assert [client.post("/bazibo/admin/mint", headers=AUTH).status_code for _ in range(2)] == [200, 429]
    # A replay of an existing ref is not a new code and passes the cap.
    again = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "kept"}).json()
    assert again["replayed"] is True and again["code"] == first["code"]
    # A restart does not reset the cap.
    assert _client(env, clock).post("/bazibo/admin/mint", headers=AUTH).status_code == 429
    clock.advance(3601)
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 200
    clock.advance(3601)
    assert client.post("/bazibo/admin/mint", headers=AUTH).json() == {"error": "cap"}  # 3 in a day
    clock.advance(86400)
    assert client.post("/bazibo/admin/mint", headers=AUTH).status_code == 200


def test_cap_ignores_codes_from_other_paths(admin_env, clock, conn):
    env = dict(admin_env, **{admin_server.PER_HOUR_ENV: "1"})
    at = store.utcnow_iso(clock)
    store.insert_bazibo_issuance(conn, txn_id="pi_x", code_id="1" * 20, state="delivered",
                                 attempts=1, created_at=at, updated_at=at)
    store.insert_bazibo_issuance(conn, txn_id="manual-" + "2" * 20, code_id="2" * 20,
                                 state="delivered", attempts=1, created_at=at, updated_at=at)
    assert _client(env, clock).post("/bazibo/admin/mint", headers=AUTH).status_code == 200


@pytest.mark.parametrize("bad", [
    {admin_server.PER_HOUR_ENV: "0"}, {admin_server.PER_DAY_ENV: "x"},
    {"NETNL_ADMIN_PORT": "x"}, {"NETNL_ADMIN_PORT": "70000"}, {"NETNL_ADMIN_PORT": "0"},
])
def test_bad_settings_refuse_to_start(admin_env, bad):
    assert admin_server.main(env=dict(admin_env, **bad), run=lambda app: None) == 1


def test_admin_mints_never_count_toward_the_buyers_cap(client, conn, clock):
    for _ in range(3):
        client.post("/bazibo/admin/mint", headers=AUTH)
    client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "r1"})
    cutoff = store.utcnow_iso(lambda: clock() - timedelta(hours=1))
    assert store.count_bazibo_issuances_since(conn, cutoff) == 0
    at = store.utcnow_iso(clock)
    store.insert_bazibo_issuance(conn, txn_id="cs_live_1", code_id="3" * 20, state="delivered",
                                 attempts=1, created_at=at, updated_at=at)
    assert store.count_bazibo_issuances_since(conn, cutoff) == 1


def test_main_builds_the_app(admin_env):
    seen = []
    assert admin_server.main(env=admin_env, run=seen.append) == 0
    assert seen and seen[0].routes


def test_revoke(client, conn):
    code_id = client.post("/bazibo/admin/mint", headers=AUTH).json()["code_id"]
    r = client.post("/bazibo/admin/revoke", headers=AUTH, json={"code_id": code_id})
    assert r.status_code == 200 and r.json() == {"code_id": code_id, "revoked": True}
    assert store.bazibo_revocation(conn, code_id)["reason"] == "manual"
    assert client.post("/bazibo/admin/revoke", headers=AUTH, json={"code_id": code_id}).status_code == 409
    for body in ({}, {"code_id": "xyz"}, {"code_id": code_id, "x": 1}, {"code_id": "0" * 20 + "\n"}):
        assert client.post("/bazibo/admin/revoke", headers=AUTH, json=body).status_code == 400
    assert client.post("/bazibo/admin/revoke", json={"code_id": code_id}).status_code == 401
    audit = [r["detail"] for r in conn.execute("SELECT detail FROM audit WHERE event = 'bazibo-revoke'")]
    assert audit == [f"code_id={code_id}"]


def test_logs_carry_the_code_id_never_the_code_or_token(client, caplog):
    with caplog.at_level(logging.DEBUG):
        body = client.post("/bazibo/admin/mint", headers=AUTH, json={"ref": "log-check"}).json()
        client.post("/bazibo/admin/mint", headers={"Authorization": "Bearer nope"})
    text = caplog.text
    assert f"code_id={body['code_id']}" in text
    assert body["code"] not in text and TOKEN not in text
    assert body["code"].split(".")[2] not in text


def test_the_public_facade_has_no_admin_route(bazibo_env, fake_opener, clock):
    app = api.create_app(load(dict(bazibo_env, **{admin_server.TOKEN_HASH_ENV: TOKEN_HASH})),
                         opener=fake_opener, now=clock)
    r = TestClient(app).post("/bazibo/admin/mint", headers=AUTH)
    # The facade answers unknown paths in its own v2 error shape (501).
    assert r.status_code in (404, 405, 501) and "code" not in r.json()


def test_a_webhook_cannot_use_the_reserved_admin_prefix(bz_client, bz_conn, recording_sender):
    """A (signed) BMC delivery whose transaction id starts with `admin-` would
    escape the buyers' cap and eat the operator's caps: ignored, nothing
    written, nothing mailed."""
    for txn in ("admin-1", "admin-ref-pilot"):
        resp = post_webhook(bz_client, extra_payload(txn=txn))
        assert resp.status_code == 200 and resp.json() == {"status": "ignored"}
    assert bz_conn.execute("SELECT COUNT(*) FROM bazibo_issuance").fetchone()[0] == 0
    assert bz_conn.execute("SELECT COUNT(*) FROM bazibo_watch").fetchone()[0] == 0
    assert recording_sender.sent == []


def test_the_cli_cannot_use_the_reserved_admin_prefix(bazibo_env, recording_sender):
    import io

    from netnl import admin

    err = io.StringIO()
    rc = admin.main(["bazibo", "mint", "--mail", "buyer@example.org", "--ref", "admin-ref-x"],
                    stdout=io.StringIO(), stderr=err, env=bazibo_env)
    assert rc == 1 and "ignored" in err.getvalue()


def test_count_admin_refuses_an_empty_prefix(conn):
    with pytest.raises(ValueError):
        store.count_admin_bazibo_issuances_since(conn, "", "2026-01-01T00:00:00+00:00")
