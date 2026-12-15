"""Web unlock codes, format v1 — pure functions, no I/O. Bazibo's, and
since Nines #50/#82 (Mark, 15 Dec 2026) Nines' too: the same format with its
own prefix, domain string, key and links (`CodeFormat`, `NINES`), so a code
of one product never opens the other. Every function defaults to Bazibo's
format, so Bazibo's codes and links are byte for byte what they were.

The format is shared with the Bazibo verifier (a separate codebase) and is
fixed; see openspec/changes/add-bazibo-unlock/design.md, "Code format":

    code    = "BZB1." + b64url(payload) + "." + b64url(sig)   (no padding)
    payload = 16 bytes:
      [0]      version = 1
      [1]      product = 1 (full version)
      [2..5]   issued day, uint32 big-endian, days since 1970-01-01 UTC
      [6..15]  10 random bytes (the code id)
    sig     = Ed25519 over b"bazibo-unlock-v1" || payload   (64 bytes)

Ed25519 signatures are deterministic: the same seed, issued day and code id
always give the same code. `netnl.bazibo_issuance` relies on that to re-send
the *same* code on a retry after a mail failure, storing only the code id
and the row's creation timestamp, never the code itself.
"""

from __future__ import annotations

import base64
import binascii
import secrets
import struct
from dataclasses import dataclass
from datetime import date, datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

PREFIX = "BZB1."
DOMAIN = b"bazibo-unlock-v1"
VERSION = 1
PRODUCT_FULL = 1
CODE_ID_LEN = 10
PAYLOAD_LEN = 16
SIG_LEN = 64
# 5 + 22 + 1 + 86: the only length a well-formed v1 code can have. Checked
# before any decoding, so an oversized string is refused for free.
CODE_LEN = len(PREFIX) + 22 + 1 + 86

_EPOCH = date(1970, 1, 1)

LINK_PRIMARY = "https://bazibo.nl/#unlock="
LINK_PAGES = "https://mwest2020.github.io/bazibo/#unlock="


@dataclass(frozen=True)
class CodeFormat:
    """One product's code: its prefix, the domain string signed before the
    payload, and the two deep links a code is appended to. The payload and
    signature are the same for every product (16 + 64 bytes)."""

    product: str
    prefix: str
    domain: bytes
    link_primary: str
    link_pages: str

    @property
    def code_len(self) -> int:
        return len(self.prefix) + 22 + 1 + 86


BAZIBO = CodeFormat("bazibo", PREFIX, DOMAIN, LINK_PRIMARY, LINK_PAGES)
# Nines (MWest2020/nines src/core/unlock.ts; ~/.config/nines-unlock/FORMAT.md):
# "NINES1." + payload + "." + sig over b"nines-unlock-v1" || payload, 116
# characters; the game takes it from worldofnines.com/play/#unlock=.
NINES = CodeFormat(
    "nines", "NINES1.", b"nines-unlock-v1",
    "https://worldofnines.com/play/#unlock=", "https://mwest2020.github.io/nines/#unlock=",
)
FORMATS = {f.product: f for f in (BAZIBO, NINES)}


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes | None:
    if not value or any(ch not in _B64URL_ALPHABET for ch in value):
        return None
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return None


_B64URL_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


def public_key_from_seed(seed: bytes) -> bytes:
    key = Ed25519PrivateKey.from_private_bytes(seed)
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def new_code_id() -> bytes:
    return secrets.token_bytes(CODE_ID_LEN)


def day_number(moment: datetime) -> int:
    """Days since 1970-01-01 in UTC for `moment` (must be tz-aware)."""
    return (moment.astimezone(timezone.utc).date() - _EPOCH).days


def day_from_iso(iso: str) -> int:
    """Issued day for a stored `utcnow_iso()` timestamp (always `+00:00`)."""
    return day_number(datetime.fromisoformat(iso))


def mint(seed: bytes, *, day: int, code_id: bytes, fmt: CodeFormat = BAZIBO) -> str:
    if len(code_id) != CODE_ID_LEN:
        raise ValueError("code id must be 10 bytes")
    payload = struct.pack(">BBI", VERSION, PRODUCT_FULL, day) + code_id
    sig = Ed25519PrivateKey.from_private_bytes(seed).sign(fmt.domain + payload)
    return fmt.prefix + b64url_encode(payload) + "." + b64url_encode(sig)


@dataclass(frozen=True)
class VerifiedCode:
    code_id: bytes
    day: int

    @property
    def code_id_hex(self) -> str:
        return self.code_id.hex()


def verify(public_key: bytes, code: object, fmt: CodeFormat = BAZIBO) -> VerifiedCode | None:
    """Returns the verified code's id and day, or `None` for anything that
    is not a well-formed v1 code with a valid signature under `public_key`.
    Never raises on hostile input.
    """
    if not isinstance(code, str) or len(code) != fmt.code_len or not code.startswith(fmt.prefix):
        return None
    body = code[len(fmt.prefix):]
    parts = body.split(".")
    if len(parts) != 2:
        return None
    payload = _b64url_decode(parts[0])
    sig = _b64url_decode(parts[1])
    if payload is None or sig is None or len(payload) != PAYLOAD_LEN or len(sig) != SIG_LEN:
        return None
    # Canonical encoding only: a second spelling of the same bytes (non-zero
    # trailing bits in the last base64 character) would otherwise be a
    # second "code" for one code id.
    if b64url_encode(payload) != parts[0] or b64url_encode(sig) != parts[1]:
        return None
    version, product, day = struct.unpack(">BBI", payload[:6])
    if version != VERSION or product != PRODUCT_FULL:
        return None
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(sig, fmt.domain + payload)
    except InvalidSignature:
        return None
    return VerifiedCode(code_id=payload[6:], day=day)


def links(code: str, fmt: CodeFormat = BAZIBO, base: str | None = None) -> tuple[str, str]:
    """The two deep links for a code. A v1 code is base64url plus `.` and
    its prefix only, so it needs no URL-escaping. `base` (an operator's
    `NETNL_NINES_LINK_BASE`, a preview's address ending in `#unlock=`)
    replaces both."""
    if base is not None:
        return base + code, base + code
    return fmt.link_primary + code, fmt.link_pages + code
