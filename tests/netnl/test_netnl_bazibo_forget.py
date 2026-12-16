"""`netnl-admin bazibo forget-devices`: a deletion request by mail
(hallo@bazibo.nl, the Play Data safety answer). Deletes a code's device
rows, or one device's, and nothing else: the purchase and any revocation
stay, the code keeps working, and a later activation counts as new. The
code is printed masked to its last 4 characters, never in full.
"""

from __future__ import annotations

import io
import re
import uuid

import pytest

from netnl import admin, bazibo, store
from netnl.settings import load

from test_netnl_bazibo import (  # noqa: F401
    _activate, _code, _device, _reset_rate_limit, act_client, bazibo_env,
)


def run(env, *argv):
    out, err = io.StringIO(), io.StringIO()
    rc = admin.main(["bazibo", "forget-devices", *argv], stdout=out, stderr=err, env=env)
    return rc, out.getvalue(), err.getvalue()


def mint(env) -> tuple[str, str]:
    out = io.StringIO()
    assert admin.main(["bazibo", "mint"], stdout=out, env=env) == 0
    lines = out.getvalue().splitlines()
    return lines[1], lines[0].split()[1]


@pytest.fixture
def conn(bazibo_env):
    c = store.connect(load(bazibo_env).db)
    store.migrate(c)
    yield c
    c.close()


def _rows(conn, table):
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]


def _audit(conn, event="bazibo-forget-devices"):
    return [r["detail"] for r in conn.execute("SELECT detail FROM audit WHERE event = ?", (event,))]


def test_forgets_all_devices_of_a_code_and_nothing_else(bazibo_env, act_client, conn):
    code, code_id = mint(bazibo_env)
    other = _code(b"\x02" * 10)
    for n in (1, 2, 3):
        assert _activate(act_client, code, _device(n)).status_code == 200
    assert _activate(act_client, other, _device(1)).status_code == 200
    issuance, revoked = _rows(conn, "bazibo_issuance"), _rows(conn, "bazibo_revoked")

    rc, out, err = run(bazibo_env, "--code", code)
    assert (rc, err) == (0, "")
    assert out == f"removed 3 device rows for code ****{code[-4:]} (code_id {code_id})\n"
    assert store.count_bazibo_devices(conn, code_id) == 0
    assert store.count_bazibo_devices(conn, (b"\x02" * 10).hex()) == 1  # another code untouched
    assert _rows(conn, "bazibo_issuance") == issuance  # the purchase stays
    assert _rows(conn, "bazibo_revoked") == revoked
    assert _audit(conn) == [f"code_id={code_id} scope=all removed=3"]

    # The unlock keeps working; the next activation is a new device.
    assert _activate(act_client, code, _device(1)).status_code == 200
    assert store.count_bazibo_devices(conn, code_id) == 1

    # Run again: nothing left, still fine (a repeated request).
    rc, out, _ = run(bazibo_env, "--code", code)
    assert rc == 0 and out.startswith("removed 1 device row for")


def test_forgets_one_device(bazibo_env, act_client, conn):
    code, code_id = mint(bazibo_env)
    for n in (1, 2, 3):
        _activate(act_client, code, _device(n))
    before = {r["device_hash"] for r in conn.execute("SELECT device_hash FROM bazibo_device")}

    # The dashed UUID form is the same device.
    rc, out, err = run(bazibo_env, "--code", code, "--device", str(uuid.UUID(_device(2))))
    assert (rc, err) == (0, "")
    assert out.startswith(f"removed 1 device row for code ****{code[-4:]}")
    after = {r["device_hash"] for r in conn.execute("SELECT device_hash FROM bazibo_device")}
    assert len(after) == 2 and after < before
    assert _audit(conn) == [f"code_id={code_id} scope=device removed=1"]

    # The same device again: not recorded any more.
    rc, out, err = run(bazibo_env, "--code", code, "--device", _device(2))
    assert rc == 1 and out == ""
    assert err == f"error: that device is not recorded for code ****{code[-4:]}\n"
    assert store.count_bazibo_devices(conn, code_id) == 2

    # A device of another code is not this code's device.
    _activate(act_client, _code(b"\x02" * 10), _device(9))
    assert run(bazibo_env, "--code", code, "--device", _device(9))[0] == 1
    assert store.count_bazibo_devices(conn, (b"\x02" * 10).hex()) == 1


