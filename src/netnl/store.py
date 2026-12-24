"""SQLite storage for the facade: credentials, requests, append-only audit.

Single file, WAL mode. All timestamps are `utcnow_iso()`-formatted strings
(fixed `+00:00` offset) so lexicographic comparison equals chronological
comparison. Every function that compares "now" against stored data accepts
an injectable `now` for tests.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
from datetime import date, datetime, timezone
from typing import Callable

from fastapi import Request

from internetnl_cli.client import is_valid_request_id

from netnl.errors import NetnlHTTPError

# Public (not `_`-prefixed): `netnl.demo` needs this set too, to answer a
# status poll for an already-terminal row straight from the store rather
# than re-contacting upstream for a result that cannot change any more
# (builder-review fix M2).
TERMINAL_STATUSES = {"done", "error", "cancelled"}

# A row reserved inside the atomic reserve-then-submit transaction (see
# `reserve_submission` in `limits.py`) before upstream has been contacted.
# Not a terminal status: it counts toward concurrency and is retrievable
# only by its owner (design.md, "Concurrency and storage").
RESERVING = "reserving"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS credentials (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    facade_id TEXT NOT NULL UNIQUE,
    upstream_id TEXT,
    credential_id INTEGER NOT NULL REFERENCES credentials(id),
    request_type TEXT NOT NULL,
    domain_count INTEGER NOT NULL,
    submitted_at TEXT NOT NULL,
    last_status TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_requests_credential_status
    ON requests (credential_id, last_status);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    credential TEXT,
    event TEXT NOT NULL,
    facade_id TEXT,
    domain_count INTEGER,
    -- Round-2 fix (findings 2 and 5): free-form, event-specific context —
    -- the HTTP route for an `auth-failure` event, or the original
    -- `submitted_at` for a `reserving-pruned` event — that does not need
    -- its own column per event type. Never holds a password or any other
    -- credential secret.
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_credential_event_at
    ON audit (credential, event, at);

-- openspec/changes/add-supporter-issuance: idempotency + delivery-state
-- tracking for the `POST /webhooks/bmc` bridge. Deliberately holds no
-- supporter PII (no email, no name) — see that change's design.md,
-- "Privacy and audit". `CREATE TABLE IF NOT EXISTS` is a no-op migration
-- against a database that already has this table, exactly like every
-- other table here.
CREATE TABLE IF NOT EXISTS supporter_issuance (
    id INTEGER PRIMARY KEY,
    txn_id TEXT NOT NULL UNIQUE,
    username TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_supporter_issuance_created_at
    ON supporter_issuance (created_at);

-- openspec/changes/add-bazibo-unlock: idempotency + delivery state for
-- Bazibo unlock codes minted from a BMC Extra purchase. Its own table, not
-- `supporter_issuance`: the two paths never share a row, so a transaction
-- id can never move a netnl credential row into a Bazibo one or back.
-- Holds no email and never the code itself — only the code id (the 10
-- random payload bytes, hex); the code is re-derived from it plus the
-- issued day (`created_at`) and the signing key when a retry re-sends it.
CREATE TABLE IF NOT EXISTS bazibo_issuance (
    id INTEGER PRIMARY KEY,
    txn_id TEXT NOT NULL UNIQUE,
    code_id TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bazibo_issuance_created_at
    ON bazibo_issuance (created_at);

-- Device count per code (`POST /bazibo/activate`). Only the code id, a
-- keyed SHA-256 of the browser's random device id, and first/last-seen
-- *dates* (no time of day). No IP, no user agent, no email. A device's
-- rank (accepted = among the first NETNL_BAZIBO_DEVICE_LIMIT rows for the
-- code, by `id`) is derived from insertion order, not stored.
CREATE TABLE IF NOT EXISTS bazibo_device (
    id INTEGER PRIMARY KEY,
    code_id TEXT NOT NULL,
    device_hash TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (code_id, device_hash)
);

-- Revoked code ids: automatic (NETNL_BAZIBO_AUTO_REVOKE_AT distinct
-- devices) or by hand (`netnl-admin bazibo revoke`).
CREATE TABLE IF NOT EXISTS bazibo_revoked (
    code_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    revoked_at TEXT NOT NULL
);

-- The watch on Bazibo issuance (`netnl-admin bazibo watch`, Mark 27 Nov
-- 2026: "geen zin in ad hoc oplossingen"): one row per transaction that
-- qualified for a code, written before anything else is tried (so a
-- failure that writes no issuance row is still seen), and the moment an
-- alert went out for it (alert once). The transaction id and two
-- timestamps; no email, no code.
CREATE TABLE IF NOT EXISTS bazibo_watch (
    txn_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL,
    alerted_at TEXT
);

-- Nines web unlock codes (MWest2020/nines #50 and #82, Mark 15 Dec 2026):
-- the same four tables as Bazibo's, of the same shape and the same privacy
-- (a code id, a keyed hash of a random device id, dates; never an email, a
-- code, an IP), so a Nines row can never touch a Bazibo one.
CREATE TABLE IF NOT EXISTS nines_issuance (
    id INTEGER PRIMARY KEY,
    txn_id TEXT NOT NULL UNIQUE,
    code_id TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_nines_issuance_created_at
    ON nines_issuance (created_at);

CREATE TABLE IF NOT EXISTS nines_device (
    id INTEGER PRIMARY KEY,
    code_id TEXT NOT NULL,
    device_hash TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (code_id, device_hash)
);

CREATE TABLE IF NOT EXISTS nines_revoked (
    code_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    revoked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nines_watch (
    txn_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL,
    alerted_at TEXT
);

-- Device retention (COPPA 16 CFR 312.10; Mark, 24 Dec 2026): `prune`
-- deletes a `<product>_device` row once it has had no activity for
-- DEVICE_RETENTION_MONTHS. The activations those rows carried are added
-- here per code id, so the count toward auto-revoke
-- (`total_activations`) is the same before and after a purge: deleting
-- a row frees a device slot and changes nothing else. A code id and a
-- number; no device fingerprint, no date.
CREATE TABLE IF NOT EXISTS bazibo_device_purged (
    code_id TEXT PRIMARY KEY,
    activations INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS nines_device_purged (
    code_id TEXT PRIMARY KEY,
    activations INTEGER NOT NULL
);
"""

