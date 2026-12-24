"""Device retention (COPPA 16 CFR 312.10; Mark, 24 Dec 2026): a Bazibo or
Nines device row with no activity for 24 months is deleted by `netnl-admin
prune`. The purchase, any revocation and the count toward auto-revoke stay
as they were; a purged device that comes back never moves its code toward
auto-revoke.
"""

from __future__ import annotations

import io
from datetime import date, datetime, timezone

import pytest

from netnl import admin, bazibo_activation, retention, store
from netnl.settings import load

from test_netnl_bazibo import _device, _reset_rate_limit, bazibo_env  # noqa: F401

TODAY = date(2026, 12, 24)
NOW = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "netnl.sqlite3")
    store.migrate(c)
    yield c
    c.close()


def _add(conn, product, code_id, n, last_seen, forgotten_on=None, activations=1, app=None):
    conn.execute(
        f"INSERT INTO {product}_device (code_id, device_hash, first_seen, last_seen, app, forgotten_on, activations) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (code_id, f"h{n}", "2020-01-01", last_seen, app or product, forgotten_on, activations),
    )


def _hashes(conn, product="bazibo"):
    return sorted(r["device_hash"] for r in conn.execute(f"SELECT device_hash FROM {product}_device"))


def _dump(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]


@pytest.mark.parametrize(
    ("today", "months", "cutoff"),
    [
        (date(2026, 12, 24), 24, "2024-12-24"),
        (date(2028, 2, 29), 24, "2026-02-28"),  # no 29 Feb in 2026: end of that month
        (date(2026, 3, 31), 1, "2026-02-28"),
        (date(2026, 1, 15), 1, "2025-12-15"),
        (date(2026, 12, 31), 12, "2025-12-31"),
    ],
)
def test_cutoff_is_calendar_months_back_clamped_to_the_month(today, months, cutoff):
    assert store.device_retention_cutoff(today, months) == cutoff


def test_retention_is_24_months():
    assert store.DEVICE_RETENTION_MONTHS == 24
    assert store.device_retention_cutoff(TODAY) == "2024-12-24"


@pytest.mark.parametrize("product", store.UNLOCK_PRODUCTS)
def test_exactly_24_months_stays_one_day_older_goes(conn, product):
    _add(conn, product, "aa" * 10, 1, "2024-12-24")  # exactly 24 months: kept
    _add(conn, product, "aa" * 10, 2, "2024-12-23")  # one day older: deleted
    _add(conn, product, "aa" * 10, 3, "2026-12-24")  # today: kept
    assert store.purge_stale_devices(conn, TODAY, product) == 1
    assert _hashes(conn, product) == ["h1", "h3"]


def test_a_forgotten_row_counts_from_the_day_it_was_forgotten(conn):
    _add(conn, "bazibo", "aa" * 10, 1, "2023-01-01", forgotten_on="2025-06-01")  # forgotten recently: kept
    _add(conn, "bazibo", "aa" * 10, 2, "2023-01-01", forgotten_on="2024-12-23")  # forgotten long ago: deleted
    _add(conn, "bazibo", "aa" * 10, 3, "2023-01-01", forgotten_on="2024-12-24")  # exactly 24 months: kept
    assert store.purge_stale_devices(conn, TODAY) == 1
    assert _hashes(conn) == ["h1", "h3"]


def test_one_product_never_touches_the_other(conn):
    _add(conn, "bazibo", "aa" * 10, 1, "2020-01-01")
    _add(conn, "nines", "aa" * 10, 2, "2020-01-01")
    assert store.purge_stale_devices(conn, TODAY, "bazibo") == 1
    assert _hashes(conn, "nines") == ["h2"]
    assert _dump(conn, "nines_device_purged") == []


