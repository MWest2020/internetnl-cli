"""Checking a store purchase with the store itself, for `POST
/bazibo/store-claim` (`netnl.bazibo_store`; Mark, 16 Dec 2026: "Straks moet
een aankoop overal onze apps kunnen vrijgeven").

Google Play: `purchases.products.get` of the Android Publisher API, with an
OAuth token for a service account that has read access to the app's
orders (`NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT`); refunds come from
`purchases.voidedpurchases.list` (`netnl-admin bazibo store-voided`).

Apple: `GET /inApps/v1/transactions/{id}` of the App Store Server API with
an In-App Purchase key (`NETNL_BAZIBO_APPLE_*`), whose answer is a JWS
signed by Apple. Every JWS (that answer, and the App Store Server
Notifications V2 `signedPayload`) is checked here offline: ES256 over the
leaf certificate of its `x5c` chain, the chain up to the pinned Apple Root
CA - G3, and Apple's two marker extensions on leaf and intermediate (the
same checks as Apple's own app-store-server-library, without OCSP).

Pure functions plus one injectable `Fetch` (method, url, headers, body) ->
(status, body), so the tests never reach Google or Apple. Nothing here logs
a token, a key or a purchase token.
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

Fetch = Callable[[str, str, dict, "bytes | None"], "tuple[int, bytes]"]

TIMEOUT_SECONDS = 10
_MAX_REPLY = 1_000_000


class StoreUnavailable(Exception):
    """The store could not be asked (network, timeout, 5xx, our own
    credentials refused). The buyer is told to try later (502 `store`)."""


class StoreNoAccess(StoreUnavailable):
    """The store answered, but about us rather than the purchase: our
    credentials have no access to that app (Play: no app by that package
    name for our service account, permission denied, project not linked;
    Apple: app or account unknown to our key, the key refused). Still 502
    `store` for the buyer, never `not-paid`; the voided sweep skips such a
    package with a warning instead of failing. `package` names the app."""

    def __init__(self, detail: str, package: str = ""):
        super().__init__(detail)
        self.package = package


def urllib_fetch(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    """The real `Fetch`: only ever called with fixed https hosts below."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:  # noqa: S310 - fixed https hosts
            return resp.status, resp.read(_MAX_REPLY)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(_MAX_REPLY)
        except OSError:
            raw = b""
        return exc.code, raw
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise StoreUnavailable(type(exc).__name__) from None


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