# Valid values for `supporter_issuance.state` (openspec/changes/
# add-supporter-issuance, D3): `pending` immediately after the atomic
# mint-and-persist step, before mail is attempted; `delivered` once mail
# succeeds; `undeliverable` for a qualifying donation with no usable
# recipient (no credential is ever minted for this state); `failed` after a
# mail attempt fails (the credential just minted for that attempt is
# revoked in the same step).
SUPPORTER_PENDING = "pending"
SUPPORTER_DELIVERED = "delivered"
SUPPORTER_UNDELIVERABLE = "undeliverable"
SUPPORTER_FAILED = "failed"

_CREATE_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS audit_no_update
BEFORE UPDATE ON audit
BEGIN
    SELECT RAISE(ABORT, 'audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_no_delete
BEFORE DELETE ON audit
BEGIN
    SELECT RAISE(ABORT, 'audit is append-only');
END;
"""


def utcnow_iso(now: Callable[[], datetime] | None = None) -> str:
    moment = now() if now is not None else datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | pathlib.Path, *, allow_cross_thread: bool = False) -> sqlite3.Connection:
    """Open one connection to the database file.

    Round-1 fix (B1): callers MUST open one of these per request and close
    it when done (see `get_conn` below) — never share a connection across
    *requests*. That rule is about sharing a connection between independent
    requests/tenants and is unaffected by `allow_cross_thread` below — see
    that parameter's docstring for the distinct, narrower thing it relaxes.

    `allow_cross_thread` (round-4 fix, N1) defaults to `False`, i.e.
    sqlite3's own safe default `check_same_thread=True`. Every caller
    *except* `get_conn` (admin.py, the schema-migration connection in
    api.py's `create_app`, retention/prune, and every test that opens its
    own inspection connection) opens a connection and uses it entirely from
    the one thread that opened it — no threadpool involved — so the
    strict default is exactly right for them and must stay that way: this
    parameter exists to be passed `True` from exactly one call site
    (`get_conn`), never from a connection any of these other callers hand
    out or share.

    Why `get_conn` needs it: FastAPI resolves a sync generator dependency
    (`get_conn` is one) by running its body up to `yield` inside one
    `run_in_threadpool` call; the sync route handler and any other sync
    `Depends` that receive the yielded connection (e.g.
    `auth.authenticate`) run inside a *separate* `run_in_threadpool` call;
    the generator's cleanup after the response runs inside a third. Each of
    those three can land on a different real OS worker thread from
    anyio's threadpool — `TestClient` does not reproduce this (its portal
    serialises the dispatch), but a real uvicorn server does. With
    `check_same_thread=True` (the default `connect()` still uses
    everywhere else), using the connection from a worker thread other than
    the one that opened it raises sqlite3's `ProgrammingError`, surfaced to
    the caller as a generic 500 — measured on a real uvicorn server: 0
    failures at 2 concurrent requests, 14/24 at 4, 85/96 at 16 (see
    `tests/netnl/test_netnl_real_server.py`).

    This is safe to relax *only* for this one connection, and only because
    of what "cross-thread" means here: the connection is still never used
    by two threads *at the same time* — FastAPI always finishes one
    `run_in_threadpool` call (and, with it, whatever use it made of the
    connection) before starting the next one for the *same* request, so
    uses are sequential, just not thread-affine. That is a fundamentally
    different shape from the case the round-1 comment above forbids — one
    connection genuinely *shared and used concurrently across multiple
    requests* — which is what reintroduced the statement-cache/cursor-
    interleaving cross-tenant leak that fix closed. `allow_cross_thread`
    must never be set on a connection more than one request could ever
    touch.
    """
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Round-1 fix (m8): create the file mode 0600 (owner-only) before any
    # data is written — it holds password hashes, the id-map and the audit
    # trail. `os.open`'s mode only takes effect when the file is actually
    # created; opening an existing file leaves its mode untouched.
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    conn = sqlite3.connect(
        str(path), isolation_level=None, check_same_thread=not allow_cross_thread
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Reviewer-minor (round-2): under write contention (two credentials'
    # `BEGIN IMMEDIATE` reservation transactions overlapping), SQLite's
    # default busy behaviour is to fail immediately with SQLITE_BUSY, which
    # would otherwise surface as a spurious 500 instead of the connection
    # simply waiting its turn for the (very short-lived) write lock. 5000ms
    # comfortably covers a reservation transaction's lifetime.
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def get_conn(request: Request):
    """FastAPI dependency: one connection per request, closed when the
    request is done. Multiple `Depends(get_conn)` in the same request
    (directly, or via `auth.authenticate`) resolve to the very same
    connection — FastAPI caches dependencies per request — so this is still
    exactly one connection, never a connection shared across requests
    (design.md, "Concurrency and storage").

    Round-4 fix (N1): opened with `allow_cross_thread=True` — the
    dependency's `yield`, the route handler that uses the connection, and
    this generator's own cleanup can each run on a different real worker
    thread (see `connect`'s docstring for exactly why that is safe here,
    and only here). Without this, a real (non-`TestClient`) uvicorn server
    under concurrent load intermittently raised sqlite3's
    `ProgrammingError` as a generic 500 the instant two of those three
    steps landed on different threads.
    """
    conn = connect(request.app.state.settings.db, allow_cross_thread=True)
    try:
        yield conn
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent: safe to call on every startup."""
    conn.executescript(_SCHEMA)
    _ensure_audit_detail_column(conn)
    for product in UNLOCK_PRODUCTS:
        _ensure_device_columns(conn, product)
        _ensure_column(conn, _tbl(product, "issuance"), "home", "TEXT")
    conn.executescript(_CREATE_TRIGGERS)