def test_dry_run_counts_and_deletes_nothing(bazibo_env, act_client, conn):
    code, code_id = mint(bazibo_env)
    for n in (1, 2):
        _activate(act_client, code, _device(n))
    devices = _rows(conn, "bazibo_device")

    rc, out, err = run(bazibo_env, "--code", code, "--dry-run")
    assert (rc, err) == (0, "")
    assert out == f"dry run: would remove 2 device rows for code ****{code[-4:]} (code_id {code_id})\n"
    rc, out, _ = run(bazibo_env, "--code", code, "--device", _device(1), "--dry-run")
    assert rc == 0 and out.startswith("dry run: would remove 1 device row for")
    assert _rows(conn, "bazibo_device") == devices
    assert _audit(conn) == []


def test_unknown_code_exits_non_zero_with_a_clear_message(bazibo_env, act_client, conn):
    # Not a code at all, a tampered code, a code signed by another key.
    other_key = bazibo.mint(bytes(range(1, 33)), day=20784, code_id=b"\x01" * 10)
    good = _code()
    for bad in ("nonsense", good[:-2] + ("AA" if not good.endswith("AA") else "BB"), other_key, ""):
        rc, out, err = run(bazibo_env, "--code", bad)
        assert rc == 1 and out == ""
        assert err == ("error: --code is not a valid Bazibo code (paste the full BZB1.… code "
                       "from the purchase mail)\n")

    # Signed by us, but no purchase and no device recorded for it.
    rc, out, err = run(bazibo_env, "--code", good)
    assert rc == 1 and out == ""
    assert err == (f"error: unknown code ****{good[-4:]}: no purchase and no devices "
                   "recorded for it\n")

    # A malformed device id is refused before anything is looked up.
    code, _ = mint(bazibo_env)
    for bad in ("123", "g" * 32, "' OR 1=1 --"):
        rc, _, err = run(bazibo_env, "--code", code, "--device", bad)
        assert rc == 1 and err == "error: --device must be 32 hex characters or a dashed UUID\n"
    assert _audit(conn) == []


def test_code_with_devices_but_no_purchase_row_can_be_forgotten(bazibo_env, act_client, conn):
    code = _code(b"\x03" * 10)  # e.g. a code from before purchase rows were kept
    _activate(act_client, code, _device(1))
    rc, out, _ = run(bazibo_env, "--code", code)
    assert rc == 0 and out.startswith("removed 1 device row")


def test_revoked_code_stays_revoked(bazibo_env, act_client, conn):
    code, code_id = mint(bazibo_env)
    _activate(act_client, code, _device(1))
    assert admin.main(["bazibo", "revoke", code_id], env=bazibo_env) == 0
    assert run(bazibo_env, "--code", code)[0] == 0
    assert store.bazibo_revocation(conn, code_id) is not None
    assert _activate(act_client, code, _device(1)).status_code == 403


def test_the_code_is_never_printed_or_stored_in_full(bazibo_env, act_client, conn):
    code, code_id = mint(bazibo_env)
    _activate(act_client, code, _device(1))
    outputs = []
    for argv in (("--code", code, "--dry-run"), ("--code", f"  {code}\n"),
                 ("--code", code, "--device", _device(7)), ("--code", code)):
        _, out, err = run(bazibo_env, *argv)
        outputs.append(out + err)
    text = "".join(outputs)
    assert code not in text
    for part in code[len(bazibo.PREFIX):].split("."):
        assert part not in text
    assert f"****{code[-4:]}" in text
    assert admin._mask_code(code) == "****" + code[-4:]
    for detail in _audit(conn):
        assert re.fullmatch(rf"code_id={code_id} scope=(all|device) removed=\d+", detail)