def test_codes_issuance_revocations_and_other_tables_are_untouched(conn):
    code_id = "aa" * 10
    store.insert_bazibo_issuance(conn, txn_id="pi_1", code_id=code_id, state="delivered", attempts=1,
                                 created_at="2020-01-01T00:00:00+00:00", updated_at="2020-01-01T00:00:00+00:00")
    store.revoke_bazibo_code(conn, "bb" * 10, reason="manual", at="2020-01-01T00:00:00+00:00")
    store.watch_bazibo(conn, "pi_1", "2020-01-01T00:00:00+00:00")
    store.record_audit(conn, at="2020-01-01T00:00:00+00:00", credential=None, event="x")
    _add(conn, "bazibo", code_id, 1, "2020-01-01")
    _add(conn, "bazibo", "bb" * 10, 2, "2020-01-01")
    others = [t for t in ("bazibo_issuance", "bazibo_revoked", "bazibo_watch", "audit", "credentials",
                          "requests", "supporter_issuance", "nines_issuance", "nines_device")]
    before = {t: _dump(conn, t) for t in others}
    assert store.purge_stale_devices(conn, TODAY) == 2
    assert {t: _dump(conn, t) for t in others} == before
    assert store.bazibo_code_id_issued(conn, code_id)
    assert store.bazibo_revocation(conn, "bb" * 10)["reason"] == "manual"


def test_purge_keeps_the_count_toward_auto_revoke_and_is_idempotent(conn):
    code_id = "aa" * 10
    _add(conn, "bazibo", code_id, 1, "2020-01-01", activations=3)
    _add(conn, "bazibo", code_id, 2, "2020-01-01", forgotten_on="2021-01-01", activations=2)
    _add(conn, "bazibo", code_id, 3, "2026-12-01")
    assert store.total_activations(conn, code_id) == 6
    assert store.purge_stale_devices(conn, TODAY) == 2
    assert store.total_activations(conn, code_id) == 6
    assert _dump(conn, "bazibo_device_purged") == [(code_id, 5)]
    # Again, same day: nothing more goes, nothing is counted twice.
    assert store.purge_stale_devices(conn, TODAY) == 0
    assert _dump(conn, "bazibo_device_purged") == [(code_id, 5)]
    assert store.total_activations(conn, code_id) == 6
    # Later rows of the same code add to the carried count.
    _add(conn, "bazibo", code_id, 4, "2020-01-01")
    assert store.total_activations(conn, code_id) == 7
    assert store.purge_stale_devices(conn, TODAY) == 1
    assert _dump(conn, "bazibo_device_purged") == [(code_id, 6)]
    assert store.total_activations(conn, code_id) == 7


# --- through the activation path and `prune` -----------------------------------


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc)


def _bz(env, **over):
    settings = load(dict(env, **over))
    return settings, settings.bazibo


def test_purge_frees_a_slot_and_never_takes_one(bazibo_env):
    settings, bz = _bz(bazibo_env, NETNL_BAZIBO_DEVICE_LIMIT="1")
    c = store.connect(settings.db)
    store.migrate(c)
    code_id = "ab" * 10
    rec = lambda n, day: bazibo_activation.record_activation(  # noqa: E731
        c, bz, code_id, bytes.fromhex(_device(n)), _at(day)).status
    assert rec(1, "2024-01-10") == "ok"     # last active long ago
    assert rec(2, "2026-12-01") == "limit"  # the code's one slot is taken
    counts = retention.prune(c, settings, NOW)
    assert counts["bazibo_devices_deleted"] == 1 and counts["nines_devices_deleted"] == 0
    assert rec(2, "2026-12-24") == "ok"     # the freed slot is its now
    assert store.total_activations(c, code_id) == 2
    c.close()


def test_purge_never_re_arms_auto_revoke_on_an_unrevoked_code(bazibo_env):
    # Unlike a deletion request (forget-devices), the retention purge keeps
    # the count, so a code an operator unrevoked stays unrevoked.
    settings, bz = _bz(bazibo_env, NETNL_BAZIBO_DEVICE_LIMIT="1", NETNL_BAZIBO_AUTO_REVOKE_AT="3")
    c = store.connect(settings.db)
    store.migrate(c)
    code_id = "ab" * 10
    rec = lambda n, day: bazibo_activation.record_activation(  # noqa: E731
        c, bz, code_id, bytes.fromhex(_device(n)), _at(day)).status
    assert [rec(n, "2024-01-10") for n in (1, 2, 3)] == ["ok", "limit", "revoked"]
    assert store.unrevoke_bazibo_code(c, code_id)
    assert retention.prune(c, settings, NOW)["bazibo_devices_deleted"] == 3
    assert [rec(n, "2026-12-24") for n in (4, 5, 6)] == ["ok", "limit", "limit"]
    assert store.bazibo_revocation(c, code_id) is None
    c.close()