# Columns added to `<product>_device` for one code in several apps and the
# self-service "forget devices" (Mark, 16 Dec 2026: Bazibo 10, Zirabo 10 per
# code, auto-revoke at 50 activations in all): which app counted the device
# (the product's own name for every row from before), the *date* the device
# was forgotten (NULL while it counts), and how often it was activated (1,
# plus one for every return after being forgotten). Added in place, like
# `audit.detail`, and safe against two processes migrating at once.
_DEVICE_COLUMNS = (
    ("app", "TEXT NOT NULL DEFAULT '{product}'"),
    ("forgotten_on", "TEXT"),
    ("activations", "INTEGER NOT NULL DEFAULT 1"),
)


def _ensure_device_columns(conn: sqlite3.Connection, product: str) -> None:
    for name, decl in _DEVICE_COLUMNS:
        _ensure_column(conn, _tbl(product, "device"), name, decl.format(product=product))


def _ensure_column(conn: sqlite3.Connection, table: str, name: str, decl: str) -> None:
    """Add a column in place once; a concurrent migration that won the
    race is fine (see `_ensure_audit_detail_column`). `table`, `name` and
    `decl` come from this module only, never from input.

    `<product>_issuance.home` (Mark, 16 Dec 2026): the app a code was
    bought for. NULL for every code from before and for web purchases:
    the product's own app (Bazibo). A Zirabo store purchase writes
    `zirabo`. A code may be used on more devices in its home app than in
    our other apps (`NETNL_BAZIBO_APP_LIMITS`)."""
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if name in columns:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    except sqlite3.OperationalError:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if name not in columns:
            raise