# --- the verdict ------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """`status`: `paid`, `not-paid` (pending, cancelled, unknown token or
    transaction), `refunded` (revoked by the store), `product` (another app
    or product than the one asked about), `test` (a test purchase this
    issuer is not set to accept). `key` is the idempotency key for a paid
    one (`play:<orderId>` / `apple:<originalTransactionId>`); `alt_key`
    another key the same purchase may be known by (a Play purchase token's
    hash, for refunds of an order without an order id)."""

    status: str
    key: str = ""
    alt_key: str = ""


# --- Google Play --------------------------------------------------------------

PLAY_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
PLAY_API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"


def play_token_key(purchase_token: str) -> str:
    """The key of a Play purchase that has no order id (a promo code):
    a SHA-256 of the purchase token, never the token itself."""
    digest = hashes.Hash(hashes.SHA256())
    digest.update(purchase_token.encode("utf-8"))
    return "play:tok:" + digest.finalize().hex()[:40]


class GoogleAuth:
    """An OAuth access token for a service account (JWT bearer grant),
    cached until a minute before it expires. Thread-safe."""

    def __init__(self, service_account: dict, fetch: Fetch, clock: Callable[[], float] = time.time):
        self._sa = service_account
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires = 0.0

    def _assertion(self, now: int) -> str:
        header = {"alg": "RS256", "typ": "JWT"}
        if self._sa.get("private_key_id"):
            header["kid"] = self._sa["private_key_id"]
        claims = {
            "iss": self._sa["client_email"],
            "scope": PLAY_SCOPE,
            "aud": self._sa.get("token_uri") or GOOGLE_TOKEN_URI,
            "iat": now,
            "exp": now + 3600,
        }
        signing_input = (
            b64url(json.dumps(header, separators=(",", ":")).encode())
            + "."
            + b64url(json.dumps(claims, separators=(",", ":")).encode())
        )
        key = serialization.load_pem_private_key(self._sa["private_key"].encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise StoreUnavailable("service account key is not RSA")
        sig = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return signing_input + "." + b64url(sig)

    def token(self) -> str:
        with self._lock:
            now = self._clock()
            if self._token is not None and now < self._expires - 60:
                return self._token
            body = urllib.parse.urlencode({
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": self._assertion(int(now)),
            }).encode()
            uri = self._sa.get("token_uri") or GOOGLE_TOKEN_URI
            if not uri.startswith("https://"):
                raise StoreUnavailable("token_uri is not https")
            status, raw = self._fetch(
                "POST", uri, {"Content-Type": "application/x-www-form-urlencoded"}, body
            )
            if status != 200:
                raise StoreUnavailable(f"google token http {status}")
            try:
                reply = json.loads(raw)
                token = reply["access_token"]
                expires_in = int(reply.get("expires_in", 3600))
            except (ValueError, KeyError, TypeError):
                raise StoreUnavailable("google token reply") from None
            if not isinstance(token, str) or not token:
                raise StoreUnavailable("google token reply")
            self._token, self._expires = token, now + expires_in
            return token


def play_check(
    auth: GoogleAuth, fetch: Fetch, *, package: str, product: str, purchase_token: str,
    allow_test: bool = False,
) -> Verdict:
    """`purchases.products.get` for one in-app product purchase."""
    url = (
        f"{PLAY_API}/{urllib.parse.quote(package, safe='')}/purchases/products/"
        f"{urllib.parse.quote(product, safe='')}/tokens/{urllib.parse.quote(purchase_token, safe='')}"
    )
    status, raw = fetch("GET", url, {"Authorization": f"Bearer {auth.token()}"}, None)
    if status != 200:
        # Our service account lacks access to the app (404
        # applicationNotFound, 401 permissionDenied, ...), the product is
        # not one of the app's, or Google itself (429, 5xx): not the
        # buyer's fault, and nothing to answer them but later.
        _play_raise_unless_token_problem(status, raw, package, "play")
        # What is left of 400/404/410 is about the purchase token itself:
        # unknown, malformed (Google answers 400 "Invalid Value" for a
        # token that was never issued) or no longer valid.
        return Verdict("not-paid")
    try:
        purchase = json.loads(raw)
    except ValueError:
        raise StoreUnavailable("play reply") from None
    if not isinstance(purchase, dict):
        raise StoreUnavailable("play reply")
    alt = play_token_key(purchase_token)
    order = purchase.get("orderId")
    key = f"play:{order}" if isinstance(order, str) and _ORDER_OK(order) else alt
    # A product id in the reply (newer replies carry it) must be the one asked.
    got_product = purchase.get("productId")
    if got_product is not None and got_product != product:
        return Verdict("product")
    state = purchase.get("purchaseState")
    if state == 1:
        return Verdict("refunded", key, alt)
    if state != 0:
        return Verdict("not-paid")
    # purchaseType: absent for a normal purchase; 0 test (license testers),
    # 1 promo code, 2 rewarded. A promo code is a gift of ours, so it counts.
    ptype = purchase.get("purchaseType")
    if ptype == 0 and not allow_test:
        return Verdict("test")
    if ptype == 2:
        return Verdict("not-paid")
    # Not acknowledged yet: Google refunds an unacknowledged purchase after
    # three days by itself, so no code before the app has acknowledged it
    # (it does so right after the purchase; asking again a moment later works).
    if purchase.get("acknowledgementState") != 1:
        return Verdict("not-paid")
    return Verdict("paid", key, alt)


# Reasons in a Google API error (`error.errors[].reason`,
# `error.details[].reason`) that are about our access to the app, not
# about the purchase token we asked for.
_PLAY_NO_ACCESS_REASONS = frozenset({
    "applicationNotFound", "permissionDenied", "forbidden", "insufficientPermissions",
    "projectNotLinked", "accessNotConfigured", "unauthorized", "authError",
    "SERVICE_DISABLED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "IAM_PERMISSION_DENIED",
})
_PLAY_NO_ACCESS_STATUSES = frozenset({"PERMISSION_DENIED", "UNAUTHENTICATED"})
# Reasons that say "later", not "no access" (Google sends some as 403).
_PLAY_LATER_REASONS = frozenset({
    "rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "dailyLimitExceeded",
    "RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED", "backendError", "internalError",
})
_PLAY_LATER_STATUSES = frozenset({"RESOURCE_EXHAUSTED", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED"})
# Not the token's fault either: the product id (from our own config) is
# not one of the app's products.
_PLAY_CONFIG_REASONS = frozenset({"productNotFound", "inappProductNotFound"})


def google_error(raw: bytes) -> tuple[frozenset[str], str]:
    """The reasons and the status of a Google API error body (empty when
    the body is not one). Reasons and statuses are fixed words, never a
    token, so they may be logged."""
    try:
        err = json.loads(raw).get("error")
    except (ValueError, AttributeError):
        return frozenset(), ""
    if not isinstance(err, dict):
        return frozenset(), ""
    reasons = set()
    for key in ("errors", "details"):
        items = err.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("reason"), str) and item["reason"]:
                    reasons.add(item["reason"][:64])
    status = err.get("status")
    return frozenset(reasons), status[:32] if isinstance(status, str) else ""


def _play_raise_unless_token_problem(
    status: int, raw: bytes, package: str, what: str, *, may_be_no_access: bool = True,
) -> str:
    """Raise for a non-200 Play answer, unless it is a 400/404/410 that
    is about the purchase token (the caller's `not-paid`); then return
    the detail for the log. `StoreNoAccess` when our service account
    cannot reach the app at all (and `may_be_no_access`: not once an
    earlier call proved it can)."""
    reasons, gstatus = google_error(raw)
    label = ",".join(sorted(reasons)) or gstatus or "-"
    detail = f"{what} http {status} {label}"
    if reasons & _PLAY_LATER_REASONS or gstatus in _PLAY_LATER_STATUSES or status == 429 or status >= 500:
        raise StoreUnavailable(detail)
    if reasons & _PLAY_NO_ACCESS_REASONS or gstatus in _PLAY_NO_ACCESS_STATUSES or status in (401, 403):
        if not may_be_no_access:
            raise StoreUnavailable(detail)
        raise StoreNoAccess(detail, package)
    if reasons & _PLAY_CONFIG_REASONS:
        raise StoreUnavailable(detail)
    if status not in (400, 404, 410):
        raise StoreUnavailable(detail)
    return detail


def _ORDER_OK(order: str) -> bool:  # noqa: N802 - reads like a constant check
    return 0 < len(order) <= 64 and all(ch.isalnum() or ch in ".-_" for ch in order)


def play_voided(auth: GoogleAuth, fetch: Fetch, *, package: str, start_ms: int, max_pages: int = 20) -> list[dict]:
    """`purchases.voidedpurchases.list` since `start_ms` (Google keeps 30
    days): every voided one-time purchase, as `{"orderId", "purchaseToken"}`
    dicts (either may be missing)."""
    out: list[dict] = []
    page_token: str | None = None
    for page in range(max_pages):
        query = {"startTime": str(start_ms), "maxResults": "1000"}
        if page_token:
            query["token"] = page_token
        url = (
            f"{PLAY_API}/{urllib.parse.quote(package, safe='')}/purchases/voidedpurchases?"
            + urllib.parse.urlencode(query)
        )
        status, raw = fetch("GET", url, {"Authorization": f"Bearer {auth.token()}"}, None)
        if status != 200:
            # No purchase token here: every 4xx is about us. `StoreNoAccess`
            # when the service account cannot reach the app at all (only
            # on the first page: a later one proves it can).
            raise StoreUnavailable(_play_raise_unless_token_problem(
                status, raw, package, "play voided", may_be_no_access=page == 0,
            ))
        try:
            reply = json.loads(raw)
        except ValueError:
            raise StoreUnavailable("play voided reply") from None
        for item in reply.get("voidedPurchases") or []:
            if isinstance(item, dict):
                out.append({k: item.get(k) for k in ("orderId", "purchaseToken")})
        page_token = (reply.get("tokenPagination") or {}).get("nextPageToken")
        if not page_token:
            break
    return out


# --- Apple: the signed data (JWS) ------------------------------------------------

# Apple Root CA - G3 (https://www.apple.com/certificateauthority/AppleRootCA-G3.cer),
# SHA-256 63:34:3A:BF:B8:9A:6A:03:EB:B5:7E:9B:3F:5F:A7:BE:7C:4F:5C:75:6F:30:17:B3:A8:C4:88:C3:65:3E:91:79,
# valid until 30 Apr 2039. The root of every App Store signed transaction and notification.
APPLE_ROOT_CA_G3_PEM = b"""-----BEGIN CERTIFICATE-----
MIICQzCCAcmgAwIBAgIILcX8iNLFS5UwCgYIKoZIzj0EAwMwZzEbMBkGA1UEAwwS
QXBwbGUgUm9vdCBDQSAtIEczMSYwJAYDVQQLDB1BcHBsZSBDZXJ0aWZpY2F0aW9u
IEF1dGhvcml0eTETMBEGA1UECgwKQXBwbGUgSW5jLjELMAkGA1UEBhMCVVMwHhcN
MTQwNDMwMTgxOTA2WhcNMzkwNDMwMTgxOTA2WjBnMRswGQYDVQQDDBJBcHBsZSBS
b290IENBIC0gRzMxJjAkBgNVBAsMHUFwcGxlIENlcnRpZmljYXRpb24gQXV0aG9y
aXR5MRMwEQYDVQQKDApBcHBsZSBJbmMuMQswCQYDVQQGEwJVUzB2MBAGByqGSM49
AgEGBSuBBAAiA2IABJjpLz1AcqTtkyJygRMc3RCV8cWjTnHcFBbZDuWmBSp3ZHtf
TjjTuxxEtX/1H7YyYl3J6YRbTzBPEVoA/VhYDKX1DyxNB0cTddqXl5dvMVztK517
IDvYuVTZXpmkOlEKMaNCMEAwHQYDVR0OBBYEFLuw3qFYM4iapIqZ3r6966/ayySr
MA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgEGMAoGCCqGSM49BAMDA2gA
MGUCMQCD6cHEFl4aXTQY2e3v9GwOAEZLuN+yRhHFD/3meoyhpmvOwgPUnPWTxnS4
at+qIxUCMG1mihDK1A3UT82NQz60imOlM27jbdoXt2QfyFMm+YhidDkLF1vLUagM
6BgD56KyKA==
-----END CERTIFICATE-----
"""

_LEAF_MARKER = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
_INTERMEDIATE_MARKER = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")
_MAX_JWS = 65_536


class BadSignedData(Exception):
    """Not a JWS signed by Apple's App Store (wrong shape, chain, marker
    or signature)."""


def apple_roots() -> tuple[bytes, ...]:
    """The DER of the trusted root(s)."""
    cert = x509.load_pem_x509_certificate(APPLE_ROOT_CA_G3_PEM)
    return (cert.public_bytes(serialization.Encoding.DER),)


def _has_ext(cert: x509.Certificate, oid: x509.ObjectIdentifier) -> bool:
    try:
        cert.extensions.get_extension_for_oid(oid)
    except x509.ExtensionNotFound:
        return False
    return True


def _valid_at(cert: x509.Certificate, at: datetime) -> bool:
    return cert.not_valid_before_utc <= at <= cert.not_valid_after_utc


def verify_apple_jws(jws: object, *, roots: tuple[bytes, ...], now: datetime) -> dict:
    """The payload of an App Store JWS, or `BadSignedData`. `roots`: the
    DER of the trusted roots (production: `apple_roots()`; the tests pass a
    root of their own). Never raises anything else on hostile input."""
    try:
        return _verify_apple_jws(jws, roots, now)
    except BadSignedData:
        raise
    except Exception as exc:  # noqa: BLE001 - hostile input: one answer for all of it
        raise BadSignedData(type(exc).__name__) from None


def _verify_apple_jws(jws: object, roots: tuple[bytes, ...], now: datetime) -> dict:
    if not isinstance(jws, str) or not jws or len(jws) > _MAX_JWS:
        raise BadSignedData("shape")
    parts = jws.split(".")
    if len(parts) != 3:
        raise BadSignedData("shape")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        payload = json.loads(_b64url_decode(parts[1]))
        sig = _b64url_decode(parts[2])
    except (ValueError, binascii.Error):
        raise BadSignedData("encoding") from None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise BadSignedData("shape")
    if header.get("alg") != "ES256":
        raise BadSignedData("alg")
    chain = header.get("x5c")
    if not isinstance(chain, list) or len(chain) != 3 or not all(isinstance(c, str) for c in chain):
        raise BadSignedData("x5c")
    try:
        ders = [base64.b64decode(c, validate=True) for c in chain]
    except (ValueError, binascii.Error):
        raise BadSignedData("x5c") from None
    if ders[2] not in roots:
        raise BadSignedData("root")
    leaf, inter, root = (x509.load_der_x509_certificate(d) for d in ders)
    for cert in (leaf, inter, root):
        if not _valid_at(cert, now):
            raise BadSignedData("expired")
    if not _has_ext(leaf, _LEAF_MARKER) or not _has_ext(inter, _INTERMEDIATE_MARKER):
        raise BadSignedData("marker")
    try:
        bc = inter.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound:
        raise BadSignedData("ca") from None
    if not bc.ca:
        raise BadSignedData("ca")
    try:
        inter.verify_directly_issued_by(root)
        leaf.verify_directly_issued_by(inter)
    except (ValueError, TypeError, InvalidSignature):
        raise BadSignedData("chain") from None
    pub = leaf.public_key()
    if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
        raise BadSignedData("leaf key")
    if len(sig) != 64:
        raise BadSignedData("signature")
    der_sig = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    try:
        pub.verify(der_sig, (parts[0] + "." + parts[1]).encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise BadSignedData("signature") from None
    return payload


# --- Apple: the App Store Server API ------------------------------------------------

APPLE_API = "https://api.storekit.itunes.apple.com"
APPLE_API_SANDBOX = "https://api.storekit-sandbox.itunes.apple.com"


@dataclass(frozen=True)
class AppleKey:
    """An In-App Purchase key (App Store Connect › Users and Access ›
    Integrations › In-App Purchase). `repr=False` on the key."""

    key_id: str
    issuer_id: str
    private_key_pem: bytes

    def __repr__(self) -> str:
        return f"AppleKey(key_id={self.key_id!r}, issuer_id=<set>, private_key=<set>)"


def apple_api_token(key: AppleKey, bundle: str, now: int) -> str:
    header = {"alg": "ES256", "kid": key.key_id, "typ": "JWT"}
    claims = {"iss": key.issuer_id, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1", "bid": bundle}
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    private = serialization.load_pem_private_key(key.private_key_pem, password=None)
    if not isinstance(private, ec.EllipticCurvePrivateKey):
        raise StoreUnavailable("apple key is not EC")
    r, s = decode_dss_signature(private.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return signing_input + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def apple_transaction_verdict(
    info: dict, *, bundle: str, product: str, allow_sandbox: bool
) -> Verdict:
    """The verdict for a verified `JWSTransactionDecodedPayload`."""
    if info.get("bundleId") != bundle or info.get("productId") != product:
        return Verdict("product")
    env = info.get("environment")
    if env != "Production" and not (allow_sandbox and env == "Sandbox"):
        return Verdict("test")
    # Family Sharing: a family member's own transaction of the purchaser's
    # one purchase. The code belongs to the purchaser (who can share it);
    # one purchase never makes a code per family member.
    if info.get("inAppOwnershipType", "PURCHASED") != "PURCHASED":
        return Verdict("not-paid")
    original = info.get("originalTransactionId")
    if not isinstance(original, str) or not original.isdigit() or len(original) > 24:
        return Verdict("not-paid")
    key = f"apple:{original}"
    if info.get("revocationDate") is not None:
        return Verdict("refunded", key)
    return Verdict("paid", key)


def apple_check(
    key: AppleKey, fetch: Fetch, *, bundle: str, product: str, transaction_id: str,
    roots: tuple[bytes, ...], now: datetime, allow_sandbox: bool = False,
) -> Verdict:
    """`GET /inApps/v1/transactions/{id}` (production; the sandbox only
    when `allow_sandbox` and production does not know the id, as Apple
    advises for TestFlight and App Review)."""
    bases = [APPLE_API] + ([APPLE_API_SANDBOX] if allow_sandbox else [])
    unknown_here = False  # an environment that knows the app said "no such transaction"
    no_access = ""
    for base in bases:
        token = apple_api_token(key, bundle, int(now.timestamp()))
        url = f"{base}/inApps/v1/transactions/{urllib.parse.quote(transaction_id, safe='')}"
        status, raw = fetch("GET", url, {"Authorization": f"Bearer {token}"}, None)
        code = apple_error_code(raw) if status != 200 else None
        if status == 404:
            if code is None or code in _APPLE_TXN_NOT_FOUND:
                unknown_here = True
            elif code in _APPLE_NO_ACCESS:
                no_access = f"apple http 404 {code}"
            else:  # the "retryable" not-founds, and whatever Apple adds
                raise StoreUnavailable(f"apple http 404 {code}")
            continue
        if status == 400:
            if code in _APPLE_NO_ACCESS:
                raise StoreNoAccess(f"apple http 400 {code}", bundle)
            if code is None or code in _APPLE_BAD_TXN_ID:
                return Verdict("not-paid")
            raise StoreUnavailable(f"apple http 400 {code}")
        if status in (401, 403):
            # Our key was refused (revoked, wrong issuer, no access to the app).
            raise StoreNoAccess(f"apple http {status} {code or '-'}", bundle)
        if status != 200:
            raise StoreUnavailable(f"apple http {status} {code or '-'}")
        try:
            signed = json.loads(raw).get("signedTransactionInfo")
        except (ValueError, AttributeError):
            raise StoreUnavailable("apple reply") from None
        try:
            info = verify_apple_jws(signed, roots=roots, now=now)
        except BadSignedData:
            raise StoreUnavailable("apple reply signature") from None
        return apple_transaction_verdict(info, bundle=bundle, product=product, allow_sandbox=allow_sandbox)
    if unknown_here or not no_access:
        return Verdict("not-paid")
    raise StoreNoAccess(no_access, bundle)


# App Store Server API error codes (`errorCode` in the body of a 4xx).
# The transaction id is not known in this environment: the buyer's answer.
_APPLE_TXN_NOT_FOUND = frozenset({4040010, 4040005})  # TransactionIdNotFound, OriginalTransactionIdNotFound
# A malformed id: InvalidTransactionIdError, InvalidOriginalTransactionIdError.
_APPLE_BAD_TXN_ID = frozenset({4000006, 4000008})
# About our key, not the transaction: AccountNotFound, AppNotFound, InvalidAppIdentifier.
_APPLE_NO_ACCESS = frozenset({4040001, 4040003, 4000002})


def apple_error_code(raw: bytes) -> int | None:
    try:
        code = json.loads(raw).get("errorCode")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)
