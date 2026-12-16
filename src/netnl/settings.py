"""Facade configuration: environment only, prefix `NETNL_`.

See design.md's configuration table. No default ever points at a host;
missing required variables refuse to start, naming the variable.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
from datetime import datetime, timezone
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Mapping

from netnl import bmc
from netnl.errors import SettingsError

# Header-safe: ASCII, no CR/LF, bounded length (used as X-Netnl-Instance).
_INSTANCE_RE = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")

_REQUIRED = (
    "NETNL_UPSTREAM_ENDPOINT",
    "NETNL_UPSTREAM_USERNAME",
    "NETNL_UPSTREAM_PASSWORD",
    "NETNL_DB",
)

# A bare `https://host[:port]` origin — the shape `Origin` headers and
# `NETNL_DEMO_ALLOWED_ORIGIN` take (RFC 6454): scheme, host, optional port,
# nothing else (no path, no trailing slash, no credentials).
_ORIGIN_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")

# Carve-out for local development only, mirroring `NETNL_ALLOW_HTTP`'s
# existing role for the upstream endpoint: a plain-http `localhost` origin
# is otherwise indistinguishable from any other insecure origin, so it is
# accepted only under the same explicit opt-in.
_LOCALHOST_HTTP_ORIGIN_RE = re.compile(r"^http://localhost(:[0-9]{1,5})?$")

# var -> (attribute, default)
_DEMO_NUMERIC_DEFAULTS = {
    "NETNL_DEMO_MAX_PER_HOUR": ("max_per_hour", 6),
    "NETNL_DEMO_MAX_CONCURRENT": ("max_concurrent", 2),
    "NETNL_DEMO_PER_IP_PER_HOUR": ("per_ip_per_hour", 2),
    "NETNL_DEMO_DOMAIN_COOLDOWN_SECONDS": ("domain_cooldown_seconds", 900),
    "NETNL_DEMO_RETENTION_HOURS": ("retention_hours", 24),
    # Builder-review fix (M2): bounds anonymous *polling* (GET status/
    # results), a cost the per-IP submit cap above does nothing about — a
    # single accepted run can otherwise be polled an unbounded number of
    # times. 120/hour comfortably covers the page's own documented poll
    # cadence (docs/reference/demo-api.md: 5s backing off to 15s, giving up
    # around 10 minutes — worst case ~45 polls for one run) with headroom
    # for more than one run polled at once from the same address.
    "NETNL_DEMO_POLLS_PER_IP_PER_HOUR": ("polls_per_ip_per_hour", 120),
}

# var -> (attribute, default)
_NUMERIC_DEFAULTS = {
    "NETNL_RATE_LIMIT": ("rate_limit", 10),
    "NETNL_MAX_DOMAINS": ("max_domains", 500),
    "NETNL_MAX_CONCURRENT": ("max_concurrent", 2),
    "NETNL_RESULT_RETENTION_DAYS": ("result_retention_days", 7),
    "NETNL_AUDIT_RETENTION_DAYS": ("audit_retention_days", 90),
    "NETNL_METADATA_TTL": ("metadata_ttl", 3600),
    "NETNL_TIMEOUT": ("timeout", 30),
    # Round-1 fix (M6): per-domain length cap and a total request-body size
    # cap, so a tenant cannot push arbitrarily large or malformed strings
    # through to the private instance. 253 is the DNS hostname length limit.
    "NETNL_MAX_DOMAIN_LENGTH": ("max_domain_length", 253),
    "NETNL_MAX_BODY_BYTES": ("max_body_bytes", 1_048_576),
    # Round-2 fix (security-LOW): a `reserving` row whose upstream submit
    # never completed (crash, timeout) would otherwise pin a concurrency
    # slot forever — see design.md, "Audit" (reserving-prune) and
    # retention.py.
    "NETNL_RESERVING_GRACE_SECONDS": ("reserving_grace_seconds", 300),
}


@dataclass(frozen=True)
class DemoSettings:
    """Configuration for the opt-in, anonymous `/demo/*` route family (see
    `openspec/changes/archive/2026-09-08-add-demo-run/design.md`, pinned decisions D1-D15).
    `None` on `Settings.demo` means the family does not exist as far as any
    client can tell (`NETNL_DEMO_ENABLED` unset) — this dataclass is only
    ever constructed once that opt-in is on and its two required variables
    are present.
    """

    allowed_origin: str
    tenant: str
    max_per_hour: int
    max_concurrent: int
    per_ip_per_hour: int
    client_ip_header: str
    domain_cooldown_seconds: int
    retention_hours: int
    polls_per_ip_per_hour: int


_SUPPORTER_NUMERIC_DEFAULTS = {
    "NETNL_BMC_MAX_BODY_BYTES": ("max_body_bytes", 65536),
    "NETNL_SUPPORTER_MAX_PER_HOUR": ("max_per_hour", 20),
    "NETNL_SUPPORTER_MAX_ATTEMPTS": ("max_attempts", 3),
    "NETNL_SMTP_PORT": ("smtp_port", 587),
    "NETNL_SMTP_TIMEOUT": ("smtp_timeout", 15),
}

# Security review fix (N1): `NETNL_SMTP_TIMEOUT` bounds a single socket
# operation (connect, or one read/write), not an entire send — a full
# credential-mail send is several sequential round trips (connect, EHLO,
# STARTTLS, EHLO again, AUTH LOGIN's exchange, MAIL FROM, RCPT TO, DATA +
# body, QUIT), each individually subject to that timeout. Measured: a
# genuinely successful send took ~5.3x the configured timeout end to end
# across those ~8 round trips. An earlier version of the pending-lease
# derivation (`netnl.supporter._pending_lease_seconds`) used
# `smtp_timeout + 30`, which could be *shorter* than a real, still
# in-flight send — exactly the race B1 exists to close. `8x` leaves
# headroom above the measured 5.3x; the margin absorbs the DB round-trips
# either side of the SMTP call itself. See `NETNL_SUPPORTER_LEASE_SECONDS`
# below for an explicit override, for a relay whose own behaviour differs.
_LEASE_TIMEOUT_MULTIPLIER = 8
_LEASE_MARGIN_SECONDS = 30

_SMTP_MODES = {"starttls", "ssl", "plaintext"}


@dataclass(frozen=True)
class SupporterSettings:
    """Configuration for the opt-in `POST /webhooks/bmc` bridge (openspec/
    changes/add-supporter-issuance, pinned decisions D1-D5). `None` on
    `Settings.supporter` means the route does not exist as far as any
    client can tell (`NETNL_BMC_WEBHOOK_SECRET` unset) — mirrors
    `DemoSettings`' own "opt-in, not even read" shape; this dataclass is
    only ever constructed once that opt-in is on and every variable
    required alongside it is present.
    """

    # `repr=False`: a settings object in a traceback must not carry secrets.
    webhook_secret: str = field(repr=False)
    signature_header: str
    max_body_bytes: int
    accept_test_mode: bool
    min_amount: Decimal
    currency: str | None
    max_per_hour: int
    max_attempts: int
    username_prefix: str
    public_endpoint: str
    smtp_host: str
    smtp_port: int
    smtp_username: str | None
    smtp_password: str | None = field(repr=False)
    smtp_from: str
    smtp_mode: str
    smtp_timeout: int
    notify: str | None
    pending_lease_seconds: int


@dataclass(frozen=True)
class Settings:
    upstream_endpoint: str
    upstream_username: str
    upstream_password: str
    db: str
    instance: str
    rate_limit: int
    max_domains: int
    max_concurrent: int
    result_retention_days: int
    audit_retention_days: int
    metadata_ttl: int
    timeout: int
    max_domain_length: int
    max_body_bytes: int
    reserving_grace_seconds: int
    allow_http: bool
    security_contact: str | None
    demo: DemoSettings | None
    supporter: SupporterSettings | None
    bazibo: "BaziboSettings | None" = None
    # Nines web unlock codes (MWest2020/nines #50, #82): the same shape as
    # Bazibo's, `product="nines"`. `None` while `NETNL_NINES_SIGNING_KEY` is
    # unset, or when its settings are wrong (`_load_nines`: logged, never a
    # crash of the Bazibo facade it shares a pod with).
    nines: "BaziboSettings | None" = None


def _resolve_numeric(env: Mapping[str, str], var: str, default: int) -> int:
    raw = env.get(var)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise SettingsError(f"{var} must be a number: got '{raw}'") from exc
    # Security review fix (N3): `float("nan")`/`float("inf")`/`float(
    # "1e400")` (float overflow) all parse without raising above — `int()`
    # on a non-finite float is what actually raises (a raw `ValueError`
    # for NaN, `OverflowError` for +/-inf), neither of which is
    # `SettingsError`. Checked explicitly, before ever calling `int()`, so
    # this always fails closed with a clean, variable-naming error.
    if not math.isfinite(value):
        raise SettingsError(f"{var} must be a finite number: got '{raw}'")
    if value < 0:
        raise SettingsError(f"{var} must not be negative: got '{raw}'")
    if value != int(value):
        raise SettingsError(f"{var} must be an integer: got '{raw}'")
    return int(value)


def _resolve_decimal(env: Mapping[str, str], var: str, default: Decimal) -> Decimal:
    """Round-1 (add-supporter-issuance): parsed with `decimal.Decimal`
    directly from the raw string, never via `float` first — a monetary
    threshold compared against a delivery's own decimal amount must not
    pick up binary-float rounding error.
    """
    raw = env.get(var)
    if raw is None:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise SettingsError(f"{var} must be a decimal number: got '{raw}'") from exc
    # Security review fix: `Decimal("NaN")`/`Decimal("Infinity")` parse
    # without raising `InvalidOperation` above, and comparing a NaN/sNaN
    # `Decimal` with `<` itself raises `InvalidOperation` (not "quietly
    # False") in the default context — checked *before* the comparison
    # below so that never escapes as anything other than a clean,
    # variable-naming `SettingsError`.
    if not value.is_finite():
        raise SettingsError(f"{var} must be a finite decimal number: got '{raw}'")
    if value < 0:
        raise SettingsError(f"{var} must not be negative: got '{raw}'")
    return value


def load(env: Mapping[str, str] | None = None) -> Settings:
    if env is None:
        env = os.environ

    for var in _REQUIRED:
        if not env.get(var):
            raise SettingsError(f"missing required environment variable: {var}")

    instance = env.get("NETNL_INSTANCE", "netnl")
    if not _INSTANCE_RE.fullmatch(instance):
        raise SettingsError(
            "NETNL_INSTANCE must match [A-Za-z0-9._ -]{1,64} (it is sent as a "
            f"header value): got {instance!r}"
        )

    kwargs: dict = {}
    for var, (attr, default) in _NUMERIC_DEFAULTS.items():
        kwargs[attr] = _resolve_numeric(env, var, default)

    allow_http = env.get("NETNL_ALLOW_HTTP") == "1"

    return Settings(
        upstream_endpoint=env["NETNL_UPSTREAM_ENDPOINT"],
        upstream_username=env["NETNL_UPSTREAM_USERNAME"],
        upstream_password=env["NETNL_UPSTREAM_PASSWORD"],
        db=env["NETNL_DB"],
        instance=instance,
        allow_http=allow_http,
        security_contact=_resolve_security_contact(env),
        demo=_load_demo(env, allow_http=allow_http),
        supporter=(supporter := _load_supporter(env)),
        bazibo=_load_bazibo(env, supporter=supporter),
        nines=_load_nines_isolated(env, supporter=supporter),
        **kwargs,
    )


def _validate_demo_origin(origin: str, allow_http: bool) -> None:
    """`origin` (D6) must be a bare `https://host[:port]` — the shape an
    `Origin` header itself takes, and the exact value the facade will send
    back verbatim as `Access-Control-Allow-Origin`, so it must already be
    in that wire form, not merely "a URL". `NETNL_ALLOW_HTTP=1` (the same
    escape hatch `NETNL_UPSTREAM_ENDPOINT` already uses) additionally
    permits a bare `http://localhost[:port]` origin, for local development
    against a facade run without TLS in front of it.
    """
    if _ORIGIN_RE.fullmatch(origin):
        return
    if allow_http and _LOCALHOST_HTTP_ORIGIN_RE.fullmatch(origin):
        return
    raise SettingsError(
        "NETNL_DEMO_ALLOWED_ORIGIN must be a bare https://host[:port] origin "
        "(or, under NETNL_ALLOW_HTTP=1, http://localhost[:port]): got "
        f"{origin!r}"
    )


def _load_demo(env: Mapping[str, str], *, allow_http: bool) -> DemoSettings | None:
    """`None` unless `NETNL_DEMO_ENABLED=1` — every other `NETNL_DEMO_*`
    variable is ignored (not even read) when the family is off, so an
    operator who never opts in gets exactly the pre-existing behaviour
    regardless of what else happens to be set in the environment.
    """
    if env.get("NETNL_DEMO_ENABLED") != "1":
        return None

    allowed_origin = env.get("NETNL_DEMO_ALLOWED_ORIGIN")
    if not allowed_origin:
        raise SettingsError(
            "missing required environment variable: NETNL_DEMO_ALLOWED_ORIGIN"
        )
    _validate_demo_origin(allowed_origin, allow_http)

    tenant = env.get("NETNL_DEMO_TENANT")
    if not tenant:
        raise SettingsError("missing required environment variable: NETNL_DEMO_TENANT")

    demo_kwargs: dict = {}
    for var, (attr, default) in _DEMO_NUMERIC_DEFAULTS.items():
        demo_kwargs[attr] = _resolve_numeric(env, var, default)

    return DemoSettings(
        allowed_origin=allowed_origin,
        tenant=tenant,
        client_ip_header=env.get("NETNL_DEMO_CLIENT_IP_HEADER", "CF-Connecting-IP"),
        **demo_kwargs,
    )


def _resolve_security_contact(env: Mapping[str, str]) -> str | None:
    """Opt-in: unset, empty, or whitespace-only means "no security.txt
    route" (see api.py), not an empty/placeholder contact value — a
    whitespace-only value would otherwise slip through `or None` and
    produce an RFC-invalid `security.txt` with a blank `Contact` line.

    A CR or LF in the value is rejected outright rather than silently
    stripped: the value is written verbatim into the `security.txt`
    response body as `Contact: {value}`, so a newline in it could inject
    an extra line into that body.
    """
    raw = (env.get("NETNL_SECURITY_CONTACT") or "").strip()
    if not raw:
        return None
    if "\r" in raw or "\n" in raw:
        raise SettingsError(
            "NETNL_SECURITY_CONTACT must not contain CR/LF (it is written "
            f"into security.txt as a body line): got {raw!r}"
        )
    return raw


def _reject_crlf(var: str, value: str) -> None:
    if "\r" in value or "\n" in value:
        raise SettingsError(f"{var} must not contain CR/LF: got {value!r}")


def _load_supporter(env: Mapping[str, str]) -> SupporterSettings | None:
    """`None` unless `NETNL_BMC_WEBHOOK_SECRET` is set — every other
    `NETNL_BMC_*`/`NETNL_SUPPORTER_*`/`NETNL_SMTP_*`/`NETNL_PUBLIC_ENDPOINT`
    variable is ignored (not even read) when the bridge is off, mirroring
    `_load_demo`'s own "opt-in, not read at all" shape (openspec/changes/
    add-supporter-issuance, D5).

    `NETNL_SMTP_USERNAME`/`NETNL_SMTP_PASSWORD` are deliberately optional:
    some relays authenticate by network origin or client certificate, not a
    username/password pair. `netnl.mail.smtp_sender` only attempts
    to authenticate (one AUTH command, PLAIN or LOGIN) when a username is configured — see that module.
    """
    secret = env.get("NETNL_BMC_WEBHOOK_SECRET")
    if not secret:
        return None
    # Security review fix: the shared secret is the *entire* gate on this
    # route (see docs/how-to/supporter-webhook.md, "Security notes") — a
    # short value is brute-forceable against the HMAC comparison in a way
    # a `openssl rand -hex 32` (256 bits) value, the documented generation
    # command, never is. 32 characters is a floor, not a strength target;
    # it exists to catch an obviously-too-short accidental value (a typo,
    # a placeholder left in place) at startup rather than silently running
    # with one.
    if len(secret) < 32:
        raise SettingsError(
            f"NETNL_BMC_WEBHOOK_SECRET must be at least 32 characters (got {len(secret)}); "
            "generate one with: openssl rand -hex 32"
        )

    signature_header = env.get("NETNL_BMC_SIGNATURE_HEADER", "X-Signature-Sha256")
    accept_test_mode = env.get("NETNL_BMC_ACCEPT_TEST_MODE") == "1"
    min_amount = _resolve_decimal(env, "NETNL_SUPPORTER_MIN_AMOUNT", Decimal("2"))
    raw_currency = env.get("NETNL_SUPPORTER_CURRENCY")
    currency = raw_currency.upper() if raw_currency else None
    username_prefix = env.get("NETNL_SUPPORTER_USERNAME_PREFIX", "supporter-")

    public_endpoint = env.get("NETNL_PUBLIC_ENDPOINT")
    if not public_endpoint:
        raise SettingsError("missing required environment variable: NETNL_PUBLIC_ENDPOINT")
    _reject_crlf("NETNL_PUBLIC_ENDPOINT", public_endpoint)

    smtp_host = env.get("NETNL_SMTP_HOST")
    if not smtp_host:
        raise SettingsError("missing required environment variable: NETNL_SMTP_HOST")

    smtp_from = env.get("NETNL_SMTP_FROM")
    if not smtp_from:
        raise SettingsError("missing required environment variable: NETNL_SMTP_FROM")
    _reject_crlf("NETNL_SMTP_FROM", smtp_from)

    smtp_mode = env.get("NETNL_SMTP_MODE", "starttls")
    if smtp_mode not in _SMTP_MODES:
        raise SettingsError(
            f"NETNL_SMTP_MODE must be one of {sorted(_SMTP_MODES)}: got {smtp_mode!r}"
        )
    if smtp_mode == "plaintext" and env.get("NETNL_SMTP_ALLOW_PLAINTEXT") != "1":
        raise SettingsError(
            "NETNL_SMTP_MODE=plaintext requires NETNL_SMTP_ALLOW_PLAINTEXT=1 "
            "(the same explicit opt-in NETNL_ALLOW_HTTP already uses for an "
            "insecure upstream hop) — in plaintext mode, the SMTP relay "
            "password (NETNL_SMTP_PASSWORD, if set) travels the connection "
            "unencrypted, same as the credential mail body itself"
        )

    smtp_username = env.get("NETNL_SMTP_USERNAME") or None
    smtp_password = env.get("NETNL_SMTP_PASSWORD") or None

    # Security review fix (M1): validated the same way `NETNL_SMTP_FROM`
    # already is (CR/LF rejected — this address is placed in a mail
    # header, `netnl.mail.build_notify_mail`'s `To:`) plus `bmc.
    # valid_recipient`'s own conservative address shape — the same guard
    # used for the untrusted, donor-supplied address, applied here to an
    # operator-configured one so a malformed value fails at startup, not
    # silently on the first successful delivery.
    raw_notify = env.get("NETNL_SUPPORTER_NOTIFY") or None
    notify: str | None = None
    if raw_notify is not None:
        _reject_crlf("NETNL_SUPPORTER_NOTIFY", raw_notify)
        if not bmc.valid_recipient(raw_notify):
            raise SettingsError(
                f"NETNL_SUPPORTER_NOTIFY is not a usable mail address: got {raw_notify!r}"
            )
        notify = raw_notify

    supporter_kwargs: dict = {}
    for var, (attr, default) in _SUPPORTER_NUMERIC_DEFAULTS.items():
        supporter_kwargs[attr] = _resolve_numeric(env, var, default)

    # Security review fix (N1): the pending-lease default is derived from
    # `smtp_timeout`, not a bare constant — see `_LEASE_TIMEOUT_MULTIPLIER`
    # for the measured basis — with an explicit `NETNL_SUPPORTER_
    # LEASE_SECONDS` override for an operator whose relay's own behaviour
    # differs. Resolved via the same `_resolve_numeric` (finite,
    # non-negative, integer) as every other numeric setting.
    derived_lease = (
        supporter_kwargs["smtp_timeout"] * _LEASE_TIMEOUT_MULTIPLIER + _LEASE_MARGIN_SECONDS
    )
    supporter_kwargs["pending_lease_seconds"] = _resolve_numeric(
        env, "NETNL_SUPPORTER_LEASE_SECONDS", derived_lease
    )

    return SupporterSettings(
        webhook_secret=secret,
        signature_header=signature_header,
        accept_test_mode=accept_test_mode,
        min_amount=min_amount,
        currency=currency,
        username_prefix=username_prefix,
        public_endpoint=public_endpoint,
        smtp_host=smtp_host,
        smtp_username=smtp_username,
        smtp_password=smtp_password,
        smtp_from=smtp_from,
        smtp_mode=smtp_mode,
        notify=notify,
        **supporter_kwargs,
    )


# --- Bazibo unlock codes (openspec/changes/add-bazibo-unlock) ---------------

# The Bazibo apps (Capacitor) serve their pages from their own origin: the
# Android WebView from `https://localhost`, the iOS WKWebView from
# `capacitor://localhost`. They count a code too (bazibo #174, Mark 10 Dec
# 2026: "Mag, we tracken geen user-gebruik. codes voor unlock is een ander
# verhaal"), so both are default origins. `capacitor://localhost` is the one
# non-https origin an entry may name (`_BAZIBO_APP_SCHEME_ORIGINS`).
_BAZIBO_APP_ORIGINS = ("https://localhost", "capacitor://localhost")
_BAZIBO_APP_SCHEME_ORIGINS = frozenset({"capacitor://localhost"})
_BAZIBO_DEFAULT_ORIGINS = ("https://bazibo.nl", "https://mwest2020.github.io", *_BAZIBO_APP_ORIGINS)

# var -> (attribute, default)
_BAZIBO_NUMERIC_DEFAULTS = {
    "NETNL_BAZIBO_DEVICE_LIMIT": ("device_limit", 10),
    "NETNL_BAZIBO_AUTO_REVOKE_AT": ("auto_revoke_at", 50),
    "NETNL_BAZIBO_ACTIVATE_PER_MINUTE": ("activate_per_minute", 10),
    "NETNL_BAZIBO_CLAIM_PER_MINUTE": ("claim_per_minute", 10),
    "NETNL_BMC_POLL_LOOKBACK_HOURS": ("poll_lookback_hours", 168),
    "NETNL_BMC_POLL_MAX_PAGES": ("poll_max_pages", 10),
}

# A salt shorter than this is an obviously-wrong value (a placeholder, a
# typo), not a strength target — the same floor `NETNL_BMC_WEBHOOK_SECRET`
# uses, for the same reason.
_MIN_DEVICE_SALT_LEN = 32


@dataclass(frozen=True)
class BaziboRelay:
    """Bazibo's own SMTP relay (`NETNL_BAZIBO_SMTP_HOST` and friends,
    openspec/changes/add-bazibo-mail-identity). The timeout is the bridge's
    `NETNL_SMTP_TIMEOUT`, so the pending lease derived from it still holds.
    """

    host: str
    port: int
    username: str | None
    password: str | None = field(repr=False)
    mode: str


@dataclass(frozen=True)
class BaziboMail:
    """Who the buyer's code mail comes from. `relay=None` means the
    bridge's own SMTP config (`NETNL_SMTP_*`) carries it; the From address
    is then still `from_addr` when set (else the address of
    `NETNL_SMTP_FROM`), always under `from_name`."""

    relay: BaziboRelay | None = None
    from_addr: str | None = None
    from_name: str = "Bazibo"
    reply_to: str | None = None


@dataclass(frozen=True)
class StoreClaimSettings:
    """`POST /bazibo/store-claim` (`netnl.bazibo_store`; Mark, 16 Dec 2026):
    a code for the buyer of the full version in a store app, checked with
    the store. On with `NETNL_BAZIBO_STORE_CLAIM=1`; each store answers 503
    `off` until its credentials are set. `repr=False` on every secret."""

    play_service_account: "dict | None" = field(default=None, repr=False)
    # (package, product id) pairs whose Play purchases are ours.
    play_products: tuple[tuple[str, str], ...] = ()
    play_allow_test: bool = False
    apple_key: "object | None" = field(default=None, repr=False)  # store_verify.AppleKey
    # (bundle id, product id) pairs whose App Store purchases are ours.
    apple_products: tuple[tuple[str, str], ...] = ()
    apple_allow_sandbox: bool = False
    per_minute: int = 10
    max_per_hour: int = 60
    # (app id, product id) -> the home app of the codes for its purchases.
    homes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class BaziboSettings:
    """Bazibo web unlock codes: issuance from a BMC Extra purchase and the
    device-count activation check (openspec/changes/add-bazibo-unlock).

    `None` on `Settings.bazibo` means `NETNL_BAZIBO_SIGNING_KEY` is unset:
    neither `POST /bazibo/activate` nor the Extra routing exists. With the
    key set but no Extra configured the subsystem is *dormant*: the
    activation route answers 503 `{"error": "off"}` and an Extra purchase
    is ignored like any other unknown event. `enabled` is the one switch:
    an Extra configured, or the Stripe Payment Link (`NETNL_STRIPE_*`).
    """

    # The raw 32-byte Ed25519 seed. `repr=False`: a settings object that
    # ends up in a traceback or a debug print must never carry it.
    signing_seed: bytes = field(repr=False)
    public_key: bytes
    enabled: bool
    extra_id: str | None
    extra_title: str | None
    min_amount: Decimal
    device_salt: bytes | None = field(repr=False)
    device_limit: int
    auto_revoke_at: int
    activate_per_minute: int
    allowed_origins: tuple[str, ...]
    client_ip_header: str
    # API poller (`netnl-admin bazibo poll`, openspec/changes/
    # add-bazibo-support-created): off while the token is unset.
    bmc_api_token: str | None = field(default=None, repr=False)
    bmc_api_base: str = "https://developers.buymeacoffee.com/api/v1"
    poll_lookback_hours: int = 168
    poll_max_pages: int = 10
    source: str = "webhook"
    poll_not_before: "datetime | None" = None
    # Stripe Payment Link (openspec/changes/add-bazibo-unlock D12):
    # `POST /webhooks/stripe` exists while both are set.
    stripe_webhook_secret: str | None = field(default=None, repr=False)
    stripe_payment_link_id: str | None = None
    stripe_allow_test_mode: bool = False
    # The claim page (`GET /bazibo/claim`, design.md D14): exists while the
    # Stripe webhook is configured and this key is set. A restricted key
    # with "Checkout Sessions: Read" is all it needs. `repr=False`, like
    # the other secrets.
    stripe_api_key: str | None = field(default=None, repr=False)
    stripe_price_id: str | None = None
    claim_per_minute: int = 10
    # `netnl-admin bazibo watch` (CronJob): one mail per transaction whose
    # code was not delivered within `alert_after_minutes`. Off while unset.
    alert_to: str | None = None
    alert_after_minutes: int = 15
    # Sender identity of the buyer's code mail (add-bazibo-mail-identity).
    mail: BaziboMail = field(default_factory=BaziboMail)
    # Which product these settings are for: "bazibo", or "nines" (the same
    # dataclass, loaded by `_load_nines` from `NETNL_NINES_*`). It picks the
    # code format (`netnl.bazibo.FORMATS`), the tables (`store._tbl`), the
    # routes and the texts.
    product: str = "bazibo"
    # Nines only (`NETNL_NINES_LINK_BASE`): where the mail's and the claim
    # page's links point instead of the website, for a preview that checks
    # codes against a test key (MWest2020/nines docs/how-to/preview.md).
    link_base: str | None = None
    # Codes for store buyers (`NETNL_BAZIBO_STORE_CLAIM`); Bazibo only.
    store: "StoreClaimSettings | None" = None
    # The apps that count devices for this product's codes, each as (app,
    # limit in the code's home app, limit when the code's home is another
    # app) — Mark, 16 Dec 2026: 10 in the app a code was bought for, 3 in
    # our other app (`NETNL_BAZIBO_APP_LIMITS`, default
    # "bazibo:10:3,zirabo:10:3"). The first is the product's own app: the
    # home of every code without a recorded one, and the app of a body
    # without `app`. Empty: the product's own name with `device_limit`.
    app_limits: tuple[tuple[str, int, int], ...] = ()
    # The new texts in the code mail and on the claim page ("Werkt op 10
    # apparaten in Bazibo en op 3 in Zirabo"), `NETNL_BAZIBO_MAIL_ALL_APPS=1`.
    mail_all_apps: bool = False

    @property
    def apps(self) -> tuple[str, ...]:
        return tuple(a for a, _, _ in self.app_limits) or (self.product,)

    def limit_for(self, app: str, home: str | None) -> int:
        """Devices one code may count in `app`; `home` None means the
        product's own app."""
        home = home or self.apps[0]
        for name, at_home, elsewhere in self.app_limits:
            if name == app:
                return at_home if app == home else elsewhere
        return self.device_limit