def code_home(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> str | None:
    """The home app recorded for a code id, or None (the product's own)."""
    row = conn.execute(
        f"SELECT home FROM {_tbl(product, 'issuance')} WHERE code_id = ? AND home IS NOT NULL LIMIT 1",
        (code_id,),
    ).fetchone()
    return row["home"] if row is not None else None


def set_issuance_home(conn: sqlite3.Connection, txn_id: str, home: str, product: str = "bazibo") -> None:
    conn.execute(f"UPDATE {_tbl(product, 'issuance')} SET home = ? WHERE txn_id = ?", (home, txn_id))


def _ensure_audit_detail_column(conn: sqlite3.Connection) -> None:
    """`CREATE TABLE IF NOT EXISTS` above is a no-op against a database
    created before the `detail` column existed — this adds it to an
    existing `audit` table, once, so an operator upgrading in place does
    not need a manual migration step.

    Round-3 fix (security-L2): `migrate()` runs on every process startup
    (see `api.py`), so two processes starting at once can both see
    `detail` missing and both attempt the `ALTER`; SQLite lets only one
    through and raises `OperationalError` (typically "duplicate column
    name") for the other. Re-checking `PRAGMA table_info` after a caught
    `OperationalError` distinguishes that harmless race (the column is now
    there — someone else's `ALTER` won) from a genuine failure (the column
    is still missing — re-raise).
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit)")}
    if "detail" in columns:
        return
    try:
        conn.execute("ALTER TABLE audit ADD COLUMN detail TEXT")
    except sqlite3.OperationalError:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit)")}
        if "detail" not in columns:
            raise


# --- audit -------------------------------------------------------------

def record_audit(
    conn: sqlite3.Connection,
    *,
    at: str,
    credential: str | None,
    event: str,
    facade_id: str | None = None,
    domain_count: int | None = None,
    detail: str | None = None,
) -> None:
    """The single-row path for writing to `audit`.

    (The prune path in `retention.py` deletes old rows via a dedicated,
    trigger-suspending transaction — see design.md's audit section.
    `netnl.auth._write_auth_failure_batch` is the one other sanctioned
    writer: it batches many aggregated auth-failure rows into a single
    `executemany` INSERT rather than one call per row here, for the same
    column set and append-only guarantees — see design.md, "Audit".)
    """
    conn.execute(
        "INSERT INTO audit (at, credential, event, facade_id, domain_count, detail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (at, credential, event, facade_id, domain_count, detail),
    )


# --- requests ------------------------------------------------------------

def insert_request(
    conn: sqlite3.Connection,
    *,
    facade_id: str,
    upstream_id: str,
    credential_id: int,
    request_type: str,
    domain_count: int,
    submitted_at: str,
    last_status: str,
) -> None:
    conn.execute(
        "INSERT INTO requests "
        "(facade_id, upstream_id, credential_id, request_type, domain_count, "
        " submitted_at, last_status, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            facade_id,
            upstream_id,
            credential_id,
            request_type,
            domain_count,
            submitted_at,
            last_status,
        ),
    )


def insert_reserving_request(
    conn: sqlite3.Connection,
    *,
    facade_id: str,
    credential_id: int,
    request_type: str,
    domain_count: int,
    submitted_at: str,
) -> None:
    """Round-1 fix (B2): the "reserve" half of reserve-then-submit — issued
    inside the caller's `BEGIN IMMEDIATE` transaction, before upstream is
    ever contacted. `upstream_id` is NULL until `finalize_reservation`.
    """
    conn.execute(
        "INSERT INTO requests "
        "(facade_id, upstream_id, credential_id, request_type, domain_count, "
        " submitted_at, last_status, finished_at) "
        "VALUES (?, NULL, ?, ?, ?, ?, ?, NULL)",
        (facade_id, credential_id, request_type, domain_count, submitted_at, RESERVING),
    )


def finalize_reservation(
    conn: sqlite3.Connection, facade_id: str, *, upstream_id: str, status: str
) -> None:
    """The "submit" half: called after upstream accepted the request,
    outside the reservation transaction/lock."""
    conn.execute(
        "UPDATE requests SET upstream_id = ?, last_status = ? WHERE facade_id = ?",
        (upstream_id, status, facade_id),
    )


def get_request(conn: sqlite3.Connection, facade_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM requests WHERE facade_id = ?", (facade_id,)
    ).fetchone()
    return row


def get_request_for_credential(
    conn: sqlite3.Connection, facade_id: str, credential_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM requests WHERE facade_id = ? AND credential_id = ?",
        (facade_id, credential_id),
    ).fetchone()


def owned_request_or_404(
    conn: sqlite3.Connection, facade_id: str, credential_id: int
) -> sqlite3.Row:
    """A foreign or malformed id is indistinguishable from an unknown one —
    both are the same 404, so credential B can never tell credential A's
    request exists (design.md, "Tenant isolation").

    Shared by every owner-scoped route: the authenticated v2 subset
    (`GET /requests/{id}`, `GET /requests/{id}/results`) and the anonymous
    demo family (`GET /demo/requests/{id}`, `GET
    /demo/requests/{id}/results`, scoped to the demo credential) both call
    this — lifted here, unchanged in behaviour, from what was previously a
    private helper in `api.py`.
    """
    if is_valid_request_id(facade_id):
        row = get_request_for_credential(conn, facade_id, credential_id)
        if row is not None:
            return row
    raise NetnlHTTPError(404, "unknown-request", "this request_id does not exist for the user")


def update_status(
    conn: sqlite3.Connection,
    facade_id: str,
    status: str,
    finished_at: str | None,
) -> None:
    conn.execute(
        "UPDATE requests SET last_status = ?, finished_at = ? WHERE facade_id = ?",
        (status, finished_at, facade_id),
    )


def non_terminal_requests(conn: sqlite3.Connection, credential_id: int) -> list[sqlite3.Row]:
    placeholders = ",".join("?" for _ in TERMINAL_STATUSES)
    rows = conn.execute(
        f"SELECT * FROM requests WHERE credential_id = ? "
        f"AND last_status NOT IN ({placeholders})",
        (credential_id, *sorted(TERMINAL_STATUSES)),
    ).fetchall()
    return list(rows)


def count_submits_since(conn: sqlite3.Connection, credential: str, cutoff_iso: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM audit WHERE credential = ? AND event = 'submit' AND at >= ?",
        (credential, cutoff_iso),
    ).fetchone()
    return int(row["n"])


# --- credentials -----------------------------------------------------------

def add_credential(
    conn: sqlite3.Connection,
    *,
    username: str,
    password_hash: str,
    salt: str,
    created_at: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO credentials (username, password_hash, salt, created_at, revoked_at) "
        "VALUES (?, ?, ?, ?, NULL)",
        (username, password_hash, salt, created_at),
    )
    return int(cur.lastrowid)


def revoke_credential(conn: sqlite3.Connection, username: str, revoked_at: str) -> bool:
    cur = conn.execute(
        "UPDATE credentials SET revoked_at = ? WHERE username = ? AND revoked_at IS NULL",
        (revoked_at, username),
    )
    return cur.rowcount > 0


def reissue_credential(
    conn: sqlite3.Connection, username: str, *, password_hash: str, salt: str
) -> bool:
    """Builder-review fix (S6=B3): re-key an *existing* row in place — a
    fresh password/salt and `revoked_at` cleared — rather than requiring a
    brand new row. Unlike `add_credential`, this works whether the row is
    currently revoked or not: it is the operator's one lever to turn a
    kill-switched surface (`netnl-admin user revoke ...`) back on without
    running into `add`'s own "user already exists" refusal. Returns `False`
    when no row with this username exists at all (nothing to reissue).
    """
    cur = conn.execute(
        "UPDATE credentials SET password_hash = ?, salt = ?, revoked_at = NULL "
        "WHERE username = ?",
        (password_hash, salt, username),
    )
    return cur.rowcount > 0


def list_credentials(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM credentials ORDER BY username").fetchall())


def find_credential(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM credentials WHERE username = ?", (username,)
    ).fetchone()


# --- supporter issuance (openspec/changes/add-supporter-issuance) ----------


def find_issuance(conn: sqlite3.Connection, txn_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM supporter_issuance WHERE txn_id = ?", (txn_id,)
    ).fetchone()


def insert_issuance(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    username: str,
    state: str,
    attempts: int,
    created_at: str,
    updated_at: str,
) -> None:
    conn.execute(
        "INSERT INTO supporter_issuance "
        "(txn_id, username, state, attempts, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (txn_id, username, state, attempts, created_at, updated_at),
    )


def update_issuance(
    conn: sqlite3.Connection,
    txn_id: str,
    *,
    username: str,
    state: str,
    attempts: int,
    updated_at: str,
    expected_username: str | None = None,
) -> bool:
    """Updates an existing row in place — used both for a takeover (fresh
    `username`, `state` reset to `pending`) and for recording a mail
    outcome (`state`/`attempts` change, `username` normally unchanged).
    `created_at` is never touched: it always reflects when this transaction
    id was first seen. Returns whether a row was actually updated
    (`cur.rowcount > 0`).

    `expected_username` (security review fix, B1(b)): when given, the
    `WHERE` clause also requires the row's *current* `username` to still
    match it — a conditional compare-and-swap, not a blind overwrite. Used
    by `netnl.supporter._record_delivery_outcome` to record a mail
    attempt's outcome only if nothing has taken this transaction's row over
    in the meantime (its `username` would then differ); if the update
    matches zero rows, the caller can tell its own write lost that race
    and must not have blindly overwritten a newer takeover's state. See
    that function's docstring for the concurrency bug this closes.
    """
    if expected_username is not None:
        cur = conn.execute(
            "UPDATE supporter_issuance SET username = ?, state = ?, attempts = ?, "
            "updated_at = ? WHERE txn_id = ? AND username = ?",
            (username, state, attempts, updated_at, txn_id, expected_username),
        )
    else:
        cur = conn.execute(
            "UPDATE supporter_issuance SET username = ?, state = ?, attempts = ?, "
            "updated_at = ? WHERE txn_id = ?",
            (username, state, attempts, updated_at, txn_id),
        )
    return cur.rowcount > 0


def count_issuances_since(conn: sqlite3.Connection, cutoff_iso: str) -> int:
    """The number of distinct BMC transactions that started an issuance
    attempt within the window — a retry of an existing row (`update_
    issuance` above) never changes `created_at`, so it is counted exactly
    once here regardless of how many times it is retried.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM supporter_issuance WHERE created_at >= ?",
        (cutoff_iso,),
    ).fetchone()
    return int(row["n"])


