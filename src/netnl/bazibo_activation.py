"""`POST /bazibo/activate`: the device-count check for Bazibo unlock codes
(openspec/changes/add-bazibo-unlock, "Activation"); and, with the same code,
`POST /nines/activate` for Nines' web codes (MWest2020/nines #50, Mark 15 Dec
2026: 5 devices, auto-revoke at 50, `NETNL_NINES_*`, its own tables). A
revoked Nines code is answered 410, a revoked Bazibo code 403 as before.

Bazibo's web build calls this once per browser with the unlock code and a
random 128-bit device id the browser generated and keeps locally. The
facade verifies the code's signature first, refuses revoked code ids, and
counts distinct devices per code: up to `NETNL_BAZIBO_DEVICE_LIMIT` (10)
devices succeed, and keep succeeding; the next one gets 409 `limit`; once
`NETNL_BAZIBO_AUTO_REVOKE_AT` (100) distinct devices have tried one code,
the code is revoked for every device.

What is kept (`bazibo_device`): the code id, an HMAC-SHA256 of the device
id under the server secret `NETNL_BAZIBO_DEVICE_SALT`, and the first- and
last-seen *dates*. Nothing else: no IP, no user agent, no email. A row
with no activity for 24 months is deleted by `netnl-admin prune`
(`store.purge_stale_devices`). The
per-IP rate limit lives in process memory only and is never persisted.
Nothing about this route's input (code, device id, IP) is ever logged;
only a code id, and only when it crosses the device limit or is revoked.

Replies are flat JSON for a browser, not the batch-API error shape:
`{"status": "ok"}` or `{"error": "<label>"}` with label one of `off`,
`origin`, `rate`, `invalid`, `revoked`, `limit`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from netnl import bazibo, store
from netnl.demo import _client_ip_key
from netnl.settings import BaziboSettings, Settings

_logger = logging.getLogger("netnl.bazibo")

PATH = "/bazibo/activate"
NINES_PATH = "/nines/activate"
# Where each product's routes live (the claim page and the CORS headers too).
PREFIXES = {"bazibo": "/bazibo/", "nines": "/nines/"}

# `{"code": <114 chars>, "device": <36 chars>}` is ~170 bytes; 1 KiB leaves
# room for whitespace and nothing else.
_MAX_BODY_BYTES = 1024

_DEVICE_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DEVICE_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _reply(status: int, body: dict, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=headers)


def _error(status: int, label: str, headers: dict | None = None) -> JSONResponse:
    return _reply(status, {"error": label}, headers)


# --- per-IP rate limit, memory only -----------------------------------------
#
# Keyed on the configured client-IP header (`CF-Connecting-IP` behind the
# Cloudflare tunnel). On an ingress that passes that header through from the
# client (the Tailscale Funnel path, a plain reverse proxy) a client can pick
# its own key; the structure is therefore built so that spoofed keys can at
# worst evade the limit for themselves, never lock real clients out: a
# bounded LRU (the least recently used key is evicted, so a flood of fresh
# keys pushes out old ones instead of folding new real clients into one
# shared bucket) with O(1) work per request (each bucket prunes only its own
# timestamps, holding at most `per_minute` of them), so even a flood of
# refused requests stays cheap on the event loop.

_MAX_BUCKETS = 4096
_WINDOW_SECONDS = 60.0

_rate_lock = threading.Lock()
_rate: "OrderedDict[str, deque[float]]" = OrderedDict()


def reset_state() -> None:
    with _rate_lock:
        _rate.clear()


def _allow(key: str, per_minute: int, now: float) -> bool:
    cutoff = now - _WINDOW_SECONDS
    with _rate_lock:
        bucket = _rate.get(key)
        if bucket is None:
            bucket = deque()
            _rate[key] = bucket
            while len(_rate) > _MAX_BUCKETS:
                _rate.popitem(last=False)
        else:
            _rate.move_to_end(key)
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= per_minute:
            return False
        bucket.append(now)
        return True


# --- strict input ---------------------------------------------------------


class _Invalid(Exception):
    pass


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _Invalid()
    return dict(pairs)


def _no_constants(_name):
    raise _Invalid()


# Which apps count devices for one product's codes: `BaziboSettings.apps`
# (Mark, 16 Dec 2026: "één code voor al onze apps"; a code counts up to 10
# devices in the app it was bought for, its home, and up to 3 in our other
# app, `NETNL_BAZIBO_APP_LIMITS`). A Bazibo code also opens Zirabo; Nines
# stays on its own. The first app is the default for a body without `app`
# (every client from before) and the home of a code without a recorded one.


def load_json_object(raw: bytes) -> dict:
    """A strict UTF-8 JSON object (no duplicate keys, no NaN/Infinity);
    raises `_Invalid` for anything else."""
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constants
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _Invalid() from exc
    if not isinstance(payload, dict):
        raise _Invalid()
    return payload


def parse_body(raw: bytes, apps: tuple[str, ...] = ("bazibo",), extra: frozenset = frozenset()) -> tuple[str, bytes, str, dict]:
    """`{"code": str, "device": str}` plus an optional `"app"` (one of the
    product's `APPS`; the product's own app when absent) and the optional
    keys in `extra` (returned as the last element, unchecked). UTF-8 JSON
    object, no duplicate keys, no other keys, no NaN/Infinity. `device` is
    128 bits as 32 hex characters (a dashed UUID is accepted too). Returns
    the code string, the 16 device bytes, the app and the extra keys;
    raises `_Invalid` for anything else.
    """
    payload = load_json_object(raw)
    keys = set(payload)
    if not {"code", "device"} <= keys or not keys <= {"code", "device", "app"} | extra:
        raise _Invalid()
    code, device = payload["code"], payload["device"]
    if not isinstance(code, str) or not isinstance(device, str):
        raise _Invalid()
    app = payload.get("app", apps[0])
    if not isinstance(app, str) or app not in apps:
        raise _Invalid()
    raw = parse_device(device)
    if raw is None:
        raise _Invalid()
    return code, raw, app, {k: payload[k] for k in extra if k in payload}


def parse_device(device: str) -> bytes | None:
    """A device id as the apps send it (32 hex characters, or a dashed
    UUID) to its 16 bytes; `None` for anything else."""
    if _DEVICE_UUID_RE.fullmatch(device):
        device = device.replace("-", "")
    if not _DEVICE_HEX_RE.fullmatch(device):
        return None
    return bytes.fromhex(device)


def device_hash(salt: bytes, device: bytes, app: str | None = None) -> str:
    """Keyed hash of a device id. In the product's own app (`app` None, or
    the first of `BaziboSettings.apps`) exactly as before; in another app
    the app's name goes in too, so one device id is a different device in
    every app and a row of one app can never be found, counted or
    forgotten through another (review of internetnl-cli#30)."""
    if app is None:
        return hmac.new(salt, device, hashlib.sha256).hexdigest()
    return hmac.new(salt, app.encode("ascii") + b":" + device, hashlib.sha256).hexdigest()


def app_device_hash(bz: BaziboSettings, device: bytes, app: str) -> str:
    assert bz.device_salt is not None
    return device_hash(bz.device_salt, device, None if app == bz.apps[0] else app)


# --- the counting step ----------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """`status`: `ok`, `limit`, `revoked` (or, for a forget, `unknown`).
    `devices`: the devices this code counts in this app, at most `limit`
    (what a parent reads as "N of 10"), the limit of this code in this app
    (its home app's, or our other apps'); `home`: the code's home app;
    `forgotten`: rows a forget marked."""

    status: str
    devices: int = 0
    forgotten: int = 0
    limit: int = 0
    home: str = ""


def _count_device(
    conn: sqlite3.Connection, bz: BaziboSettings, code_id: str, hashed: str, app: str, now: datetime
) -> "tuple[str, int | None]":
    """Inside an open transaction: count this device for this code in this
    app (insert, touch, or bring back a forgotten one). Returns
    (`"ok"` | `"revoked"`, the row id) — `"revoked"` when this activation
    crossed `auto_revoke_at` (the code is then revoked, in this step)."""
    product = bz.product
    today = now.date().isoformat()
    row = store.find_app_device(conn, code_id, hashed, product)
    if row is not None and row["forgotten_on"] is None:
        if row["last_seen"] != today:
            store.touch_bazibo_device(conn, row["id"], today, product)
        return "ok", row["id"]
    before = store.total_activations(conn, code_id, product)
    if row is not None:
        # Back at the end of the queue (a new `id`): a device that returns
        # never jumps ahead of the devices that came in while it was gone.
        row_id = store.return_app_device(conn, row["id"], today, product)
    else:
        row_id = store.insert_app_device(conn, code_id, hashed, today, app, product)
        # Device retention: a new row may be a device whose row was purged;
        # it takes one off the code's carry, so the count does not grow
        # (see store, "device retention").
        if store.take_purged_activation(conn, code_id, product):
            return "ok", row_id
    # Exactly at the crossing, not `>=`: a code an operator has unrevoked
    # (`netnl-admin bazibo unrevoke`) stays unrevoked; new devices beyond
    # the limit still get 409. Every activation adds exactly one.
    if before + 1 == bz.auto_revoke_at:
        at = store.utcnow_iso(lambda: now)
        store.revoke_bazibo_code(conn, code_id, reason="auto", at=at, product=product)
        store.record_audit(
            conn, at=at, credential=None, event=f"{product}-auto-revoke", detail=f"code_id={code_id}",
        )
        _logger.warning("event=%s-auto-revoked code_id=%s activations=%d", product, code_id, before + 1)
        return "revoked", row_id
    return "ok", row_id


def record_activation(
    conn: sqlite3.Connection, bz: BaziboSettings, code_id: str, device: bytes, now: datetime,
    app: str | None = None,
) -> Outcome:
    """One `BEGIN IMMEDIATE` step. The product (`bz.product`) picks the
    tables and the event names; `app` the app whose devices this one joins
    (the product's own when not given)."""
    assert bz.device_salt is not None
    product = bz.product
    app = app or bz.apps[0]
    hashed = app_device_hash(bz, device, app)

    conn.execute("BEGIN IMMEDIATE")
    try:
        if store.bazibo_revocation(conn, code_id, product) is not None:
            conn.execute("COMMIT")
            return Outcome("revoked")
        status, row_id = _count_device(conn, bz, code_id, hashed, app, now)
        if status == "revoked":
            conn.execute("COMMIT")
            return Outcome("revoked")
        home = store.code_home(conn, code_id, product) or bz.apps[0]
        limit = bz.limit_for(app, home)
        rank = store.app_device_rank(conn, code_id, app, row_id, product)
        devices = min(store.count_app_devices(conn, code_id, app, product), limit)
        if rank == limit + 1:
            _logger.warning("event=%s-device-limit code_id=%s app=%s", product, code_id, app)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return Outcome("ok" if rank <= limit else "limit", devices, 0, limit, home)


def record_forget(
    conn: sqlite3.Connection, bz: BaziboSettings, code_id: str, device: bytes, now: datetime,
    app: str, scope: str,
) -> Outcome:
    """Self-service "forget devices" (Mark, 16 Dec 2026: "Je kunt oude
    apparaten zelf weghalen"), one `BEGIN IMMEDIATE` step.

    `others`: every other device of this code in this app stops counting;
    this device counts (it is activated first if it was not, which may
    cross the auto-revoke). `this`: only this device stops counting
    (`unknown` if it does not count in this app). Forgetting frees a place
    in the app's ten; it never lowers the activations that lead to the
    auto-revoke, so forgetting and coming back cannot share a code without
    end."""
    assert bz.device_salt is not None
    product = bz.product
    hashed = app_device_hash(bz, device, app)
    today = now.date().isoformat()
    at = store.utcnow_iso(lambda: now)

    conn.execute("BEGIN IMMEDIATE")
    try:
        if store.bazibo_revocation(conn, code_id, product) is not None:
            conn.execute("COMMIT")
            return Outcome("revoked")
        home = store.code_home(conn, code_id, product) or bz.apps[0]
        if scope == "this":
            row = store.find_app_device(conn, code_id, hashed, product)
            if row is None or row["forgotten_on"] is not None or row["app"] != app:
                conn.execute("COMMIT")
                limit = bz.limit_for(app, home)
                devices = min(store.count_app_devices(conn, code_id, app, product), limit)
                return Outcome("unknown", devices, 0, limit, home)
            n = store.forget_app_devices(conn, code_id, app, today, only_id=row["id"], product=product)
        else:
            status, row_id = _count_device(conn, bz, code_id, hashed, app, now)
            if status == "revoked":
                conn.execute("COMMIT")
                return Outcome("revoked")
            n = store.forget_app_devices(conn, code_id, app, today, except_id=row_id, product=product)
        store.record_audit(
            conn, at=at, credential=None, event=f"{product}-forget",
            detail=f"code_id={code_id} app={app} scope={scope} n={n}",
        )
        limit = bz.limit_for(app, home)
        devices = min(store.count_app_devices(conn, code_id, app, product), limit)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return Outcome("ok", devices, n, limit, home)


def _activate_blocking(
    settings: Settings, bz: BaziboSettings, code_id: str, device: bytes, now: datetime, app: str
) -> Outcome:
    conn = store.connect(settings.db)
    try:
        return record_activation(conn, bz, code_id, device, now, app)
    finally:
        conn.close()


def _forget_blocking(
    settings: Settings, bz: BaziboSettings, code_id: str, device: bytes, now: datetime, app: str, scope: str
) -> Outcome:
    conn = store.connect(settings.db)
    try:
        return record_forget(conn, bz, code_id, device, now, app, scope)
    finally:
        conn.close()


# --- CORS -----------------------------------------------------------------


def response_headers(request: Request, settings: Settings) -> dict[str, str]:
    """Added to every `/bazibo/*` (and `/nines/*`) reply (by the middleware
    in `api.py`, and by its 500 handler). `Access-Control-Allow-Origin`
    echoes the request's Origin only when it is exactly one of that
    product's allowed origins; never with
    `Access-Control-Allow-Credentials`."""
    path = request.url.path
    for bz in (settings.bazibo, settings.nines):
        if bz is None or not path.startswith(PREFIXES[bz.product]):
            continue
        headers = {"Cache-Control": "no-store", "Vary": "Origin"}
        origin = request.headers.get("origin")
        # Never on the claim page (`netnl.bazibo_claim`): it is a page a buyer
        # opens, and no script on any origin may read a code off it.
        if origin is not None and origin in bz.allowed_origins and path != PREFIXES[bz.product] + "claim":
            headers["Access-Control-Allow-Origin"] = origin
        return headers
    return {}


def register_routes(app: FastAPI, settings: Settings) -> None:
    if settings.bazibo is not None:
        _register(app, settings, settings.bazibo, PATH, revoked_status=403)
        _register_forget(app, settings, settings.bazibo, FORGET_PATH, revoked_status=403)
    if settings.nines is not None:
        _register(app, settings, settings.nines, NINES_PATH, revoked_status=410)


def preflight(path: str, allowed_origins: tuple[str, ...], app: FastAPI) -> None:
    """`OPTIONS` for a browser's CORS preflight of a JSON POST."""

    @app.options(path)
    def _preflight(request: Request) -> Response:
        response = Response(status_code=204)
        if request.headers.get("origin") in allowed_origins:
            response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "content-type"
            response.headers["Access-Control-Max-Age"] = "600"
        return response


async def read_body(request: Request, limit: int = _MAX_BODY_BYTES) -> bytes | None:
    """The body, or `None` once it is longer than `limit`."""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return None
    return bytes(body)


def _counts(bz: BaziboSettings, outcome: Outcome) -> dict:
    """"N of 10" for the apps' text. Bazibo's (and Zirabo's) replies only:
    Nines' stay exactly as its client knows them."""
    if bz.product != "bazibo":
        return {}
    return {"devices": outcome.devices, "limit": outcome.limit, "home": outcome.home}


def _register(app: FastAPI, settings: Settings, bz: BaziboSettings, path: str, *, revoked_status: int) -> None:
    fmt = bazibo.FORMATS[bz.product]
    # Bazibo's buckets are keyed on the IP alone, as before; another
    # product's carry its name, so the two never share a minute's budget.
    bucket = "" if bz.product == "bazibo" else bz.product + ":"
    preflight(path, bz.allowed_origins, app)

    @app.post(path)
    async def activate(request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and origin not in bz.allowed_origins:
            return _error(403, "origin")
        if not bz.enabled:
            return _error(503, "off")

        key = bucket + _client_ip_key(request, bz.client_ip_header)
        if not _allow(key, bz.activate_per_minute, time.monotonic()):
            return _error(429, "rate", {"Retry-After": "60"})

        body = await read_body(request)
        if body is None:
            return _error(400, "invalid")
        try:
            code, device, which_app, _ = parse_body(body, bz.apps)
        except _Invalid:
            return _error(400, "invalid")

        # Signature first: nothing below (database included) is reached
        # for a code that does not verify.
        verified = bazibo.verify(bz.public_key, code, fmt)
        if verified is None:
            return _error(400, "invalid")

        outcome = await run_in_threadpool(
            _activate_blocking, settings, bz, verified.code_id_hex, device, request.app.state.now(), which_app
        )
        if outcome.status == "ok":
            return _reply(200, {"status": "ok", **_counts(bz, outcome)})
        if outcome.status == "limit":
            return _reply(409, {"error": "limit", **_counts(bz, outcome)})
        return _error(revoked_status, "revoked")


FORGET_PATH = "/bazibo/devices/forget"
_SCOPES = ("others", "this")


def _register_forget(app: FastAPI, settings: Settings, bz: BaziboSettings, path: str, *, revoked_status: int) -> None:
    """`POST /bazibo/devices/forget`: `{"code", "device", "app"?, "scope"?}`
    (scope `others`, the default, or `this`). The same checks in the same
    order as the activation (origin, off, rate, strict body, signature),
    with its own per-IP bucket."""
    fmt = bazibo.FORMATS[bz.product]
    preflight(path, bz.allowed_origins, app)

    @app.post(path)
    async def forget(request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and origin not in bz.allowed_origins:
            return _error(403, "origin")
        if not bz.enabled:
            return _error(503, "off")
        key = "forget:" + bz.product + ":" + _client_ip_key(request, bz.client_ip_header)
        if not _allow(key, bz.activate_per_minute, time.monotonic()):
            return _error(429, "rate", {"Retry-After": "60"})
        body = await read_body(request)
        if body is None:
            return _error(400, "invalid")
        try:
            code, device, which_app, extra = parse_body(body, bz.apps, frozenset({"scope"}))
        except _Invalid:
            return _error(400, "invalid")
        scope = extra.get("scope", "others")
        if scope not in _SCOPES:
            return _error(400, "invalid")
        verified = bazibo.verify(bz.public_key, code, fmt)
        if verified is None:
            return _error(400, "invalid")
        outcome = await run_in_threadpool(
            _forget_blocking, settings, bz, verified.code_id_hex, device, request.app.state.now(),
            which_app, scope,
        )
        if outcome.status == "ok":
            return _reply(200, {"status": "ok", "forgotten": outcome.forgotten, **_counts(bz, outcome)})
        if outcome.status == "unknown":
            return _reply(404, {"error": "unknown", **_counts(bz, outcome)})
        return _error(revoked_status, "revoked")