def _decode_seed(raw: str, var: str = "NETNL_BAZIBO_SIGNING_KEY") -> bytes:
    """`NETNL_BAZIBO_SIGNING_KEY` (or `var`): base64 (standard or url-safe,
    padding optional) of exactly 32 raw bytes. The error never echoes the
    value.
    """
    value = raw.strip()
    padded = value + "=" * (-len(value) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            seed = decoder(padded)
        except (binascii.Error, ValueError):
            continue
        if len(seed) == 32:
            return seed
    raise SettingsError(
        f"{var} must be the base64 encoding of a raw 32-byte "
        "Ed25519 seed (value not shown)"
    )


_BAZIBO_RELAY_MODES = ("starttls", "ssl")
_BAZIBO_RELAY_PARTS = (
    "NETNL_BAZIBO_SMTP_PORT",
    "NETNL_BAZIBO_SMTP_USERNAME",
    "NETNL_BAZIBO_SMTP_PASSWORD",
    "NETNL_BAZIBO_SMTP_MODE",
)


def _load_bazibo_mail(env: Mapping[str, str]) -> BaziboMail:
    """`NETNL_BAZIBO_SMTP_*` / `NETNL_BAZIBO_MAIL_REPLY_TO`. Fail-fast on a
    half configuration; no error ever echoes the username or password.

    - No `NETNL_BAZIBO_SMTP_HOST`: the bridge's relay carries the mail, and
      any other relay part set on its own (port, username, password, mode)
      is refused rather than silently ignored.
    - A host needs `NETNL_BAZIBO_SMTP_FROM` (a relay of its own almost
      always refuses the bridge's From domain) and both a username and a
      password. Plaintext is not offered for this relay; `ssl` defaults to
      port 465, `starttls` to 587.
    """
    from_addr = (env.get("NETNL_BAZIBO_SMTP_FROM") or "").strip() or None
    if from_addr is not None and not bmc.valid_recipient(from_addr):
        raise SettingsError(
            "NETNL_BAZIBO_SMTP_FROM must be one plain address (the display name goes in "
            f"NETNL_BAZIBO_SMTP_FROM_NAME): got {from_addr!r}"
        )
    raw_name = env.get("NETNL_BAZIBO_SMTP_FROM_NAME")
    from_name = (raw_name or "").strip() or "Bazibo"
    if len(from_name) > 64 or not from_name.isprintable():
        raise SettingsError(
            "NETNL_BAZIBO_SMTP_FROM_NAME must be printable text of at most 64 characters, "
            "without CR/LF"
        )
    reply_to = (env.get("NETNL_BAZIBO_MAIL_REPLY_TO") or "").strip() or None
    if reply_to is not None and not bmc.valid_recipient(reply_to):
        raise SettingsError(
            f"NETNL_BAZIBO_MAIL_REPLY_TO must be one plain address: got {reply_to!r}"
        )

    host = (env.get("NETNL_BAZIBO_SMTP_HOST") or "").strip() or None
    if host is None:
        stray = [var for var in _BAZIBO_RELAY_PARTS if env.get(var)]
        if stray:
            raise SettingsError(
                f"{', '.join(stray)} set but NETNL_BAZIBO_SMTP_HOST is missing "
                "(the Bazibo relay is half configured)"
            )
        return BaziboMail(relay=None, from_addr=from_addr, from_name=from_name, reply_to=reply_to)

    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise SettingsError(
            "NETNL_BAZIBO_SMTP_HOST must be a bare host name (the port goes in "
            f"NETNL_BAZIBO_SMTP_PORT): got {host!r}"
        )
    if from_addr is None:
        raise SettingsError(
            "NETNL_BAZIBO_SMTP_HOST is set but NETNL_BAZIBO_SMTP_FROM is missing "
            "(the Bazibo relay is half configured)"
        )
    mode = env.get("NETNL_BAZIBO_SMTP_MODE") or "starttls"
    if mode not in _BAZIBO_RELAY_MODES:
        raise SettingsError(
            f"NETNL_BAZIBO_SMTP_MODE must be one of {list(_BAZIBO_RELAY_MODES)}: got {mode!r}"
        )
    port = _resolve_numeric(env, "NETNL_BAZIBO_SMTP_PORT", 465 if mode == "ssl" else 587)
    if not 1 <= port <= 65535:
        raise SettingsError(f"NETNL_BAZIBO_SMTP_PORT must be 1-65535: got {port}")
    # Unlike the bridge relay, this one always logs in: a submission relay
    # for a mail domain (Plesk, for one) refuses an unauthenticated sender,
    # and that should fail at startup, not on a buyer's mail.
    username = env.get("NETNL_BAZIBO_SMTP_USERNAME") or None
    password = env.get("NETNL_BAZIBO_SMTP_PASSWORD") or None
    if username is None or password is None:
        missing = [
            var for var, value in (
                ("NETNL_BAZIBO_SMTP_USERNAME", username), ("NETNL_BAZIBO_SMTP_PASSWORD", password),
            ) if value is None
        ]
        raise SettingsError(
            f"the Bazibo relay is half configured: missing {', '.join(missing)} (values not shown)"
        )
    relay = BaziboRelay(host=host, port=port, username=username, password=password, mode=mode)
    return BaziboMail(relay=relay, from_addr=from_addr, from_name=from_name, reply_to=reply_to)


def _load_stripe_claim(
    env: Mapping[str, str], *, wants_stripe: bool, allow_test: bool, prefix: str = "NETNL_STRIPE"
) -> tuple[str | None, str | None]:
    """`NETNL_STRIPE_API_KEY` and `NETNL_STRIPE_PRICE_ID` for the claim page
    (`GET /bazibo/claim`). Both optional; neither without the Stripe
    webhook. A test key without `NETNL_STRIPE_ALLOW_TEST_MODE=1` could only
    ever see test sessions that are then refused, so it is refused here.
    No error echoes the key."""
    key = (env.get(f"{prefix}_API_KEY") or "").strip() or None
    price = (env.get(f"{prefix}_PRICE_ID") or "").strip() or None
    if (key is not None or price is not None) and not wants_stripe:
        raise SettingsError(
            f"{prefix}_API_KEY/{prefix}_PRICE_ID need the Stripe webhook "
            f"({prefix}_WEBHOOK_SECRET and {prefix}_PAYMENT_LINK_ID)"
        )
    if key is not None:
        if not key.startswith(("rk_live_", "rk_test_", "sk_live_", "sk_test_")) or not (
            key.isascii() and key.isprintable()
        ) or any(ch.isspace() for ch in key) or len(key) > 255:
            raise SettingsError(
                f"{prefix}_API_KEY must be a Stripe secret or restricted key "
                "(rk_live_..., value not shown)"
            )
        if key.startswith("sk_live_"):
            raise SettingsError(
                f"{prefix}_API_KEY must be a restricted key (rk_live_..., Checkout Sessions "
                "read), not the account's full secret key (value not shown)"
            )
        if "_test_" in key[:8] and not allow_test:
            raise SettingsError(
                f"{prefix}_API_KEY is a test key but {prefix}_ALLOW_TEST_MODE is not 1 "
                "(value not shown)"
            )
    if price is not None and not (
        price.startswith("price_") and price[6:].isalnum() and price.isascii() and len(price) <= 64
    ):
        raise SettingsError(f"{prefix}_PRICE_ID must be a Price id (price_...): got {price!r}")
    return key, price


def _load_bazibo(env: Mapping[str, str], *, supporter: SupporterSettings | None) -> BaziboSettings | None:
    """Fail-fast on every half-configured state:

    - an Extra configured (`NETNL_BAZIBO_EXTRA_ID`/`_TITLE`) without the
      signing key, without the BMC bridge itself (`NETNL_BMC_WEBHOOK_SECRET`
      and its mail settings), or without `NETNL_BAZIBO_DEVICE_SALT`;
    - a signing key that is not a 32-byte seed, or that does not match
      `NETNL_BAZIBO_PUBLIC_KEY` when that cross-check is set.

    A key on its own (no Extra) is the documented dormant state, not an
    error: it lets the key be deployed before the Extra exists.
    """
    from netnl import bazibo  # local: keeps `cryptography` off the CLI import path

    raw_key = env.get("NETNL_BAZIBO_SIGNING_KEY") or None
    extra_id = (env.get("NETNL_BAZIBO_EXTRA_ID") or "").strip() or None
    extra_title = (env.get("NETNL_BAZIBO_EXTRA_TITLE") or "").strip() or None
    wants_extra = extra_id is not None or extra_title is not None
    stripe_secret = (env.get("NETNL_STRIPE_WEBHOOK_SECRET") or "").strip() or None
    stripe_link = (env.get("NETNL_STRIPE_PAYMENT_LINK_ID") or "").strip() or None
    if (stripe_secret is None) != (stripe_link is None):
        missing = "NETNL_STRIPE_PAYMENT_LINK_ID" if stripe_link is None else "NETNL_STRIPE_WEBHOOK_SECRET"
        raise SettingsError(f"the Stripe bridge is half configured: missing {missing}")
    wants_stripe = stripe_secret is not None
    if wants_stripe:
        if not stripe_secret.startswith("whsec_") or not stripe_secret.isprintable() or any(
            ch.isspace() for ch in stripe_secret
        ):
            raise SettingsError(
                "NETNL_STRIPE_WEBHOOK_SECRET must be a Stripe endpoint secret (whsec_..., value not shown)"
            )
        if not (stripe_link.startswith("plink_") and stripe_link[6:].isalnum() and len(stripe_link) <= 64):
            raise SettingsError(f"NETNL_STRIPE_PAYMENT_LINK_ID must be a Payment Link id (plink_...): got {stripe_link!r}")
    raw_test = env.get("NETNL_STRIPE_ALLOW_TEST_MODE", "0")
    if raw_test not in ("0", "1"):
        raise SettingsError(f"NETNL_STRIPE_ALLOW_TEST_MODE must be '0' or '1': got {raw_test!r}")
    stripe_api_key, stripe_price = _load_stripe_claim(env, wants_stripe=wants_stripe, allow_test=raw_test == "1")

    if raw_key is None:
        if wants_extra:
            raise SettingsError(
                "NETNL_BAZIBO_EXTRA_ID/NETNL_BAZIBO_EXTRA_TITLE is set but "
                "NETNL_BAZIBO_SIGNING_KEY is missing"
            )
        if wants_stripe:
            raise SettingsError(
                "NETNL_STRIPE_WEBHOOK_SECRET is set but NETNL_BAZIBO_SIGNING_KEY is missing"
            )
        return None

    seed = _decode_seed(raw_key)
    public_key = bazibo.public_key_from_seed(seed)

    expected_pub = (env.get("NETNL_BAZIBO_PUBLIC_KEY") or "").strip()
    if expected_pub:
        if bazibo.b64url_encode(public_key) != expected_pub.rstrip("="):
            raise SettingsError(
                "NETNL_BAZIBO_SIGNING_KEY does not match NETNL_BAZIBO_PUBLIC_KEY "
                "(wrong key in the secret?)"
            )

    if extra_id is not None and not extra_id.isdigit():
        raise SettingsError(f"NETNL_BAZIBO_EXTRA_ID must be a numeric BMC extra id: got {extra_id!r}")
    if extra_title is not None:
        _reject_crlf("NETNL_BAZIBO_EXTRA_TITLE", extra_title)

    raw_salt = env.get("NETNL_BAZIBO_DEVICE_SALT") or None
    device_salt = raw_salt.encode("utf-8") if raw_salt else None
    if device_salt is not None and len(raw_salt) < _MIN_DEVICE_SALT_LEN:
        raise SettingsError(
            f"NETNL_BAZIBO_DEVICE_SALT must be at least {_MIN_DEVICE_SALT_LEN} characters "
            f"(got {len(raw_salt)}); generate one with: openssl rand -hex 32"
        )

    if wants_extra or wants_stripe:
        if supporter is None:
            what = "NETNL_BAZIBO_EXTRA_ID/NETNL_BAZIBO_EXTRA_TITLE" if wants_extra else "NETNL_STRIPE_WEBHOOK_SECRET"
            raise SettingsError(
                f"{what} requires the mail settings of the BMC bridge: "
                "missing required environment variable: NETNL_BMC_WEBHOOK_SECRET"
            )
        if device_salt is None:
            raise SettingsError(
                "missing required environment variable: NETNL_BAZIBO_DEVICE_SALT"
            )

    numeric: dict = {}
    for var, (attr, default) in _BAZIBO_NUMERIC_DEFAULTS.items():
        numeric[attr] = _resolve_numeric(env, var, default)
    if numeric["device_limit"] < 1:
        raise SettingsError("NETNL_BAZIBO_DEVICE_LIMIT must be at least 1")
    if numeric["auto_revoke_at"] <= numeric["device_limit"]:
        raise SettingsError(
            "NETNL_BAZIBO_AUTO_REVOKE_AT must be greater than NETNL_BAZIBO_DEVICE_LIMIT"
        )
    if numeric["activate_per_minute"] < 1:
        raise SettingsError("NETNL_BAZIBO_ACTIVATE_PER_MINUTE must be at least 1")
    if numeric["claim_per_minute"] < 1:
        raise SettingsError("NETNL_BAZIBO_CLAIM_PER_MINUTE must be at least 1")
    if numeric["poll_max_pages"] < 1:
        raise SettingsError("NETNL_BMC_POLL_MAX_PAGES must be at least 1")

    token = (env.get("NETNL_BMC_API_TOKEN") or "").strip() or None
    if token is not None and (any(ch.isspace() for ch in token) or not token.isprintable()):
        raise SettingsError(
            "NETNL_BMC_API_TOKEN must be a single printable token without whitespace "
            "(value not shown)"
        )
    api_base = env.get("NETNL_BMC_API_BASE", "https://developers.buymeacoffee.com/api/v1").rstrip("/")
    if not api_base.startswith("https://") and not (
        env.get("NETNL_ALLOW_HTTP") == "1" and api_base.startswith("http://")
    ):
        raise SettingsError("NETNL_BMC_API_BASE must be an https:// URL (value not shown)")
    if any(ch in api_base for ch in "\r\n@") or not api_base.isprintable():
        raise SettingsError(
            "NETNL_BMC_API_BASE must be a plain https://host/path URL, no credentials "
            "(value not shown)"
        )

    # Which channel mints Bazibo codes for Extra purchases. The webhook (and
    # a hand issue) key on BMC's transaction id, the API poller on the API's
    # purchase id; they cannot recognise each other's purchases, so exactly
    # one of them is ever active (design.md D11).
    source = env.get("NETNL_BAZIBO_SOURCE", "webhook")
    if source not in ("webhook", "poll"):
        raise SettingsError(f"NETNL_BAZIBO_SOURCE must be 'webhook' or 'poll': got {source!r}")
    poll_not_before = None
    if source == "poll":
        if token is None:
            raise SettingsError(
                "NETNL_BAZIBO_SOURCE=poll requires NETNL_BMC_API_TOKEN"
            )
        raw_nb = env.get("NETNL_BMC_POLL_NOT_BEFORE") or ""
        try:
            poll_not_before = datetime.fromisoformat(raw_nb)
        except ValueError:
            raise SettingsError(
                "NETNL_BAZIBO_SOURCE=poll requires NETNL_BMC_POLL_NOT_BEFORE, an ISO "
                "timestamp (UTC unless it says otherwise) before which purchases are "
                "never mailed by the poller (no backfill of purchases another channel "
                f"already served): got {raw_nb!r}"
            ) from None
        if poll_not_before.tzinfo is None:
            poll_not_before = poll_not_before.replace(tzinfo=timezone.utc)

    alert_to = (env.get("NETNL_BAZIBO_ALERT_TO") or "").strip() or None
    if alert_to is not None:
        from netnl import bmc  # local, like `bazibo` above
        if not bmc.valid_recipient(alert_to):
            raise SettingsError(f"NETNL_BAZIBO_ALERT_TO must be one plain address: got {alert_to!r}")
    alert_after = _resolve_numeric(env, "NETNL_BAZIBO_ALERT_AFTER_MINUTES", 15)
    if alert_after < 1:
        raise SettingsError("NETNL_BAZIBO_ALERT_AFTER_MINUTES must be at least 1")

    bazibo_mail = _load_bazibo_mail(env)

    raw_origins = env.get("NETNL_BAZIBO_ALLOWED_ORIGINS")
    if raw_origins is None:
        origins = _BAZIBO_DEFAULT_ORIGINS
    else:
        origins = tuple(o.strip() for o in raw_origins.split(",") if o.strip())
        if not origins:
            raise SettingsError("NETNL_BAZIBO_ALLOWED_ORIGINS must name at least one origin")
        for origin in origins:
            if not (_ORIGIN_RE.fullmatch(origin) or origin in _BAZIBO_APP_SCHEME_ORIGINS):
                raise SettingsError(
                    "NETNL_BAZIBO_ALLOWED_ORIGINS entries must be bare https://host[:port] "
                    f"origins (or capacitor://localhost, the iOS app): got {origin!r}"
                )

    return BaziboSettings(
        signing_seed=seed,
        public_key=public_key,
        enabled=wants_extra or wants_stripe,
        extra_id=extra_id,
        extra_title=extra_title,
        min_amount=_resolve_decimal(env, "NETNL_BAZIBO_MIN_AMOUNT", Decimal("0")),
        device_salt=device_salt,
        allowed_origins=origins,
        client_ip_header=env.get("NETNL_BAZIBO_CLIENT_IP_HEADER", "CF-Connecting-IP"),
        bmc_api_token=token,
        bmc_api_base=api_base,
        source=source,
        poll_not_before=poll_not_before,
        stripe_webhook_secret=stripe_secret,
        stripe_payment_link_id=stripe_link,
        stripe_allow_test_mode=raw_test == "1",
        stripe_api_key=stripe_api_key,
        stripe_price_id=stripe_price,
        alert_to=alert_to,
        alert_after_minutes=alert_after,
        mail=bazibo_mail,
        store=_load_store_claim(env),
        app_limits=_app_limits(env, numeric["device_limit"], numeric["auto_revoke_at"]),
        mail_all_apps=_flag01(env, "NETNL_BAZIBO_MAIL_ALL_APPS"),
        **numeric,
    )


_APP_LIMIT_RE = re.compile(r"^([a-z][a-z0-9-]{0,31}):([0-9]{1,4}):([0-9]{1,4})$")


def _app_limits(env: Mapping[str, str], device_limit: int, auto_revoke_at: int) -> tuple[tuple[str, int, int], ...]:
    raw = env.get("NETNL_BAZIBO_APP_LIMITS")
    if raw is None:
        return (("bazibo", device_limit, 3), ("zirabo", device_limit, 3))
    out = []
    for item in (p.strip() for p in raw.split(",")):
        if not item:
            continue
        m = _APP_LIMIT_RE.fullmatch(item)
        if m is None:
            raise SettingsError(f"NETNL_BAZIBO_APP_LIMITS entries must be <app>:<home limit>:<other limit>: got {item!r}")
        name, at_home, elsewhere = m.group(1), int(m.group(2)), int(m.group(3))
        if at_home < 1 or elsewhere < 1 or max(at_home, elsewhere) >= auto_revoke_at:
            raise SettingsError(
                "NETNL_BAZIBO_APP_LIMITS limits must be at least 1 and below NETNL_BAZIBO_AUTO_REVOKE_AT"
            )
        out.append((name, at_home, elsewhere))
    if not out or out[0][0] != "bazibo" or len({n for n, _, _ in out}) != len(out):
        raise SettingsError("NETNL_BAZIBO_APP_LIMITS must start with bazibo and name each app once")
    return tuple(out)


def _flag01(env: Mapping[str, str], var: str) -> bool:
    value = env.get(var, "0")
    if value not in ("0", "1"):
        raise SettingsError(f"{var} must be 0 or 1: got {value!r}")
    return value == "1"


_PRODUCT_PAIR_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+:[A-Za-z0-9._]{1,100}(:[a-z][a-z0-9-]{0,31})?$"
)
# <app id>:<product id>[:<home app>] — the home app of the codes for that
# product's purchases (Mark, 16 Dec 2026); `bazibo` when left out.
_DEFAULT_PLAY_PRODUCTS = "work.westerweel.bazibo:unlock_all:bazibo,work.westerweel.zirabo:full_unlock:zirabo"
_DEFAULT_APPLE_PRODUCTS = "work.westerweel.bazibo:unlock_all:bazibo"