# --- Bazibo unlock codes (openspec/changes/add-bazibo-unlock) ---------------
# `bazibo_issuance.state` reuses the SUPPORTER_* state names above, plus one
# of its own: `shown`, a row the claim page (`GET /bazibo/claim`, design.md
# D14) wrote for a paid Checkout Session before its webhook arrived. The code
# is on the buyer's screen but no mail has gone out yet; the webhook (or a
# hand issue) takes the row over like a `failed` one and mails the same code.
BAZIBO_SHOWN = "shown"

# The products whose unlock codes this facade issues and counts (Nines #50,
# #82: Mark, 15 Dec 2026). Each has its own four tables of the same shape
# (`<product>_issuance`, `_device`, `_revoked`, `_watch`), so a Nines row can
# never touch a Bazibo one; every function below takes `product` and defaults
# to Bazibo, whose SQL is unchanged. The table name comes from this fixed
# list only, never from input.
UNLOCK_PRODUCTS = ("bazibo", "nines")
_UNLOCK_TABLES = ("issuance", "device", "revoked", "watch", "device_purged")


def _tbl(product: str, kind: str) -> str:
    if product not in UNLOCK_PRODUCTS or kind not in _UNLOCK_TABLES:
        raise ValueError(f"unknown unlock table: {product!r} {kind!r}")
    return f"{product}_{kind}"


def find_bazibo_issuance(conn: sqlite3.Connection, txn_id: str, product: str = "bazibo") -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM {_tbl(product, 'issuance')} WHERE txn_id = ?", (txn_id,)
    ).fetchone()


def insert_bazibo_issuance(
    conn: sqlite3.Connection,
    *,
    txn_id: str,
    code_id: str,
    state: str,
    attempts: int,
    created_at: str,
    updated_at: str,
    product: str = "bazibo",
) -> None:
    conn.execute(
        f"INSERT INTO {_tbl(product, 'issuance')} "
        "(txn_id, code_id, state, attempts, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (txn_id, code_id, state, attempts, created_at, updated_at),
    )


def update_bazibo_issuance(
    conn: sqlite3.Connection,
    txn_id: str,
    *,
    state: str,
    attempts: int,
    updated_at: str,
    expected_attempts: int | None = None,
    product: str = "bazibo",
) -> bool:
    """`code_id` and `created_at` are never changed: a retry re-sends the
    same code. `expected_attempts` makes an outcome write conditional on no
    takeover having happened since this attempt started (compare-and-swap,
    the same idea as `update_issuance`'s `expected_username`).
    """
    if expected_attempts is not None:
        cur = conn.execute(
            f"UPDATE {_tbl(product, 'issuance')} SET state = ?, attempts = ?, updated_at = ? "
            "WHERE txn_id = ? AND attempts = ?",
            (state, attempts, updated_at, txn_id, expected_attempts),
        )
    else:
        cur = conn.execute(
            f"UPDATE {_tbl(product, 'issuance')} SET state = ?, attempts = ?, updated_at = ? "
            "WHERE txn_id = ?",
            (state, attempts, updated_at, txn_id),
        )
    return cur.rowcount > 0


def set_bazibo_issuance_code_id(conn: sqlite3.Connection, txn_id: str, code_id: str, product: str = "bazibo") -> None:
    """Only for a row that has none yet (an `undeliverable` row taken over
    by a manual issue); never replaces an existing code id."""
    conn.execute(
        f"UPDATE {_tbl(product, 'issuance')} SET code_id = ? WHERE txn_id = ? AND code_id = ''",
        (code_id, txn_id),
    )


def bazibo_session_rows(conn: sqlite3.Connection, txn_id: str, product: str = "bazibo") -> list[sqlite3.Row]:
    """The row for `txn_id` plus its hand resends (`<txn_id>-resend<N>`,
    runbook bazibo-nl "Bounces"), newest first. `txn_id` must not contain
    GLOB metacharacters (`*?[`); the claim page only passes a validated
    `cs_...` session id."""
    if any(ch in txn_id for ch in "*?[]"):
        raise ValueError("txn_id contains GLOB metacharacters")
    return conn.execute(
        f"SELECT * FROM {_tbl(product, 'issuance')} WHERE txn_id = ? OR txn_id GLOB ? "
        "ORDER BY created_at DESC, id DESC",
        (txn_id, txn_id + "-resend[0-9]*"),
    ).fetchall()


# `bazibo_issuance.txn_id` prefix reserved for `netnl-admin-serve`. External
# transaction ids (BMC webhook, poller, `mint --ref`) never start with it:
# `bazibo_issuance._process` refuses them (they would escape the buyers' cap
# below and eat the admin caps).
ADMIN_TXN_PREFIX = "admin-"