def test_prune_audit_counts_the_device_rows(conn, settings_env):
    settings = load(settings_env)
    _add(conn, "bazibo", "aa" * 10, 1, "2020-01-01")
    _add(conn, "nines", "aa" * 10, 2, "2020-01-01")
    counts = retention.prune(conn, settings, NOW)
    assert (counts["bazibo_devices_deleted"], counts["nines_devices_deleted"]) == (1, 1)
    row = conn.execute("SELECT domain_count FROM audit WHERE event = 'prune'").fetchone()
    assert row["domain_count"] == sum(
        counts[k] for k in ("requests_deleted", "reserving_deleted", "audit_deleted", "demo_deleted",
                            "issuance_deleted", "bazibo_devices_deleted", "nines_devices_deleted")
    )


def test_admin_prune_prints_the_device_line_when_bazibo_is_configured(bazibo_env):
    out = io.StringIO()
    assert admin.main(["prune"], stdout=out, env=bazibo_env) == 0
    assert "bazibo device rows pruned: 0" in out.getvalue()
    assert "nines device rows" not in out.getvalue()


# --- follow-up to #36: a purged device coming back; full forget ---------------


def test_a_purged_device_that_comes_back_never_crosses_auto_revoke(bazibo_env):
    # The app activates once per code, so an active device's row is purged
    # 24 months after the code was entered. Lost storage + the code again =
    # a new row; it must not push a code at threshold - 1 over.
    settings, bz = _bz(bazibo_env, NETNL_BAZIBO_DEVICE_LIMIT="2", NETNL_BAZIBO_AUTO_REVOKE_AT="3")
    c = store.connect(settings.db)
    store.migrate(c)
    code_id = "ab" * 10
    rec = lambda n, day: bazibo_activation.record_activation(  # noqa: E731
        c, bz, code_id, bytes.fromhex(_device(n)), _at(day)).status
    assert [rec(n, "2024-01-10") for n in (1, 2)] == ["ok", "ok"]  # threshold - 1
    assert retention.prune(c, settings, NOW)["bazibo_devices_deleted"] == 2
    assert store.total_activations(c, code_id) == 2
    assert rec(11, "2026-12-24") == "ok"  # device 1 again, under a new id
    assert store.bazibo_revocation(c, code_id) is None
    assert store.total_activations(c, code_id) == 2
    assert _dump(c, "bazibo_device_purged") == [(code_id, 1)]
    assert rec(12, "2026-12-24") == "ok"  # takes the last one; the carry row goes
    assert _dump(c, "bazibo_device_purged") == []
    # With the carry used up, a further new device counts as before.
    assert rec(13, "2026-12-24") == "revoked"
    c.close()


def test_take_purged_activation_without_a_carry_is_a_no_op(conn):
    assert store.take_purged_activation(conn, "aa" * 10) is False
    assert _dump(conn, "bazibo_device_purged") == []


def test_forgetting_all_devices_clears_the_carry_one_device_does_not(conn):
    code_id = "aa" * 10
    _add(conn, "bazibo", code_id, 1, "2020-01-01", activations=2)
    _add(conn, "bazibo", "bb" * 10, 2, "2020-01-01")
    assert store.purge_stale_devices(conn, TODAY) == 2
    _add(conn, "bazibo", code_id, 3, "2026-12-24")
    assert store.delete_bazibo_device_rows(conn, code_id, "h3") == 1
    assert _dump(conn, "bazibo_device_purged") == [(code_id, 2), ("bb" * 10, 1)]
    _add(conn, "bazibo", code_id, 4, "2026-12-24")
    assert store.delete_bazibo_device_rows(conn, code_id) == 1
    assert _dump(conn, "bazibo_device_purged") == [("bb" * 10, 1)]  # another code's carry stays
    assert store.total_activations(conn, code_id) == 0