def _product_pairs(env: Mapping[str, str], var: str, default: str) -> tuple[tuple[str, str], ...]:
    return tuple((a, p) for a, p, _ in _product_triples(env, var, default))


def _product_triples(env: Mapping[str, str], var: str, default: str) -> tuple[tuple[str, str, str], ...]:
    raw = env.get(var)
    raw = default if raw is None else raw
    out = []
    for item in (p.strip() for p in raw.split(",")):
        if not item:
            continue
        if not _PRODUCT_PAIR_RE.fullmatch(item):
            raise SettingsError(f"{var} entries must be <app id>:<product id>[:<home app>]: got {item!r}")
        parts = item.split(":")
        out.append((parts[0], parts[1], parts[2] if len(parts) == 3 else "bazibo"))
    return tuple(out)


def _load_store_claim(env: Mapping[str, str]) -> "StoreClaimSettings | None":
    """`NETNL_BAZIBO_STORE_CLAIM=1` and the stores' credentials. Fail-fast
    on half a store: a service account that is not one, an Apple key with a
    part missing."""
    flag = env.get("NETNL_BAZIBO_STORE_CLAIM", "0")
    if flag not in ("0", "1"):
        raise SettingsError(f"NETNL_BAZIBO_STORE_CLAIM must be 0 or 1: got {flag!r}")
    if flag != "1":
        return None

    sa = None
    raw_sa = (env.get("NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT") or "").strip()
    if raw_sa:
        try:
            sa = json.loads(raw_sa)
        except ValueError:
            raise SettingsError("NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT must be the service account's JSON key") from None
        if (
            not isinstance(sa, dict) or sa.get("type") != "service_account"
            or not isinstance(sa.get("client_email"), str) or not isinstance(sa.get("private_key"), str)
        ):
            raise SettingsError(
                "NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT must be a service account JSON key "
                "(type service_account, client_email, private_key)"
            )

    from netnl import store_verify  # late: keeps settings importable without cryptography's x509 at module load

    apple_parts = {
        var: (env.get(var) or "").strip()
        for var in ("NETNL_BAZIBO_APPLE_KEY_ID", "NETNL_BAZIBO_APPLE_ISSUER_ID", "NETNL_BAZIBO_APPLE_PRIVATE_KEY")
    }
    apple_key = None
    if any(apple_parts.values()):
        missing = [var for var, value in apple_parts.items() if not value]
        if missing:
            raise SettingsError(f"Apple In-App Purchase key incomplete: {', '.join(missing)} missing")
        pem = apple_parts["NETNL_BAZIBO_APPLE_PRIVATE_KEY"].replace("\\n", "\n").encode()
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec

            private = serialization.load_pem_private_key(pem, password=None)
        except (ValueError, TypeError):
            raise SettingsError("NETNL_BAZIBO_APPLE_PRIVATE_KEY must be the .p8 key (PEM)") from None
        if not isinstance(private, ec.EllipticCurvePrivateKey):
            raise SettingsError("NETNL_BAZIBO_APPLE_PRIVATE_KEY must be an EC (.p8) key")
        apple_key = store_verify.AppleKey(
            key_id=apple_parts["NETNL_BAZIBO_APPLE_KEY_ID"],
            issuer_id=apple_parts["NETNL_BAZIBO_APPLE_ISSUER_ID"],
            private_key_pem=pem,
        )

    def flag01(var: str) -> bool:
        value = env.get(var, "0")
        if value not in ("0", "1"):
            raise SettingsError(f"{var} must be 0 or 1: got {value!r}")
        return value == "1"

    per_minute = _resolve_numeric(env, "NETNL_BAZIBO_STORE_PER_MINUTE", 10)
    max_per_hour = _resolve_numeric(env, "NETNL_BAZIBO_STORE_MAX_PER_HOUR", 60)
    if per_minute < 1 or max_per_hour < 1:
        raise SettingsError("NETNL_BAZIBO_STORE_PER_MINUTE and _MAX_PER_HOUR must be at least 1")
    return StoreClaimSettings(
        play_service_account=sa,
        play_products=_product_pairs(env, "NETNL_BAZIBO_PLAY_PRODUCTS", _DEFAULT_PLAY_PRODUCTS),
        homes={
            (a, p): h
            for var, default in (
                ("NETNL_BAZIBO_PLAY_PRODUCTS", _DEFAULT_PLAY_PRODUCTS),
                ("NETNL_BAZIBO_APPLE_PRODUCTS", _DEFAULT_APPLE_PRODUCTS),
            )
            for a, p, h in _product_triples(env, var, default)
        },
        play_allow_test=flag01("NETNL_BAZIBO_PLAY_ALLOW_TEST"),
        apple_key=apple_key,
        apple_products=_product_pairs(env, "NETNL_BAZIBO_APPLE_PRODUCTS", _DEFAULT_APPLE_PRODUCTS),
        apple_allow_sandbox=flag01("NETNL_BAZIBO_APPLE_ALLOW_SANDBOX"),
        per_minute=per_minute,
        max_per_hour=max_per_hour,
    )