# `bazibo_issuance.txn_id` prefixes of codes for a store purchase
# (`netnl.bazibo_store`): `play:<orderId>`, `play:tok:<hash>` and
# `apple:<originalTransactionId>`. Like `admin-`, refused as an external
# transaction id, and counted against their own hourly cap, not the buyers'.
STORE_TXN_PREFIXES = ("play:", "apple:")


def count_bazibo_issuances_since(conn: sqlite3.Connection, cutoff_iso: str, product: str = "bazibo") -> int:
    """The buyers' hourly cap (`NETNL_SUPPORTER_MAX_PER_HOUR`). Codes minted
    through `netnl-admin-serve` (`admin-*`) and codes for a store purchase
    (`play:*`, `apple:*`) have their own caps and never count here, so
    neither can block a paying web buyer."""
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'issuance')} WHERE created_at >= ? "
        "AND txn_id NOT GLOB ? AND txn_id NOT GLOB ? AND txn_id NOT GLOB ?",
        (cutoff_iso, ADMIN_TXN_PREFIX + "*", *(p + "*" for p in STORE_TXN_PREFIXES)),
    ).fetchone()
    return int(row["n"])


def count_store_issuances_since(conn: sqlite3.Connection, cutoff_iso: str, product: str = "bazibo") -> int:
    """Codes for store purchases minted at or after `cutoff_iso`
    (`NETNL_BAZIBO_STORE_MAX_PER_HOUR`)."""
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'issuance')} WHERE created_at >= ? "
        "AND (txn_id GLOB ? OR txn_id GLOB ?)",
        (cutoff_iso, *(p + "*" for p in STORE_TXN_PREFIXES)),
    ).fetchone()
    return int(row["n"])


def count_admin_bazibo_issuances_since(
    conn: sqlite3.Connection, prefix: str, cutoff_iso: str, product: str = "bazibo"
) -> int:
    """Codes minted through `netnl-admin-serve` (`txn_id` starting with
    `prefix`) at or after `cutoff_iso`: its hourly and daily cap, counted
    from the database so a restart does not reset it."""
    if not prefix or any(ch in prefix for ch in "*?[]"):
        raise ValueError("prefix must be non-empty, without GLOB metacharacters")
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'issuance')} WHERE txn_id GLOB ? AND created_at >= ?",
        (prefix + "*", cutoff_iso),
    ).fetchone()
    return int(row["n"])


def bazibo_revocation(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM {_tbl(product, 'revoked')} WHERE code_id = ?", (code_id,)
    ).fetchone()


def revoke_bazibo_code(conn: sqlite3.Connection, code_id: str, *, reason: str, at: str, product: str = "bazibo") -> bool:
    cur = conn.execute(
        f"INSERT OR IGNORE INTO {_tbl(product, 'revoked')} (code_id, reason, revoked_at) VALUES (?, ?, ?)",
        (code_id, reason, at),
    )
    return cur.rowcount > 0


def unrevoke_bazibo_code(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> bool:
    cur = conn.execute(f"DELETE FROM {_tbl(product, 'revoked')} WHERE code_id = ?", (code_id,))
    return cur.rowcount > 0


def find_bazibo_device(conn: sqlite3.Connection, code_id: str, device_hash: str, product: str = "bazibo") -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT id, first_seen, last_seen FROM {_tbl(product, 'device')} WHERE code_id = ? AND device_hash = ?",
        (code_id, device_hash),
    ).fetchone()


def insert_bazibo_device(conn: sqlite3.Connection, code_id: str, device_hash: str, day: str, product: str = "bazibo") -> int:
    cur = conn.execute(
        f"INSERT INTO {_tbl(product, 'device')} (code_id, device_hash, first_seen, last_seen) VALUES (?, ?, ?, ?)",
        (code_id, device_hash, day, day),
    )
    return int(cur.lastrowid)


def touch_bazibo_device(conn: sqlite3.Connection, row_id: int, day: str, product: str = "bazibo") -> None:
    conn.execute(f"UPDATE {_tbl(product, 'device')} SET last_seen = ? WHERE id = ?", (day, row_id))


def count_bazibo_devices(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> int:
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'device')} WHERE code_id = ?", (code_id,)
    ).fetchone()
    return int(row["n"])


def count_bazibo_device_rows(
    conn: sqlite3.Connection, code_id: str, device_hash: str | None = None, product: str = "bazibo"
) -> int:
    """Rows `delete_bazibo_device_rows` would remove: all of a code's
    devices, or only the one with `device_hash`."""
    if device_hash is None:
        return count_bazibo_devices(conn, code_id, product)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'device')} WHERE code_id = ? AND device_hash = ?",
        (code_id, device_hash),
    ).fetchone()
    return int(row["n"])


def delete_bazibo_device_rows(
    conn: sqlite3.Connection, code_id: str, device_hash: str | None = None, product: str = "bazibo"
) -> int:
    """`netnl-admin bazibo forget-devices`: delete a code's device rows (or
    the one with `device_hash`) and nothing else. `bazibo_issuance` and
    `bazibo_revoked` are not touched, so the code stays valid (or revoked)
    and a later activation counts as a new device. Forgetting all devices
    also clears the code's retention carry (`<product>_device_purged`), so
    the count toward auto-revoke starts again as after any full forget."""
    if device_hash is None:
        cur = conn.execute(f"DELETE FROM {_tbl(product, 'device')} WHERE code_id = ?", (code_id,))
        conn.execute(f"DELETE FROM {_tbl(product, 'device_purged')} WHERE code_id = ?", (code_id,))
    else:
        cur = conn.execute(
            f"DELETE FROM {_tbl(product, 'device')} WHERE code_id = ? AND device_hash = ?",
            (code_id, device_hash),
        )
    return int(cur.rowcount)


