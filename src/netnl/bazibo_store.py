"""Codes for store buyers (Mark, 16 Dec 2026: "Straks moet een aankoop overal
onze apps kunnen vrijgeven, zolang het niet in strijd is met de T&C van de
stores"): the buyer of the full version in the Bazibo or Zirabo app (Google
Play, App Store) asks for the same BZB1 code a web buyer gets, to use on the
website and on other devices.

`POST /bazibo/store-claim`, from the app, with the store's proof only:

    {"store": "play",  "package": "<app id>", "product": "<id>", "token": "<purchaseToken>"}
    {"store": "apple", "bundle":  "<app id>", "product": "<id>", "transaction": "<id>"}

The purchase is checked with the store itself (`netnl.store_verify`), never
trusted from the app. Exactly one code per store order: the row in
`bazibo_issuance` is keyed on the order (`play:<orderId>`, or
`play:tok:<hash of the purchase token>` for an order without an id;
`apple:<originalTransactionId>`), and asking again re-derives the same code
(`netnl.bazibo`: deterministic). Replies, flat JSON for the app:
200 `{"code", "home"}` (the app the code was bought for); 400 `invalid` | `product`; 402 `not-paid`; 410 `refunded`;
429 `rate`; 502 `store` (the store could not be asked); 503 `off`.

A refunded or revoked store order revokes its code: at claim time when the
store says so, from `POST /bazibo/apple-notifications` (App Store Server
Notifications V2, `REFUND`/`REVOKE`; `REFUND_REVERSED` lifts it again), and
from Google's voided purchases (`netnl-admin bazibo store-voided`, a daily
CronJob).

Kept: the order key, the code id, timestamps; never the purchase token, an
email or anything about the user. Logged: the order key and code id.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from netnl import bazibo, bazibo_activation, store, store_verify
from netnl.demo import _client_ip_key
from netnl.settings import BaziboSettings, Settings, StoreClaimSettings

_logger = logging.getLogger("netnl.bazibo")

CLAIM_PATH = "/bazibo/store-claim"
APPLE_NOTIFY_PATH = "/bazibo/apple-notifications"
# The revocation reason of a code whose store order was refunded or revoked.
REFUND_REASON = "store-refund"
# A store order refunded before its code was ever asked for.
STORE_REFUNDED = "store-refunded"

# A purchase token is ~150-200 characters of [A-Za-z0-9._-]; the JSON body
# stays well under 2 KiB.
_MAX_BODY_BYTES = 2048
# App Store notifications are a JWS of a few KiB.
_MAX_NOTIFY_BYTES = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:\-]{16,1024}$")
_TRANSACTION_RE = re.compile(r"^[0-9]{1,24}$")
_APP_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_PRODUCT_RE = re.compile(r"^[A-Za-z0-9._]{1,100}$")


def _error(status: int, label: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": label}, status_code=status, headers=headers)


class _Invalid(Exception):
    pass


def parse_claim(raw: bytes) -> dict:
    """Exactly one of the two shapes above, strict (no other keys, strings
    of the right form). Raises `_Invalid`."""
    try:
        body = bazibo_activation.load_json_object(raw)
    except bazibo_activation._Invalid:
        raise _Invalid() from None
    store_name = body.get("store")
    if store_name == "play":
        keys, app_key, proof_key, proof_re = {"store", "package", "product", "token"}, "package", "token", _TOKEN_RE
    elif store_name == "apple":
        keys, app_key, proof_key, proof_re = (
            {"store", "bundle", "product", "transaction"}, "bundle", "transaction", _TRANSACTION_RE,
        )
    else:
        raise _Invalid()
    if set(body) != keys or not all(isinstance(body[k], str) for k in keys):
        raise _Invalid()
    if not _APP_ID_RE.fullmatch(body[app_key]) or not _PRODUCT_RE.fullmatch(body["product"]):
        raise _Invalid()
    if not proof_re.fullmatch(body[proof_key]):
        raise _Invalid()
    return {"store": store_name, "app": body[app_key], "product": body["product"], "proof": body[proof_key]}


# --- the issuance step ------------------------------------------------------------


def issue_store_code(
    conn: sqlite3.Connection, bz: BaziboSettings, sc: StoreClaimSettings, verdict: store_verify.Verdict,
    now: datetime, home: str = "bazibo",
) -> "tuple[str, str]":
    """One `BEGIN IMMEDIATE` step for a paid verdict. Returns (the code,
    its home app), or (`"refunded"`, "") when the order's code was revoked
    as refunded, or (`"cap"`, "") at `max_per_hour` new store codes in the
    last hour. A new code's home is `home`, the app the purchase was made
    in (Mark, 16 Dec 2026: 10 devices there, 3 in each other app of ours)."""
    product = bz.product
    now_iso = store.utcnow_iso(lambda: now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = store.find_bazibo_issuance(conn, verdict.key, product)
        if row is None and verdict.alt_key and verdict.alt_key != verdict.key:
            row = store.find_bazibo_issuance(conn, verdict.alt_key, product)
        if row is None:
            cutoff = store.utcnow_iso(lambda: now - timedelta(hours=1))
            if store.count_store_issuances_since(conn, cutoff, product) >= sc.max_per_hour:
                conn.execute("COMMIT")
                return "cap", ""
            code_id = bazibo.new_code_id().hex()
            created_at = now_iso
            store.insert_bazibo_issuance(
                conn, txn_id=verdict.key, code_id=code_id, state=store.BAZIBO_STORE,
                attempts=0, created_at=created_at, updated_at=now_iso, product=product,
            )
            if home != bz.apps[0]:
                store.set_issuance_home(conn, verdict.key, home, product)
            store.record_audit(
                conn, at=now_iso, credential=None, event=f"{product}-store-issue",
                detail=f"txn={verdict.key} code_id={code_id} home={home}",
            )
            _logger.info("event=%s-store-issued txn_id=%s code_id=%s", product, verdict.key, code_id)
        else:
            if not row["code_id"]:
                conn.execute("COMMIT")
                return "refunded", ""
            code_id, created_at = row["code_id"], row["created_at"]
            home = row["home"] or bz.apps[0]
            revoked = store.bazibo_revocation(conn, code_id, product)
            if revoked is not None and revoked["reason"] == REFUND_REASON:
                conn.execute("COMMIT")
                return "refunded", ""
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    # A code revoked for another reason (too many devices, by hand) is still
    # this order's one code: shown again, refused by the activation as before.
    code = bazibo.mint(
        bz.signing_seed, day=bazibo.day_from_iso(created_at), code_id=bytes.fromhex(code_id),
        fmt=bazibo.FORMATS[product],
    )
    return code, home


def revoke_store_order(
    conn: sqlite3.Connection, keys: "list[str] | tuple[str, ...]", now: datetime, *, source: str,
    product: str = "bazibo", tombstone: bool = False,
) -> str | None:
    """Revoke the code of the store order known by any of `keys` (refund,
    revocation). Returns the code id when it was revoked now, else None
    (no such order, or already revoked). `tombstone`: for an order without
    a code yet, write a row without a code id (state `store-refunded`), so
    a claim racing this refund later answers 410 instead of minting."""
    at = store.utcnow_iso(lambda: now)
    if tombstone and keys and keys[0] and not any(
        k and store.find_bazibo_issuance(conn, k, product) is not None for k in keys
    ):
        store.insert_bazibo_issuance(
            conn, txn_id=keys[0], code_id="", state=STORE_REFUNDED, attempts=0,
            created_at=at, updated_at=at, product=product,
        )
        store.record_audit(
            conn, at=at, credential=None, event=f"{product}-store-revoke",
            detail=f"txn={keys[0]} code_id= source={source}",
        )
        return None
    for key in keys:
        if not key:
            continue
        row = store.find_bazibo_issuance(conn, key, product)
        if row is None or not row["code_id"]:
            continue
        if store.revoke_bazibo_code(conn, row["code_id"], reason=REFUND_REASON, at=at, product=product):
            store.record_audit(
                conn, at=at, credential=None, event=f"{product}-store-revoke",
                detail=f"txn={key} code_id={row['code_id']} source={source}",
            )
            _logger.warning("event=%s-store-revoked txn_id=%s code_id=%s source=%s", product, key, row["code_id"], source)
            return row["code_id"]
        return None
    return None


def unrevoke_store_order(conn: sqlite3.Connection, key: str, now: datetime, *, product: str = "bazibo") -> bool:
    """`REFUND_REVERSED`: lift a refund revocation (never another kind)."""
    row = store.find_bazibo_issuance(conn, key, product)
    if row is None:
        return False
    if not row["code_id"]:
        # A refund reversed before any code was asked for: the order may claim again.
        conn.execute(
            f"DELETE FROM {store._tbl(product, 'issuance')} WHERE txn_id = ? AND code_id = '' AND state = ?",
            (key, STORE_REFUNDED),
        )
        return True
    revoked = store.bazibo_revocation(conn, row["code_id"], product)
    if revoked is None or revoked["reason"] != REFUND_REASON:
        return False
    store.unrevoke_bazibo_code(conn, row["code_id"], product)
    store.record_audit(
        conn, at=store.utcnow_iso(lambda: now), credential=None, event=f"{product}-store-unrevoke",
        detail=f"txn={key} code_id={row['code_id']}",
    )
    return True


# --- the claim ----------------------------------------------------------------------


class Checker:
    """The stores, for one app: the fetch, Google's token cache, Apple's
    roots and key. Built once in `register_routes`."""

    def __init__(self, sc: StoreClaimSettings, fetch: store_verify.Fetch, roots: tuple[bytes, ...]):
        self.sc = sc
        self.fetch = fetch
        self.roots = roots
        self.google = (
            store_verify.GoogleAuth(sc.play_service_account, fetch)
            if sc.play_service_account is not None else None
        )

    def configured(self, store_name: str) -> bool:
        if store_name == "play":
            return self.google is not None
        return self.sc.apple_key is not None

    def ours(self, claim: dict) -> bool:
        pairs = self.sc.play_products if claim["store"] == "play" else self.sc.apple_products
        return (claim["app"], claim["product"]) in pairs

    def check(self, claim: dict, now: datetime) -> store_verify.Verdict:
        if claim["store"] == "play":
            assert self.google is not None
            return store_verify.play_check(
                self.google, self.fetch, package=claim["app"], product=claim["product"],
                purchase_token=claim["proof"], allow_test=self.sc.play_allow_test,
            )
        return store_verify.apple_check(
            self.sc.apple_key, self.fetch, bundle=claim["app"], product=claim["product"],  # type: ignore[arg-type]
            transaction_id=claim["proof"], roots=self.roots, now=now,
            allow_sandbox=self.sc.apple_allow_sandbox,
        )


def _claim_blocking(settings: Settings, bz: BaziboSettings, checker: Checker, claim: dict, now: datetime) -> tuple[int, dict]:
    try:
        verdict = checker.check(claim, now)
    except store_verify.StoreUnavailable as exc:
        _logger.warning("event=bazibo-store-unavailable store=%s reason=%s", claim["store"], exc)
        return 502, {"error": "store"}
    if verdict.status == "product":
        return 400, {"error": "product"}
    if verdict.status == "test":
        _logger.info("event=bazibo-store-test-purchase store=%s", claim["store"])
        return 402, {"error": "not-paid"}
    if verdict.status == "not-paid":
        return 402, {"error": "not-paid"}
    conn = store.connect(settings.db)
    try:
        if verdict.status == "refunded":
            conn.execute("BEGIN IMMEDIATE")
            try:
                revoke_store_order(conn, [verdict.key, verdict.alt_key], now, source="claim", product=bz.product)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return 410, {"error": "refunded"}
        home = checker.sc.homes.get((claim["app"], claim["product"]), bz.apps[0])
        result, home = issue_store_code(conn, bz, checker.sc, verdict, now, home)
    finally:
        conn.close()
    if result == "refunded":
        return 410, {"error": "refunded"}
    if result == "cap":
        _logger.warning("event=bazibo-store-hourly-cap")
        return 429, {"error": "rate"}
    return 200, {"code": result, "home": home}


def register_routes(
    app: FastAPI, settings: Settings, *, fetch: store_verify.Fetch,
    roots: tuple[bytes, ...], clock: Callable[[], float] = time.monotonic,
) -> None:
    bz = settings.bazibo
    if bz is None or bz.store is None:
        return
    checker = Checker(bz.store, fetch, roots)
    sc = bz.store
    bazibo_activation.preflight(CLAIM_PATH, bz.allowed_origins, app)

    @app.post(CLAIM_PATH)
    async def store_claim(request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and origin not in bz.allowed_origins:
            return _error(403, "origin")
        key = "store:" + _client_ip_key(request, bz.client_ip_header)
        if not bazibo_activation._allow(key, sc.per_minute, clock()):
            return _error(429, "rate", {"Retry-After": "60"})
        body = await bazibo_activation.read_body(request, _MAX_BODY_BYTES)
        if body is None:
            return _error(400, "invalid")
        try:
            claim = parse_claim(body)
        except _Invalid:
            return _error(400, "invalid")
        if not checker.ours(claim):
            return _error(400, "product")
        if not checker.configured(claim["store"]):
            return _error(503, "off")
        status, reply = await run_in_threadpool(
            _claim_blocking, settings, bz, checker, claim, request.app.state.now()
        )
        return JSONResponse(reply, status_code=status)

    @app.post(APPLE_NOTIFY_PATH)
    async def apple_notification(request: Request) -> Response:
        # Apple sends a handful a day; anything faster from one address is
        # someone making us check certificates for nothing.
        key = "apple-notify:" + _client_ip_key(request, bz.client_ip_header)
        if not bazibo_activation._allow(key, 60, clock()):
            return _error(429, "rate", {"Retry-After": "60"})
        body = await bazibo_activation.read_body(request, _MAX_NOTIFY_BYTES)
        if body is None:
            return _error(400, "invalid")
        status, reply = await run_in_threadpool(
            handle_apple_notification, settings, bz, sc, body, roots, request.app.state.now()
        )
        return JSONResponse(reply, status_code=status)


# --- App Store Server Notifications V2 ------------------------------------------------

_REVOKING = ("REFUND", "REVOKE")


def handle_apple_notification(
    settings: Settings, bz: BaziboSettings, sc: StoreClaimSettings, raw: bytes,
    roots: tuple[bytes, ...], now: datetime,
) -> tuple[int, dict]:
    """400 for anything not signed by Apple; 200 for every signed
    notification (also the ones we do nothing with, so Apple does not
    retry them)."""
    try:
        body = bazibo_activation.load_json_object(raw)
        payload = store_verify.verify_apple_jws(body.get("signedPayload"), roots=roots, now=now)
    except (bazibo_activation._Invalid, store_verify.BadSignedData):
        return 400, {"error": "invalid"}
    kind = payload.get("notificationType")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    bundles = {b for b, _ in sc.apple_products}
    if data.get("bundleId") not in bundles or kind not in (*_REVOKING, "REFUND_REVERSED"):
        return 200, {"status": "ignored"}
    try:
        info = store_verify.verify_apple_jws(data.get("signedTransactionInfo"), roots=roots, now=now)
    except store_verify.BadSignedData:
        return 400, {"error": "invalid"}
    verdict = store_verify.apple_transaction_verdict(
        info, bundle=data["bundleId"], product=str(info.get("productId")), allow_sandbox=sc.apple_allow_sandbox,
    )
    if (data["bundleId"], info.get("productId")) not in sc.apple_products or not verdict.key:
        return 200, {"status": "ignored"}
    conn = store.connect(settings.db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if kind in _REVOKING:
                revoke_store_order(
                    conn, [verdict.key], now, source=f"apple-{kind.lower()}", product=bz.product, tombstone=True,
                )
            else:
                unrevoke_store_order(conn, verdict.key, now, product=bz.product)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return 200, {"status": "ok"}


# --- Google Play voided purchases (`netnl-admin bazibo store-voided`) -------------------


def sweep_play_voided(
    settings: Settings, now: datetime, fetch: store_verify.Fetch, *, days: int = 29,
) -> tuple[int, int, list[tuple[str, str]]]:
    """Every voided purchase of our Play apps in the last `days` (Google
    keeps 30 and refuses a `startTime` further back, so one day of margin): revoke the codes of those we issued one for. Returns (seen,
    revoked now, no access): the last lists, as (package, reason), the
    packages our service account cannot reach at all (no access granted
    in Play Console yet); those are skipped, not a failure. Any other
    failure on a package is skipped so the others are still swept; then
    `StoreUnavailable` is raised at the end, naming it, so the CronJob
    fails visibly. So is a sweep that reached no package at all (our
    credentials are more likely broken than every app unshared)."""
    bz = settings.bazibo
    assert bz is not None and bz.store is not None and bz.store.play_service_account is not None
    auth = store_verify.GoogleAuth(bz.store.play_service_account, fetch)
    start_ms = int((now - timedelta(days=days)).timestamp() * 1000)
    seen = revoked = 0
    conn = store.connect(settings.db)
    try:
        failed: list[str] = []
        no_access: list[tuple[str, str]] = []
        reached = 0
        for package in sorted({p for p, _ in bz.store.play_products}):
            try:
                voided = store_verify.play_voided(auth, fetch, package=package, start_ms=start_ms)
            except store_verify.StoreNoAccess as exc:
                no_access.append((package, str(exc)))
                continue
            except store_verify.StoreUnavailable as exc:
                failed.append(f"{package}: {exc}")
                continue
            reached += 1
            for item in voided:
                seen += 1
                keys = []
                order = item.get("orderId")
                if isinstance(order, str) and order:
                    keys.append(f"play:{order}")
                token = item.get("purchaseToken")
                if isinstance(token, str) and token:
                    keys.append(store_verify.play_token_key(token))
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if revoke_store_order(conn, keys, now, source="play-voided", product=bz.product):
                        revoked += 1
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
    finally:
        conn.close()
    if failed:
        raise store_verify.StoreUnavailable(f"swept {seen} voided, revoked {revoked}; failed " + "; ".join(failed))
    if no_access and not reached:
        raise store_verify.StoreUnavailable("no package could be reached: " + "; ".join(f"{p} ({r})" for p, r in no_access))
    return seen, revoked, no_access