# --- Nines unlock codes (MWest2020/nines #50 and #82; Mark, 15 Dec 2026) -----
#
# The same issuer as Bazibo's, its own key, salt, limits, origins, Stripe
# Payment Link and mail identity, all under `NETNL_NINES_*`. Loaded into a
# `BaziboSettings` with `product="nines"`, so activation, claim, webhook and
# issuance run the same tested code. The Nines apps never count a code (the
# Android app has no internet permission, the iOS app never takes a code), so
# the origins are the website's only.

_NINES_LINK_BASE_RE = re.compile(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/-]*)?#unlock=")
_NINES_DEFAULT_ORIGINS = ("https://worldofnines.com", "https://mwest2020.github.io")

# var -> (attribute, default). 5 devices, not Bazibo's 10: Nines is for one
# player (a PC, a laptop, a phone, a tablet), Bazibo for a family.
_NINES_NUMERIC_DEFAULTS = {
    "NETNL_NINES_DEVICE_LIMIT": ("device_limit", 5),
    "NETNL_NINES_AUTO_REVOKE_AT": ("auto_revoke_at", 50),
    "NETNL_NINES_ACTIVATE_PER_MINUTE": ("activate_per_minute", 10),
    "NETNL_NINES_CLAIM_PER_MINUTE": ("claim_per_minute", 10),
}