# --- review round 1 -----------------------------------------------------------------


def test_dry_run_refuses_an_unknown_code_or_device_too(bazibo_env, act_client, conn):
    good = _code()
    rc, out, err = run(bazibo_env, "--code", good, "--dry-run")
    assert rc == 1 and out == "" and err.startswith("error: unknown code")
    code, _ = mint(bazibo_env)
    _activate(act_client, code, _device(1))
    rc, out, err = run(bazibo_env, "--code", code, "--device", _device(2), "--dry-run")
    assert rc == 1 and out == "" and err.startswith("error: that device is not recorded")
    assert _audit(conn) == []


def test_device_needs_the_salt(bazibo_env):
    env = {k: v for k, v in bazibo_env.items()
           if k not in ("NETNL_BAZIBO_EXTRA_ID", "NETNL_BAZIBO_DEVICE_SALT")}
    code, _ = mint(env)
    rc, out, err = run(env, "--code", code, "--device", _device(1))
    assert rc == 1 and out == "" and err == "error: NETNL_BAZIBO_DEVICE_SALT is not set\n"
    assert run(env, "--code", code)[0] == 0  # the whole code needs no salt


def test_a_failure_after_the_delete_rolls_it_back(bazibo_env, act_client, conn, monkeypatch):
    code, code_id = mint(bazibo_env)
    for n in (1, 2):
        _activate(act_client, code, _device(n))

    def boom(*a, **kw):
        raise RuntimeError("audit down")

    monkeypatch.setattr(store, "record_audit", boom)
    with pytest.raises(RuntimeError):
        run(bazibo_env, "--code", code)
    assert store.count_bazibo_devices(conn, code_id) == 2


def test_no_transaction_is_left_open(bazibo_env, act_client):
    settings = load(bazibo_env)
    c = store.connect(settings.db)
    store.migrate(c)
    code, _ = mint(bazibo_env)
    _activate(act_client, code, _device(1))
    for argv in (("--code", _code()), ("--code", code, "--device", _device(5)),
                 ("--code", code, "--dry-run"), ("--code", code)):
        args = admin._build_parser().parse_args(["bazibo", "forget-devices", *argv])
        admin._bazibo_forget_devices(c, settings.bazibo, args, act_client.app.state.now(),
                                     io.StringIO(), io.StringIO())
        assert not c.in_transaction
    c.close()


def test_a_failing_print_does_not_mask_the_error(bazibo_env, act_client):
    settings = load(bazibo_env)
    c = store.connect(settings.db)
    store.migrate(c)

    class Broken(io.StringIO):
        def write(self, _):
            raise BrokenPipeError()

    args = admin._build_parser().parse_args(["bazibo", "forget-devices", "--code", _code()])
    with pytest.raises(BrokenPipeError):
        admin._bazibo_forget_devices(c, settings.bazibo, args, act_client.app.state.now(),
                                     Broken(), Broken())
    c.close()


def test_forgetting_lowers_the_count_toward_auto_revoke(bazibo_env, conn, clock):
    # Documented in the runbook: an unrevoked code that reaches the
    # threshold again after a forget is revoked again.
    from netnl import bazibo_activation

    env = dict(bazibo_env, NETNL_BAZIBO_DEVICE_LIMIT="1", NETNL_BAZIBO_AUTO_REVOKE_AT="3")
    bz = load(env).bazibo
    code, code_id = mint(env)
    rec = lambda n: bazibo_activation.record_activation(  # noqa: E731
        conn, bz, code_id, bytes.fromhex(_device(n)), clock()).status
    assert [rec(n) for n in (1, 2, 3)] == ["ok", "limit", "revoked"]
    assert admin.main(["bazibo", "unrevoke", code_id], env=env) == 0
    assert run(env, "--code", code, "--device", _device(3))[0] == 0
    assert rec(4) == "revoked"