# --- one code, several apps; self-service forget (Mark, 16 Dec 2026) ---------
# A device row belongs to one app; it counts while `forgotten_on` is NULL.
# Accepted iff its rank among the code's counting rows *of its app* (by `id`)
# is within the limit. The abuse cap counts every activation ever
# (`SUM(activations)`, forgotten rows included), so forgetting frees a slot
# in an app but never resets the road to auto-revoke.


def find_app_device(conn: sqlite3.Connection, code_id: str, device_hash: str, product: str = "bazibo") -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT id, app, first_seen, last_seen, forgotten_on, activations FROM {_tbl(product, 'device')} "
        "WHERE code_id = ? AND device_hash = ?",
        (code_id, device_hash),
    ).fetchone()


def insert_app_device(
    conn: sqlite3.Connection, code_id: str, device_hash: str, day: str, app: str, product: str = "bazibo"
) -> int:
    cur = conn.execute(
        f"INSERT INTO {_tbl(product, 'device')} (code_id, device_hash, first_seen, last_seen, app) "
        "VALUES (?, ?, ?, ?, ?)",
        (code_id, device_hash, day, day, app),
    )
    return int(cur.lastrowid)


def return_app_device(conn: sqlite3.Connection, row_id: int, day: str, product: str = "bazibo") -> int:
    """A forgotten device activates again: it counts again, as one more
    activation, and joins the end of its app's queue (the row is written
    anew, so it gets a new `id`). Returns the new row id."""
    t = _tbl(product, "device")
    old = conn.execute(
        f"SELECT code_id, device_hash, first_seen, app, activations FROM {t} WHERE id = ?", (row_id,)
    ).fetchone()
    conn.execute(f"DELETE FROM {t} WHERE id = ?", (row_id,))
    cur = conn.execute(
        f"INSERT INTO {t} (code_id, device_hash, first_seen, last_seen, app, forgotten_on, activations) "
        "VALUES (?, ?, ?, ?, ?, NULL, ?)",
        (old["code_id"], old["device_hash"], old["first_seen"], day, old["app"], old["activations"] + 1),
    )
    return int(cur.lastrowid)


def total_activations(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> int:
    """Every activation of this code so far: its device rows, plus those
    of rows the device retention purged (`purge_stale_devices`)."""
    row = conn.execute(
        f"SELECT COALESCE(SUM(activations), 0) AS n FROM {_tbl(product, 'device')} WHERE code_id = ?",
        (code_id,),
    ).fetchone()
    purged = conn.execute(
        f"SELECT activations FROM {_tbl(product, 'device_purged')} WHERE code_id = ?", (code_id,)
    ).fetchone()
    return int(row["n"]) + (int(purged["activations"]) if purged is not None else 0)


def count_app_devices(conn: sqlite3.Connection, code_id: str, app: str, product: str = "bazibo") -> int:
    """Devices that count for this code in this app (not forgotten)."""
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'device')} "
        "WHERE code_id = ? AND app = ? AND forgotten_on IS NULL",
        (code_id, app),
    ).fetchone()
    return int(row["n"])


def app_device_rank(conn: sqlite3.Connection, code_id: str, app: str, row_id: int, product: str = "bazibo") -> int:
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'device')} "
        "WHERE code_id = ? AND app = ? AND forgotten_on IS NULL AND id <= ?",
        (code_id, app, row_id),
    ).fetchone()
    return int(row["n"])


def forget_app_devices(
    conn: sqlite3.Connection, code_id: str, app: str, day: str, *,
    except_id: int | None = None, only_id: int | None = None, product: str = "bazibo",
) -> int:
    """Mark devices of this code in this app forgotten (dated `day`): all
    but `except_id`, or only `only_id`. Returns how many."""
    sql = (
        f"UPDATE {_tbl(product, 'device')} SET forgotten_on = ? "
        "WHERE code_id = ? AND app = ? AND forgotten_on IS NULL"
    )
    params: list = [day, code_id, app]
    if only_id is not None:
        sql += " AND id = ?"
        params.append(only_id)
    elif except_id is not None:
        sql += " AND id != ?"
        params.append(except_id)
    return int(conn.execute(sql, params).rowcount)


# --- device retention (COPPA 16 CFR 312.10; Mark, 24 Dec 2026) --------------
# A device row is deleted once it has had no activity for 24 months: its
# last activity is `last_seen` (the last activation) or, for a forgotten
# row, `forgotten_on` (a forgotten row is never touched again, so
# `forgotten_on >= last_seen`). Dates are whole days ('YYYY-MM-DD'), so the
# cutoff is a day too. A row last active exactly 24 months ago stays; one
# day older goes. Applied by `netnl-admin prune` (retention.prune) to every
# product in UNLOCK_PRODUCTS (Bazibo and Nines share these functions).
#
# What deleting a row changes. Revocation lives in `<product>_revoked` and
# the purchase in `<product>_issuance`; neither is touched.
#
# Auto-revoke: the purged rows' activations are carried over into
# `<product>_device_purged`, so the count toward auto-revoke is the same
# after a purge. A device whose row was purged and that activates again
# (an app activates once per code, so this is a device that lost its
# storage and had the code entered again) comes back as a new row, which
# would add one activation where its old row would only have been touched;
# so a new row takes one off the carry instead (`take_purged_activation`)
# and the count does not grow. The price: while a code has a carry, new
# devices do not move it toward auto-revoke either, at most as many as the
# carry holds. A purge therefore never brings an automatic revocation
# closer, nor re-arms one for a code an operator unrevoked.
#
# Device limit: a device's place is its rank among the code's counting
# rows in its app by `id` (`app_device_rank`). Removing a row moves the
# later devices up (a 409 `limit` may become `ok`). But a purged device
# that comes back is a new row and joins the end of the queue: if its app's
# slots have filled up in the meantime it gets `limit` where its old row
# would have got `ok`. The row is gone, so it cannot be recognised; the
# parent can free a slot (forget a device, or mail hallo@bazibo.nl). This
# needs a device idle for 24 months, its storage lost, and the slots of
# that app full of devices that came later.
DEVICE_RETENTION_MONTHS = 24