def _load_nines_isolated(env: Mapping[str, str], *, supporter: SupporterSettings | None) -> BaziboSettings | None:
    """`_load_nines`, but a wrong Nines setting turns Nines off (logged
    once at startup, `event=nines-config-error var=<the variable's name>`,
    never the message, which may quote a value) instead of refusing to
    start: the facade it shares with Bazibo's live payments must not go
    down over it. Nines' routes then do not exist; the game keeps a code it
    cannot count (offline first). `netnl-admin-serve` and a test that calls
    `_load_nines` directly see the full message."""
    try:
        return _load_nines(env, supporter=supporter)
    except SettingsError as exc:
        import logging

        names = re.findall(r"NETNL_[A-Z_]+", str(exc))
        logging.getLogger("netnl.nines").error(
            "event=nines-config-error var=%s", names[0] if names else "unknown"
        )
        return None


def _load_nines(env: Mapping[str, str], *, supporter: SupporterSettings | None) -> BaziboSettings | None:
    """Fail-fast (in `_load_nines_isolated`) on every half-configured state,
    like `_load_bazibo`. Without `NETNL_NINES_SIGNING_KEY` there is no Nines
    at all (`None`). With the key and `NETNL_NINES_DEVICE_SALT`, activation
    is on; the Stripe Payment Link (`NETNL_NINES_STRIPE_*`) is optional and
    needs the bridge's mail settings."""
    from netnl import bazibo  # local: keeps `cryptography` off the CLI import path

    raw_key = env.get("NETNL_NINES_SIGNING_KEY") or None
    stripe_secret = (env.get("NETNL_NINES_STRIPE_WEBHOOK_SECRET") or "").strip() or None
    stripe_link = (env.get("NETNL_NINES_STRIPE_PAYMENT_LINK_ID") or "").strip() or None
    if raw_key is None:
        if stripe_secret is not None:
            raise SettingsError(
                "NETNL_NINES_STRIPE_WEBHOOK_SECRET is set but NETNL_NINES_SIGNING_KEY is missing"
            )
        return None
    if (stripe_secret is None) != (stripe_link is None):
        missing = "NETNL_NINES_STRIPE_PAYMENT_LINK_ID" if stripe_link is None else "NETNL_NINES_STRIPE_WEBHOOK_SECRET"
        raise SettingsError(f"the Nines Stripe bridge is half configured: missing {missing}")
    wants_stripe = stripe_secret is not None
    if wants_stripe:
        if not stripe_secret.startswith("whsec_") or not stripe_secret.isprintable() or any(
            ch.isspace() for ch in stripe_secret
        ):
            raise SettingsError(
                "NETNL_NINES_STRIPE_WEBHOOK_SECRET must be a Stripe endpoint secret (whsec_..., value not shown)"
            )
        if not (stripe_link.startswith("plink_") and stripe_link[6:].isalnum() and len(stripe_link) <= 64):
            raise SettingsError(
                f"NETNL_NINES_STRIPE_PAYMENT_LINK_ID must be a Payment Link id (plink_...): got {stripe_link!r}"
            )
        if supporter is None:
            raise SettingsError(
                "NETNL_NINES_STRIPE_WEBHOOK_SECRET requires the mail settings of the BMC bridge: "
                "missing required environment variable: NETNL_BMC_WEBHOOK_SECRET"
            )
    raw_test = env.get("NETNL_NINES_STRIPE_ALLOW_TEST_MODE", "0")
    if raw_test not in ("0", "1"):
        raise SettingsError(f"NETNL_NINES_STRIPE_ALLOW_TEST_MODE must be '0' or '1': got {raw_test!r}")
    stripe_api_key, stripe_price = _load_stripe_claim(
        env, wants_stripe=wants_stripe, allow_test=raw_test == "1", prefix="NETNL_NINES_STRIPE"
    )

    seed = _decode_seed(raw_key, "NETNL_NINES_SIGNING_KEY")
    public_key = bazibo.public_key_from_seed(seed)
    expected_pub = (env.get("NETNL_NINES_PUBLIC_KEY") or "").strip()
    if expected_pub and bazibo.b64url_encode(public_key) != expected_pub.rstrip("="):
        raise SettingsError(
            "NETNL_NINES_SIGNING_KEY does not match NETNL_NINES_PUBLIC_KEY (wrong key in the secret?)"
        )

    raw_salt = env.get("NETNL_NINES_DEVICE_SALT") or None
    if raw_salt is None:
        raise SettingsError("missing required environment variable: NETNL_NINES_DEVICE_SALT")
    if len(raw_salt) < _MIN_DEVICE_SALT_LEN:
        raise SettingsError(
            f"NETNL_NINES_DEVICE_SALT must be at least {_MIN_DEVICE_SALT_LEN} characters "
            f"(got {len(raw_salt)}); generate one with: openssl rand -hex 32"
        )

    numeric: dict = {}
    for var, (attr, default) in _NINES_NUMERIC_DEFAULTS.items():
        numeric[attr] = _resolve_numeric(env, var, default)
    if numeric["device_limit"] < 1:
        raise SettingsError("NETNL_NINES_DEVICE_LIMIT must be at least 1")
    if numeric["auto_revoke_at"] <= numeric["device_limit"]:
        raise SettingsError("NETNL_NINES_AUTO_REVOKE_AT must be greater than NETNL_NINES_DEVICE_LIMIT")
    if numeric["activate_per_minute"] < 1:
        raise SettingsError("NETNL_NINES_ACTIVATE_PER_MINUTE must be at least 1")
    if numeric["claim_per_minute"] < 1:
        raise SettingsError("NETNL_NINES_CLAIM_PER_MINUTE must be at least 1")

    raw_origins = env.get("NETNL_NINES_ALLOWED_ORIGINS")
    if raw_origins is None:
        origins = _NINES_DEFAULT_ORIGINS
    else:
        origins = tuple(o.strip() for o in raw_origins.split(",") if o.strip())
        if not origins:
            raise SettingsError("NETNL_NINES_ALLOWED_ORIGINS must name at least one origin")
        for origin in origins:
            if not _ORIGIN_RE.fullmatch(origin):
                raise SettingsError(
                    f"NETNL_NINES_ALLOWED_ORIGINS entries must be bare https://host[:port] origins: got {origin!r}"
                )

    from netnl import bmc  # local, like `bazibo` above

    from_addr = (env.get("NETNL_NINES_MAIL_FROM") or "").strip() or None
    if from_addr is not None and not bmc.valid_recipient(from_addr):
        raise SettingsError(f"NETNL_NINES_MAIL_FROM must be one plain address: got {from_addr!r}")
    reply_to = (env.get("NETNL_NINES_MAIL_REPLY_TO") or "").strip() or None
    if reply_to is not None and not bmc.valid_recipient(reply_to):
        raise SettingsError(f"NETNL_NINES_MAIL_REPLY_TO must be one plain address: got {reply_to!r}")

    link_base = (env.get("NETNL_NINES_LINK_BASE") or "").strip() or None
    if link_base is not None and not _NINES_LINK_BASE_RE.fullmatch(link_base):
        raise SettingsError(
            "NETNL_NINES_LINK_BASE must be an https:// address ending in #unlock= "
            f"(a preview's page): got {link_base!r}"
        )

    return BaziboSettings(
        signing_seed=seed,
        public_key=public_key,
        enabled=True,
        link_base=link_base,
        extra_id=None,
        extra_title=None,
        min_amount=Decimal("0"),
        device_salt=raw_salt.encode("utf-8"),
        allowed_origins=origins,
        client_ip_header=env.get("NETNL_NINES_CLIENT_IP_HEADER", "CF-Connecting-IP"),
        stripe_webhook_secret=stripe_secret,
        stripe_payment_link_id=stripe_link,
        stripe_allow_test_mode=raw_test == "1",
        stripe_api_key=stripe_api_key,
        stripe_price_id=stripe_price,
        mail=BaziboMail(relay=None, from_addr=from_addr, from_name="Nines", reply_to=reply_to),
        product="nines",
        **numeric,
    )
