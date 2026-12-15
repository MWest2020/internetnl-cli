"""`netnl-admin-serve`: the Bazibo (and Nines) operator endpoint, a separate
process. Nines (MWest2020/nines #50, Mark 15 Dec 2026) has the same routes
under `/nines/admin/` with its own token hash (`NETNL_NINES_ADMIN_TOKEN_SHA256`),
its own caps and tables, plus `/nines/admin/forget-devices`.

Why this exists (Mark, 14 Dec 2026): minting a code by hand was
`kubectl exec deploy/netnl -- netnl-admin bazibo mint`, and the only
cluster admin access lived on one laptop (jumpy). This server gives the
operator the same plain mint, and a revoke, over HTTP, without a
kubeconfig.

It is NOT part of the public facade (`netnl-serve`): it is its own process
on its own port, deployed as its own pod behind a tailnet-only Ingress, so
neither public path (Tailscale Funnel, Cloudflare Tunnel, both to the
facade's port) can reach it. On top of that:

- every `/bazibo/admin/*` route needs `Authorization: Bearer <token>`;
  the server holds only the token's SHA-256 (`NETNL_BAZIBO_ADMIN_TOKEN_SHA256`),
  never the token. Without a valid hash the routes answer 503 `off`, and
  the server still starts (it never crash-loops over configuration);
- minting is capped per hour and per day, counted from the database so a
  restart does not reset it; failed authentications are capped per minute;
- a mint writes the normal `bazibo_issuance` row (`txn_id` `admin-ref-<ref>`
  or `admin-<code_id>`) and an audit row, exactly like `netnl-admin bazibo
  mint`; logs and the audit carry the code id only, never the code;
- `ref` makes a mint idempotent: the same `ref` answers the same code
  (Ed25519 is deterministic; the code is re-derived from the stored code id
  and issued day), so a watcher that lost a response can simply retry.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from netnl import bazibo, store
from netnl.errors import SettingsError
from netnl.settings import Settings, load

log = logging.getLogger("netnl.admin_server")

TOKEN_HASH_ENV = "NETNL_BAZIBO_ADMIN_TOKEN_SHA256"
PER_HOUR_ENV = "NETNL_BAZIBO_ADMIN_MINT_PER_HOUR"
PER_DAY_ENV = "NETNL_BAZIBO_ADMIN_MINT_PER_DAY"
AUTH_FAILURES_ENV = "NETNL_BAZIBO_ADMIN_AUTH_FAILURES_PER_MINUTE"

# Nines (MWest2020/nines #50): its own operator token ("nines-mint") and caps.
NINES_TOKEN_HASH_ENV = "NETNL_NINES_ADMIN_TOKEN_SHA256"
NINES_PER_HOUR_ENV = "NETNL_NINES_ADMIN_MINT_PER_HOUR"
NINES_PER_DAY_ENV = "NETNL_NINES_ADMIN_MINT_PER_DAY"
NINES_AUTH_FAILURES_ENV = "NETNL_NINES_ADMIN_AUTH_FAILURES_PER_MINUTE"

DEFAULT_PER_HOUR = 20
DEFAULT_PER_DAY = 60
DEFAULT_AUTH_FAILURES_PER_MINUTE = 10

# Every admin row starts with TXN_PREFIX (the cap counts them, the public
# issuance cap leaves them out). A `ref` row is `admin-ref-<ref>`, a plain one
# `admin-<code_id>`: a hex code id never starts with "ref-", so a `ref` can
# never name (and replay) a plain mint's row.
TXN_PREFIX = store.ADMIN_TXN_PREFIX
REF_PREFIX = TXN_PREFIX + "ref-"
# Always used with fullmatch: `$` would also accept a trailing newline.
_HEX64 = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_CODE_ID = re.compile(r"[0-9a-f]{20}")
_MAX_BODY = 1024

_NO_STORE = {"Cache-Control": "no-store"}


def _int_env(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(f"{name} must be a whole number") from None
    if value < 1:
        raise SettingsError(f"{name} must be at least 1")
    return value


class _FailureWindow:
    """Failed authentications in the last 60 seconds (sliding), process-wide."""

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self._clock = clock
        self._lock = threading.Lock()
        self._times: deque[float] = deque()

    def _expire(self, now: float) -> None:
        while self._times and now - self._times[0] >= 60:
            self._times.popleft()

    def blocked(self) -> bool:
        with self._lock:
            self._expire(self._clock())
            return len(self._times) >= self.limit

    def record(self) -> None:
        with self._lock:
            now = self._clock()
            self._expire(now)
            self._times.append(now)


def _reply(status: int, body: dict) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


def _hash_env(env: Mapping[str, str], name: str, product: str) -> str | None:
    raw_hash = env.get(name, "").strip().lower()
    token_hash = raw_hash if _HEX64.fullmatch(raw_hash) else None
    if raw_hash and token_hash is None:
        log.error("event=%s-admin-config error=%s-not-64-hex routes=off", product, name)
    return token_hash


def create_admin_app(
    settings: Settings,
    env: Mapping[str, str],
    *,
    now: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    clock = now or (lambda: datetime.now(timezone.utc))

    conn = store.connect(settings.db)
    try:
        store.migrate(conn)
    finally:
        conn.close()

    # One request at a time for the mutating routes: the cap check and the
    # insert must not interleave (sync routes run on a threadpool). Shared by
    # both products: they write the same database file.
    write_lock = threading.Lock()

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    _product_routes(
        app, settings.bazibo, "bazibo", env,
        token_env=TOKEN_HASH_ENV, per_hour_env=PER_HOUR_ENV, per_day_env=PER_DAY_ENV,
        failures_env=AUTH_FAILURES_ENV, clock=clock, monotonic=monotonic, settings=settings,
        write_lock=write_lock, forget=False,
    )
    # Nines (MWest2020/nines #50): the same three-step operator surface with
    # its own token ("nines-mint"), caps and tables, plus forget-devices, so a
    # deletion request needs no kubeconfig either.
    _product_routes(
        app, settings.nines, "nines", env,
        token_env=NINES_TOKEN_HASH_ENV, per_hour_env=NINES_PER_HOUR_ENV,
        per_day_env=NINES_PER_DAY_ENV, failures_env=NINES_AUTH_FAILURES_ENV,
        clock=clock, monotonic=monotonic, settings=settings, write_lock=write_lock, forget=True,
    )
    return app


def _product_routes(
    app: FastAPI,
    bz,
    product: str,
    env: Mapping[str, str],
    *,
    token_env: str,
    per_hour_env: str,
    per_day_env: str,
    failures_env: str,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
    settings: Settings,
    write_lock: threading.Lock,
    forget: bool,
) -> None:
    """`POST /<product>/admin/mint` and `/revoke` (and, with `forget`,
    `/forget-devices`) for one product's settings `bz` (`None`: the routes
    answer 503 `off`). Bazibo's replies, logs and audit rows are what they
    were before Nines existed."""
    token_hash = _hash_env(env, token_env, product)
    per_hour = _int_env(env, per_hour_env, DEFAULT_PER_HOUR)
    per_day = _int_env(env, per_day_env, DEFAULT_PER_DAY)
    failures = _FailureWindow(_int_env(env, failures_env, DEFAULT_AUTH_FAILURES_PER_MINUTE), monotonic)
    fmt = bazibo.FORMATS[product]
    base = f"/{product}/admin"

    def _check(request: Request) -> JSONResponse | None:
        """None when the caller may proceed, else the reply to send."""
        if token_hash is None or bz is None:
            return _reply(503, {"error": "off"})
        if failures.blocked():
            return _reply(429, {"error": "rate"})
        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        presented = presented.strip()
        digest = hashlib.sha256(presented.encode("utf-8", "surrogatepass")).hexdigest()
        if scheme.lower() != "bearer" or not presented or not hmac.compare_digest(digest, token_hash):
            failures.record()
            log.warning("event=%s-admin-auth-failed", product)
            return _reply(401, {"error": "unauthorized"})
        return None

    async def _body(request: Request) -> dict | JSONResponse:
        raw = bytearray()
        try:
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > _MAX_BODY:
                    return _reply(413, {"error": "too-large"})
        except ClientDisconnect:
            return _reply(400, {"error": "invalid"})
        if not raw.strip():
            return {}
        import json

        try:
            data = json.loads(bytes(raw))
        except (ValueError, RecursionError):
            return _reply(400, {"error": "invalid"})
        if not isinstance(data, dict):
            return _reply(400, {"error": "invalid"})
        return data

    async def mint(request: Request) -> JSONResponse:
        denied = _check(request)
        if denied is not None:
            return denied
        data = await _body(request)
        if isinstance(data, JSONResponse):
            return data
        if set(data) - {"ref"}:
            return _reply(400, {"error": "invalid"})
        ref = data.get("ref")
        if ref is not None and (not isinstance(ref, str) or not _REF.fullmatch(ref)):
            return _reply(400, {"error": "invalid-ref"})
        return await run_in_threadpool(_mint, ref)

    def _mint(ref: str | None) -> JSONResponse:
        """The cap check, the replay lookup and the insert run in one
        `BEGIN IMMEDIATE` transaction: another process on the same file
        (a CronJob, the CLI) cannot slip in between."""
        with write_lock:
            conn = store.connect(settings.db)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    reply, code_id = _mint_locked(conn, ref)
                    conn.execute("COMMIT" if code_id else "ROLLBACK")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        if code_id:
            log.info("event=%s-admin-mint code_id=%s replayed=0", product, code_id)
        return reply

    def _mint_locked(conn, ref: str | None) -> tuple[JSONResponse, str | None]:
        """Returns the reply and, only when a new row was written, its code id."""
        moment = clock()
        at = store.utcnow_iso(lambda: moment)
        if ref is not None:
            row = store.find_bazibo_issuance(conn, REF_PREFIX + ref, product)
            if row is not None:
                if not _CODE_ID.fullmatch(row["code_id"] or ""):
                    log.error("event=%s-admin-mint error=ref-row-without-code-id", product)
                    return _reply(409, {"error": "ref-unusable"}), None
                code = bazibo.mint(
                    bz.signing_seed, day=bazibo.day_from_iso(row["created_at"]),
                    code_id=bytes.fromhex(row["code_id"]), fmt=fmt,
                )
                log.info("event=%s-admin-mint code_id=%s replayed=1", product, row["code_id"])
                return _issued(code, row["code_id"], replayed=True), None
        hour = store.count_admin_bazibo_issuances_since(
            conn, TXN_PREFIX, store.utcnow_iso(lambda: moment - timedelta(hours=1)), product
        )
        day = store.count_admin_bazibo_issuances_since(
            conn, TXN_PREFIX, store.utcnow_iso(lambda: moment - timedelta(days=1)), product
        )
        if hour >= per_hour or day >= per_day:
            log.warning("event=%s-admin-mint-capped hour=%d day=%d", product, hour, day)
            return _reply(429, {"error": "cap"}), None
        raw_id = bazibo.new_code_id()
        code = bazibo.mint(bz.signing_seed, day=bazibo.day_number(moment), code_id=raw_id, fmt=fmt)
        if bazibo.verify(bz.public_key, code, fmt) is None:  # never hand out a code the game refuses
            log.error("event=%s-admin-mint error=self-verify-failed", product)
            return _reply(500, {"error": "internal"}), None
        code_id = raw_id.hex()
        store.insert_bazibo_issuance(
            conn, txn_id=(REF_PREFIX + ref) if ref else (TXN_PREFIX + code_id), code_id=code_id,
            state=store.SUPPORTER_DELIVERED, attempts=1, created_at=at, updated_at=at,
            product=product,
        )
        store.record_audit(
            conn, at=at, credential=None, event=f"{product}-admin-mint",
            detail=f"code_id={code_id}" + (f" ref={ref}" if ref else ""),
        )
        return _issued(code, code_id, replayed=False), code_id

    def _issued(code: str, code_id: str, *, replayed: bool) -> JSONResponse:
        return _reply(200, {
            "code_id": code_id, "code": code, "links": list(bazibo.links(code, fmt, bz.link_base)),
            "replayed": replayed,
        })

    async def _code_id_body(request: Request) -> str | JSONResponse:
        denied = _check(request)
        if denied is not None:
            return denied
        data = await _body(request)
        if isinstance(data, JSONResponse):
            return data
        code_id = data.get("code_id")
        if set(data) - {"code_id"} or not isinstance(code_id, str) or not _CODE_ID.fullmatch(code_id):
            return _reply(400, {"error": "invalid"})
        return code_id

    async def revoke(request: Request) -> JSONResponse:
        code_id = await _code_id_body(request)
        if isinstance(code_id, JSONResponse):
            return code_id
        return await run_in_threadpool(_revoke, code_id)

    def _revoke(code_id: str) -> JSONResponse:
        at = store.utcnow_iso(clock)
        with write_lock:
            conn = store.connect(settings.db)
            try:
                conn.execute("BEGIN IMMEDIATE")  # revocation and audit row together
                try:
                    if not store.revoke_bazibo_code(conn, code_id, reason="manual", at=at, product=product):
                        conn.execute("ROLLBACK")
                        return _reply(409, {"error": "already-revoked"})
                    store.record_audit(
                        conn, at=at, credential=None, event=f"{product}-revoke",
                        detail=f"code_id={code_id}",
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        log.info("event=%s-admin-revoke code_id=%s", product, code_id)
        return _reply(200, {"code_id": code_id, "revoked": True})

    async def forget_devices(request: Request) -> JSONResponse:
        code_id = await _code_id_body(request)
        if isinstance(code_id, JSONResponse):
            return code_id
        return await run_in_threadpool(_forget, code_id)

    def _forget(code_id: str) -> JSONResponse:
        """A deletion request: the code's device rows go, nothing else (the
        purchase row and any revocation stay, so the code keeps working and
        a later activation counts as a new device)."""
        at = store.utcnow_iso(clock)
        with write_lock:
            conn = store.connect(settings.db)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not store.bazibo_code_id_issued(conn, code_id, product) and store.count_bazibo_devices(conn, code_id, product) == 0:
                        conn.execute("ROLLBACK")
                        return _reply(404, {"error": "unknown"})
                    n = store.delete_bazibo_device_rows(conn, code_id, None, product)
                    store.record_audit(
                        conn, at=at, credential=None, event=f"{product}-forget-devices",
                        detail=f"code_id={code_id} scope=all removed={n}",
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        log.info("event=%s-admin-forget-devices code_id=%s removed=%d", product, code_id, n)
        return _reply(200, {"code_id": code_id, "removed": n})

    app.add_api_route(base + "/mint", mint, methods=["POST"])
    app.add_api_route(base + "/revoke", revoke, methods=["POST"])
    if forget:
        app.add_api_route(base + "/forget-devices", forget_devices, methods=["POST"])


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    run: Callable[[FastAPI], None] | None = None,
) -> int:
    env = env if env is not None else os.environ
    try:
        host = env.get("NETNL_ADMIN_HOST", "").strip() or "127.0.0.1"
        port = _int_env(env, "NETNL_ADMIN_PORT", 8001)
        if port > 65535:
            raise SettingsError("NETNL_ADMIN_PORT must be at most 65535")
        # The facade's own loader, on purpose: the same refusal of a half
        # configuration, and the public-key cross-check of the signing key.
        settings = load(env)
        app = create_admin_app(settings, env)
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if run is not None:
        run(app)
        return 0

    import uvicorn

    from netnl.server import log_config

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uvicorn.run(app, host=host, port=port, log_config=log_config())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