def device_retention_cutoff(today: date, months: int = DEVICE_RETENTION_MONTHS) -> str:
    """The first day that is still kept: `today` minus `months` calendar
    months, clamped to the end of a shorter month (29 Feb 2028 -> 28 Feb
    2026). Rows whose last activity is before this day are deleted."""
    total = today.year * 12 + (today.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    next_first = date(year + (month == 12), month % 12 + 1, 1)
    last_day = (next_first - date(year, month, 1)).days
    return date(year, month, min(today.day, last_day)).isoformat()


def purge_stale_devices(conn: sqlite3.Connection, today: date, product: str = "bazibo") -> int:
    """Delete this product's device rows with no activity since
    `device_retention_cutoff(today)`, carrying their activations over per
    code id. Touches `<product>_device` and `<product>_device_purged`
    only. Runs inside the caller's transaction; idempotent for the same
    `today`. Returns the number of device rows deleted."""
    cutoff = device_retention_cutoff(today)
    t = _tbl(product, "device")
    stale = "last_seen < ? AND (forgotten_on IS NULL OR forgotten_on < ?)"
    per_code = conn.execute(
        f"SELECT code_id, SUM(activations) AS n FROM {t} WHERE {stale} GROUP BY code_id",
        (cutoff, cutoff),
    ).fetchall()
    for row in per_code:
        conn.execute(
            f"INSERT INTO {_tbl(product, 'device_purged')} (code_id, activations) VALUES (?, ?) "
            "ON CONFLICT (code_id) DO UPDATE SET activations = activations + excluded.activations",
            (row["code_id"], int(row["n"])),
        )
    cur = conn.execute(f"DELETE FROM {t} WHERE {stale}", (cutoff, cutoff))
    return int(cur.rowcount) if cur.rowcount >= 0 else 0


def take_purged_activation(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> bool:
    """A new device row for this code: if the code has a retention carry,
    take one activation off it (the device may be one whose row was
    purged) and return True; the new row's own activation then replaces
    it, so `total_activations` does not grow. False without a carry."""
    t = _tbl(product, "device_purged")
    cur = conn.execute(
        f"UPDATE {t} SET activations = activations - 1 WHERE code_id = ? AND activations > 0", (code_id,)
    )
    if cur.rowcount <= 0:
        return False
    conn.execute(f"DELETE FROM {t} WHERE code_id = ? AND activations <= 0", (code_id,))
    return True


# --- codes for a store purchase (`netnl.bazibo_store`) ------------------------
# `bazibo_issuance` rows with state `store`: the code was shown in an app to
# the buyer of a Google Play or App Store purchase; no mail, no email.
BAZIBO_STORE = "store"


def bazibo_code_id_issued(conn: sqlite3.Connection, code_id: str, product: str = "bazibo") -> bool:
    """Whether any purchase row carries this code id."""
    row = conn.execute(
        f"SELECT 1 FROM {_tbl(product, 'issuance')} WHERE code_id = ? LIMIT 1", (code_id,)
    ).fetchone()
    return row is not None


def bazibo_device_rank(conn: sqlite3.Connection, code_id: str, row_id: int, product: str = "bazibo") -> int:
    """1-based position of this device among the code's devices, by
    insertion order. Accepted iff rank <= NETNL_BAZIBO_DEVICE_LIMIT."""
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM {_tbl(product, 'device')} WHERE code_id = ? AND id <= ?",
        (code_id, row_id),
    ).fetchone()
    return int(row["n"])


# --- Bazibo watch (`netnl-admin bazibo watch`) -------------------------------


def watch_bazibo(conn: sqlite3.Connection, txn_id: str, seen_at: str, product: str = "bazibo") -> None:
    """Note a transaction that qualified for a code (first sighting wins)."""
    conn.execute(
        f"INSERT OR IGNORE INTO {_tbl(product, 'watch')} (txn_id, seen_at) VALUES (?, ?)", (txn_id, seen_at)
    )


def bazibo_alert_candidates(conn: sqlite3.Connection, cutoff_iso: str) -> list[sqlite3.Row]:
    """Watched transactions first seen at or before `cutoff_iso`, not yet
    alerted, with no delivered code: no issuance row at all, or one that is
    failed, parked, pending past a crash or undeliverable. One row per
    transaction (`txn_id` is the watch table's key). Every issuance path
    (`bazibo_issuance._process`: webhook, donation, poller, hand issue)
    writes the watch row first, so issuance rows from before the watch
    existed are never alerted (no burst on the first deploy). Columns:
    txn_id, seen_at, state (NULL without a row), attempts, code_id."""
    return conn.execute(
        """
        SELECT w.txn_id AS txn_id, w.seen_at AS seen_at, i.state AS state,
               i.attempts AS attempts, i.code_id AS code_id
          FROM bazibo_watch w LEFT JOIN bazibo_issuance i ON i.txn_id = w.txn_id
         WHERE w.alerted_at IS NULL AND w.seen_at <= ?
           AND (i.state IS NULL OR i.state != ?)
         ORDER BY w.seen_at
        """,
        (cutoff_iso, SUPPORTER_DELIVERED),
    ).fetchall()


def mark_bazibo_alerted(conn: sqlite3.Connection, txn_id: str, at: str) -> None:
    conn.execute(
        "INSERT INTO bazibo_watch (txn_id, seen_at, alerted_at) VALUES (?, ?, ?) "
        "ON CONFLICT(txn_id) DO UPDATE SET alerted_at = excluded.alerted_at",
        (txn_id, at, at),
    )
