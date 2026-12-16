"""`GET /bazibo/claim?session_id=cs_...`: the buyer's code on screen, right
after paying (openspec/changes/add-bazibo-unlock, design.md D14; Mark,
1 Dec 2026, after a code mail bounced on a full inbox: "die moet 100% een
code krijgen").

The Stripe Payment Link redirects here after checkout with
`{CHECKOUT_SESSION_ID}` filled in. The page shows the code, a big unlock
button, the QR and a note that the code was mailed too, without depending
on that mail.

Order: per-IP rate limit -> session id shape -> global Stripe lookup cap ->
the Checkout Session from Stripe's API with our own key (a session of
another account is a 404 there; ours must be for our payment link, our
price when `NETNL_STRIPE_PRICE_ID` is set, `mode=payment`, live unless test
mode is allowed, and `payment_status=paid`) -> the code id, in one
`BEGIN IMMEDIATE` step keyed on the session id, the same key the webhook
uses (`bazibo_issuance`), so the page and the mail always carry the same
code:

- a row exists: its code (the code is re-derived from the code id, the
  row's issued day and the signing key; nothing new is stored). A hand
  resend (`<session>-resend<N>`, runbook bazibo-nl) is the code in the
  buyer's mail, so the newest code of the session and its resends that is
  not revoked wins. A row without a code id (`undeliverable`) gets one
  now, once.
- no row yet (the page was faster than the webhook): a `shown` row with a
  new code id and a watch row; the webhook then mails that same code.

Every other outcome is a friendly page without a code: unknown or foreign
session, not paid (yet), all codes revoked, Stripe unreachable, too many
requests. Every reply is `Cache-Control: no-store` (the `/bazibo/*`
middleware in `api.py`) and has a CSP of its own that allows only the
page's own inline stylesheet, by hash.

Logged: the outcome, the session id and the code id. Never the code.

Nines (MWest2020/nines #82, Mark 15 Dec 2026) has the same page at
`GET /nines/claim`, for its own Payment Link, key and tables
(`settings.nines`), with its own texts.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from netnl import bazibo, mail, store
from netnl.demo import _client_ip_key
from netnl.settings import BaziboSettings, Settings

_logger = logging.getLogger("netnl.bazibo")

PATH = "/bazibo/claim"
NINES_PATH = "/nines/claim"
PATHS = {"bazibo": PATH, "nines": NINES_PATH}
# What the Payment Link's after-completion redirect is set to; Stripe fills
# in the session id.
REDIRECT_URL = "https://api.westerweel.work/bazibo/claim?session_id={CHECKOUT_SESSION_ID}"
NINES_REDIRECT_URL = "https://api.westerweel.work/nines/claim?session_id={CHECKOUT_SESSION_ID}"

STRIPE_API = "https://api.stripe.com"
STRIPE_TIMEOUT_SECONDS = 10
# All claims together, whatever their client IP: Stripe's API is the
# expensive part, and a client that picks its own IP key (an ingress that
# passes the header through) must not be able to spend it freely.
GLOBAL_LOOKUPS_PER_MINUTE = 120

_SESSION_RE = re.compile(r"^cs_(live|test)_[A-Za-z0-9]{1,200}$")


# --- Stripe -----------------------------------------------------------------


class StripeNotFound(Exception):
    """Stripe does not know this session for our key (unknown, another
    account, or the other mode)."""


class StripeUnavailable(Exception):
    """Anything else: network, timeout, 5xx, our key refused."""


Fetch = Callable[[str, str], dict]


def urllib_fetch(api_key: str, session_id: str) -> dict:
    """`GET /v1/checkout/sessions/<id>?expand[]=line_items` with our key.
    The session id is validated before this is called; it is quoted
    anyway."""
    url = (
        f"{STRIPE_API}/v1/checkout/sessions/{urllib.parse.quote(session_id, safe='')}"
        "?expand%5B%5D=line_items"
    )
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {api_key}",
        "Stripe-Version": "2024-06-20",
    })
    try:
        with urllib.request.urlopen(req, timeout=STRIPE_TIMEOUT_SECONDS) as resp:  # noqa: S310 - fixed https host
            return json.loads(resp.read(1_000_000))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise StripeNotFound() from None
        raise StripeUnavailable(f"http {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise StripeUnavailable(type(exc).__name__) from None


def check_session(session: object, *, session_id: str, bz: BaziboSettings) -> str:
    """`"paid"`; `"pending"` (ours, complete, the money not yet in: an
    async method); `"unpaid"` (ours, checkout not finished); `"foreign"`
    (not a Bazibo purchase of this account and mode, or expired)."""
    if not isinstance(session, dict):
        return "foreign"
    if session.get("object") != "checkout.session" or session.get("id") != session_id:
        return "foreign"
    if session.get("payment_link") != bz.stripe_payment_link_id:
        return "foreign"
    if session.get("mode") != "payment":
        return "foreign"
    live = session.get("livemode")
    if not isinstance(live, bool) or (not live and not bz.stripe_allow_test_mode):
        return "foreign"
    if bz.stripe_price_id is not None:
        items = session.get("line_items")
        data = items.get("data") if isinstance(items, dict) else None
        prices = [
            (item.get("price") or {}).get("id")
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and isinstance(item.get("price"), dict)
        ]
        if bz.stripe_price_id not in prices:
            return "foreign"
    status = session.get("status")
    if status == "expired":
        return "foreign"
    if status != "complete" or session.get("payment_status") != "paid":
        # `open` (checkout not finished) or complete but not yet settled
        # (an async method): no code; only the latter refreshes.
        return "pending" if status == "complete" else "unpaid"
    return "paid"


# --- rate limits, memory only (same structure as `bazibo_activation`) -------
#
# Per client IP: a bounded LRU, so a flood of fresh (spoofed) keys pushes
# out old ones and never folds real clients into one bucket. The global cap
# on Stripe lookups is a separate window, so no number of IP keys can evict
# it.

_MAX_BUCKETS = 4096
_WINDOW_SECONDS = 60.0

_rate_lock = threading.Lock()
_rate: "OrderedDict[str, deque[float]]" = OrderedDict()
# One global window per product, so Nines' claims can never use up Bazibo's.
_global: "dict[str, deque[float]]" = {}


def reset_state() -> None:
    with _rate_lock:
        _rate.clear()
        _global.clear()


def _take(bucket: "deque[float]", per_minute: int, now: float) -> bool:
    cutoff = now - _WINDOW_SECONDS
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= per_minute:
        return False
    bucket.append(now)
    return True


def _allow(key: str, per_minute: int, now: float) -> bool:
    with _rate_lock:
        bucket = _rate.get(key)
        if bucket is None:
            bucket = deque()
            _rate[key] = bucket
            while len(_rate) > _MAX_BUCKETS:
                _rate.popitem(last=False)
        else:
            _rate.move_to_end(key)
        return _take(bucket, per_minute, now)


def _allow_global(per_minute: int, now: float, product: str = "bazibo") -> bool:
    with _rate_lock:
        return _take(_global.setdefault(product, deque()), per_minute, now)


# --- the code for a session ----------------------------------------------


@dataclass(frozen=True)
class Claimed:
    code_id: str
    created_at: str
    new: bool


def claim(conn: sqlite3.Connection, session_id: str, now: datetime, product: str = "bazibo") -> Claimed | None:
    """The code id to show for a paid session, or `None` when the session
    has codes and every one is revoked. One `BEGIN IMMEDIATE` step, so a
    concurrent webhook or a second claim sees the row this one writes and
    never draws a second code id for the session.

    - The newest code that is not revoked among the session's own row and
      its hand resends wins.
    - A new code id is drawn only when the session has no code at all: no
      row, or only an `undeliverable` row without one. A revoked code is
      never replaced by a fresh one here.
    - A resend without the session's own row (a hand issue before any
      webhook) gets a `shown` row with the resend's code id and issued day,
      so a late webhook mails that same code, not a second one."""
    now_iso = store.utcnow_iso(lambda: now)
    resend_re = re.compile(re.escape(session_id) + r"-resend[0-9]+")
    conn.execute("BEGIN IMMEDIATE")
    try:
        primary = None
        chosen = None
        any_code = False
        for row in store.bazibo_session_rows(conn, session_id, product):
            if row["txn_id"] == session_id:
                primary = row
            elif not resend_re.fullmatch(row["txn_id"]):
                continue
            if row["code_id"]:
                any_code = True
                if chosen is None and store.bazibo_revocation(conn, row["code_id"], product) is None:
                    chosen = Claimed(code_id=row["code_id"], created_at=row["created_at"], new=False)

        if chosen is None and not any_code:
            code_id = bazibo.new_code_id().hex()
            if primary is None:
                store.insert_bazibo_issuance(
                    conn, txn_id=session_id, code_id=code_id, state=store.BAZIBO_SHOWN,
                    attempts=0, created_at=now_iso, updated_at=now_iso, product=product,
                )
                store.watch_bazibo(conn, session_id, now_iso, product)
                created_at = now_iso
            else:
                store.set_bazibo_issuance_code_id(conn, session_id, code_id, product)
                created_at = primary["created_at"]
            store.record_audit(
                conn, at=now_iso, credential=None, event=f"{product}-claim-issue",
                detail=f"txn={mail.safe_ref(session_id)} code_id={code_id}",
            )
            chosen = Claimed(code_id=code_id, created_at=created_at, new=True)
        elif primary is None:
            # Only resends. A valid one: tie the session to its code (a late
            # webhook mails that code). All revoked: an `undeliverable` row,
            # which the webhook skips, so it never mails a fresh code either.
            tie = chosen or next(
                Claimed(code_id=row["code_id"], created_at=row["created_at"], new=False)
                for row in store.bazibo_session_rows(conn, session_id, product)
                if row["code_id"] and resend_re.fullmatch(row["txn_id"])
            )
            store.insert_bazibo_issuance(
                conn, txn_id=session_id, code_id=tie.code_id,
                state=store.BAZIBO_SHOWN if chosen is not None else store.SUPPORTER_UNDELIVERABLE,
                attempts=0, created_at=tie.created_at, updated_at=now_iso, product=product,
            )
            if chosen is not None:
                store.watch_bazibo(conn, session_id, now_iso, product)
            store.record_audit(
                conn, at=now_iso, credential=None, event=f"{product}-claim-tie",
                detail=f"txn={mail.safe_ref(session_id)} code_id={tie.code_id}",
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return chosen


def known(conn: sqlite3.Connection, session_id: str, product: str = "bazibo") -> bool:
    """Whether the session already has a code: a row only a signed webhook,
    an earlier verified claim or an operator writes. Such sessions are not
    charged to the global lookup cap, so random ids cannot crowd out real
    buyers (they are still verified with Stripe)."""
    return any(
        row["code_id"] for row in store.bazibo_session_rows(conn, session_id, product)
        if row["txn_id"] == session_id
    )


def _known_blocking(settings: Settings, session_id: str, product: str = "bazibo") -> bool:
    conn = store.connect(settings.db)
    try:
        return known(conn, session_id, product)
    finally:
        conn.close()


def _claim_blocking(settings: Settings, session_id: str, now: datetime, product: str = "bazibo") -> Claimed | None:
    conn = store.connect(settings.db)
    try:
        return claim(conn, session_id, now, product)
    finally:
        conn.close()


# --- the page -------------------------------------------------------------

_CSS = """\
*{box-sizing:border-box}
body{margin:0;background:#fdf8f0;color:#1a1a1a;font:16px/1.5 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:560px;margin:0 auto;padding:24px 16px 40px}
.card{background:#fff;border:1px solid #eadfcf;border-radius:12px;padding:24px}
h1{font-size:22px;margin:0 0 8px}
p{margin:0 0 14px}
.en{color:#555}
.btn{display:block;text-align:center;background:#2f7d4f;color:#fff;text-decoration:none;border-radius:10px;padding:18px 16px;font-size:20px;font-weight:700;margin:18px 0}
.btn span{display:block;font-size:15px;font-weight:400}
.qr{text-align:center;margin:8px 0 16px}
.qr svg{width:200px;height:200px}
.code{font-family:"SFMono-Regular",Consolas,Menlo,monospace;font-size:13px;word-break:break-all;background:#f4f1ea;border-radius:6px;padding:12px 14px;margin:0 0 16px;user-select:all}
.small{font-size:14px}
a{color:#2f7d4f}
hr{border:none;border-top:1px solid #eadfcf;margin:20px 0}
"""

CSP = (
    "default-src 'none'; "
    f"style-src 'sha256-{base64.b64encode(hashlib.sha256(_CSS.encode()).digest()).decode()}'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)

_PAGE = """\
<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
{refresh}<title>{title}</title>
<style>{css}</style>
</head>
<body>
<main><div class="card">
{body}
</div></main>
</body>
</html>
"""

_CODE_BODY = """\
<h1>Dank je wel! <span lang="en" class="en">Thank you!</span></h1>
<p>Je betaling is gelukt. Hier is je code voor de volledige versie van Bazibo.<br>
<span lang="en" class="en">Your payment went through. Here is your code for the full version of Bazibo.</span></p>
<a class="btn" href="{link}">Ontgrendel Bazibo<span lang="en">Unlock Bazibo</span></a>
<p class="small">Open deze pagina op het apparaat waarop gespeeld wordt, of scan de QR-code met dat apparaat.<br>
<span lang="en" class="en">Open this page on the device your child plays on, or scan the QR code with that device.</span></p>
<div class="qr" role="img" aria-label="QR-code / QR code">{qr}</div>
<p class="small">Of vul de code zelf in bij Bazibo: <span lang="en" class="en">Or enter the code in Bazibo yourself:</span></p>
<div class="code">{code}</div>
<p class="small">Werkt de knop niet? <a href="{link_pages}">Gebruik deze link</a>.
<span lang="en" class="en">Button not working? <a href="{link_pages}">Use this link</a>.</span></p>
<hr>
<p class="small">We hebben de code ook naar je gemaild. Komt die mail niet aan, bewaar dan deze code. De code werkt in alle browsers van je gezin (tot {device_limit} apparaten) en in de Android-app vanaf versie 1.17 (Instellingen › Al een code?), niet in de iPhone- en iPad-app.<br>
<span lang="en" class="en">We also mailed it to you. If that mail does not arrive, keep this code. It works in every browser of your family (up to {device_limit} devices) and in the Android app from version 1.17 (Settings › Already have a code?), not in the iPhone and iPad app.</span></p>
{apps}{contact}"""

# Nines (MWest2020/nines #82): web only. It names the Android app's own way
# to buy, and the iOS app not at all.
_NINES_CODE_BODY = """\
<h1>Dank je wel! <span lang="en" class="en">Thank you!</span></h1>
<p>Je betaling is gelukt. Hier is je code: hij ontgrendelt alles na Junior Village.<br>
<span lang="en" class="en">Your payment went through. Here is your code: it unlocks everything after Junior Village.</span></p>
<a class="btn" href="{link}">Open Nines<span lang="en">Open Nines</span></a>
<p class="small">Speel je op een andere computer? Scan de QR-code met dat apparaat, of open daar de link uit je mail.<br>
<span lang="en" class="en">Playing on another computer? Scan the QR code with that device, or open the link from your mail there.</span></p>
<div class="qr" role="img" aria-label="QR-code / QR code">{qr}</div>
<p class="small">Of vul de code zelf in bij de slagboom naar Medior City: <span lang="en" class="en">Or enter the code yourself at the barrier to Medior City:</span></p>
<div class="code">{code}</div>
<p class="small">Werkt de knop niet? <a href="{link_pages}">Gebruik deze link</a>.
<span lang="en" class="en">Button not working? <a href="{link_pages}">Use this link</a>.</span></p>
<hr>
<p class="small">We hebben de code ook naar je gemaild. Komt die mail niet aan, bewaar dan deze code. De code werkt in de browser op maximaal {device_limit} apparaten. In de Android-app koop je via Google Play.<br>
<span lang="en" class="en">We also mailed it to you. If that mail does not arrive, keep this code. It works in the browser on up to {device_limit} devices. In the Android app you buy through Google Play.</span></p>
{contact}"""

_CONTACT = """<p class="small">Vragen? <span lang="en" class="en">Questions?</span> <a href="mailto:{addr}">{addr}</a></p>"""

_MESSAGES = {
    "unpaid": (
        "Je betaling is nog niet rond",
        "We zien nog geen afgeronde betaling. Bij sommige betaalmethodes duurt dat even; deze pagina "
        "ververst zichzelf. Zodra de betaling binnen is, staat je code hier en krijg je hem ook per mail.",
        "Your payment is not complete yet",
        "We do not see a completed payment yet. Some payment methods take a moment; this page "
        "refreshes itself. As soon as the payment is in, your code appears here and is mailed to you too.",
    ),
    "unknown": (
        "Deze betaling kennen we niet",
        "Met deze link vinden we geen betaling voor Bazibo. Heb je net betaald? Je code komt ook per mail.",
        "We do not know this payment",
        "We cannot find a Bazibo payment for this link. Did you just pay? Your code is also sent by email.",
    ),
    "revoked": (
        "Deze code werkt niet meer",
        "De code van deze betaling is ingetrokken. Neem contact met ons op, dan helpen we je verder.",
        "This code no longer works",
        "The code of this payment was revoked. Please get in touch and we will help you.",
    ),
    "unavailable": (
        "Even geduld",
        "We kunnen je betaling nu niet controleren. Probeer het over een minuut opnieuw. Je code komt ook per mail.",
        "One moment, please",
        "We cannot check your payment right now. Please try again in a minute. Your code is also sent by email.",
    ),
    "rate": (
        "Even geduld",
        "Te veel verzoeken achter elkaar. Probeer het over een minuut opnieuw.",
        "One moment, please",
        "Too many requests in a row. Please try again in a minute.",
    ),
    "off": (
        "Even geduld",
        "Deze pagina is nu niet beschikbaar. Je code komt per mail.",
        "One moment, please",
        "This page is not available right now. Your code is sent by email.",
    ),
}


def _contact(bz: BaziboSettings) -> str:
    addr = bz.mail.reply_to
    return _CONTACT.format(addr=html.escape(addr, quote=True)) if addr else ""


def _page(body: str, *, refresh: bool = False, title: str = "Bazibo") -> str:
    return _PAGE.format(
        css=_CSS, body=body, title=title,
        refresh='<meta http-equiv="refresh" content="15">\n' if refresh else "",
    )


def render_code(code: str, bz: BaziboSettings) -> str:
    """Interpolates only the code (base64url, `.` and the prefix), its two
    links (fixed prefixes plus the code), the QR (generated from the link)
    and operator settings, every one escaped."""
    import segno

    nines = bz.product == "nines"
    link, link_pages = bazibo.links(code, bazibo.FORMATS[bz.product], bz.link_base)
    qr = segno.make(link, error="m", micro=False).svg_inline(scale=5, border=4, light="#fff")
    return _page((_NINES_CODE_BODY if nines else _CODE_BODY).format(
        link=html.escape(link, quote=True),
        link_pages=html.escape(link_pages, quote=True),
        code=html.escape(code, quote=True),
        qr=qr,
        device_limit=int(bz.device_limit),
        contact=_contact(bz),
        **({} if nines else {"apps": _apps(bz)}),
    ), title="Nines" if nines else "Bazibo")


def _apps(bz: BaziboSettings) -> str:
    """The five-language "10 in Bazibo, 3 in each other app" lines
    (`NETNL_BAZIBO_MAIL_ALL_APPS=1`), or nothing."""
    if not bz.mail_all_apps:
        return ""
    lines = mail.all_apps_lines(bz.app_limits)
    return "".join(
        f'<p class="small" lang="{lang}">{html.escape(text, quote=True)}</p>\n' for lang, text in lines
    )


def render_message(
    kind: str, bz: BaziboSettings | None, *, refresh: bool = False, product: str | None = None
) -> str:
    product = product or (bz.product if bz is not None else "bazibo")
    name = "Nines" if product == "nines" else "Bazibo"
    h_nl, p_nl, h_en, p_en = (part.replace("Bazibo", name) for part in _MESSAGES[kind])
    body = (
        f"<h1>{html.escape(h_nl)}</h1>\n<p>{html.escape(p_nl)}</p>\n"
        f'<h1 lang="en" class="en">{html.escape(h_en)}</h1>\n<p lang="en" class="en">{html.escape(p_en)}</p>\n'
        + (_contact(bz) if bz is not None else "")
    )
    return _page(body, refresh=refresh, title=name)


def _reply(status: int, content: str, headers: dict | None = None) -> HTMLResponse:
    out = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
    out.update(headers or {})
    return HTMLResponse(content, status_code=status, headers=out)


def register_routes(app: FastAPI, settings: Settings, bz: BaziboSettings | None = None) -> None:
    """Only while the product's Stripe webhook and API key are set
    (`NETNL_STRIPE_*`, or `NETNL_NINES_STRIPE_*` for `bz=settings.nines`);
    without them its claim path is the ordinary 501."""
    bz = bz if bz is not None else settings.bazibo
    if bz is None or not bz.stripe_webhook_secret or not bz.stripe_api_key:
        return
    api_key = bz.stripe_api_key
    product = bz.product
    path = PATHS[product]
    # Bazibo's buckets are keyed on the IP alone, as before.
    bucket = "" if product == "bazibo" else product + ":"

    @app.get(path)
    async def claim_page(request: Request) -> HTMLResponse:
        if not bz.enabled:
            return _reply(503, render_message("off", bz))
        key = bucket + _client_ip_key(request, bz.client_ip_header)
        if not _allow(key, bz.claim_per_minute, time.monotonic()):
            return _reply(429, render_message("rate", bz), {"Retry-After": "60"})

        values = request.query_params.getlist("session_id")
        session_id = values[0] if len(values) == 1 else ""
        if not _SESSION_RE.fullmatch(session_id):
            _logger.info("event=%s-claim outcome=malformed", product)
            return _reply(404, render_message("unknown", bz))
        ref = mail.safe_ref(session_id)

        try:
            seen = await run_in_threadpool(_known_blocking, settings, session_id, product)
        except sqlite3.Error:
            seen = False
        if not seen and not _allow_global(GLOBAL_LOOKUPS_PER_MINUTE, time.monotonic(), product):
            _logger.warning("event=%s-claim outcome=global-rate txn_id=%s", product, ref)
            return _reply(429, render_message("rate", bz), {"Retry-After": "60"})

        fetch: Fetch = request.app.state.stripe_fetch
        try:
            session = await run_in_threadpool(fetch, api_key, session_id)
        except StripeNotFound:
            _logger.info("event=%s-claim outcome=unknown txn_id=%s", product, ref)
            return _reply(404, render_message("unknown", bz))
        except StripeUnavailable as exc:
            _logger.warning("event=%s-claim outcome=stripe-unavailable txn_id=%s reason=%s", product, ref, mail.safe_ref(str(exc)))
            return _reply(503, render_message("unavailable", bz), {"Retry-After": "60"})

        verdict = check_session(session, session_id=session_id, bz=bz)
        if verdict == "foreign":
            _logger.info("event=%s-claim outcome=foreign txn_id=%s", product, ref)
            return _reply(404, render_message("unknown", bz))
        if verdict in ("unpaid", "pending"):
            _logger.info("event=%s-claim outcome=%s txn_id=%s", product, verdict, ref)
            return _reply(200, render_message("unpaid", bz, refresh=verdict == "pending"))

        try:
            claimed = await run_in_threadpool(
                _claim_blocking, settings, session_id, request.app.state.now(), product
            )
        except sqlite3.OperationalError:
            # A locked database past the busy timeout: a friendly retry page,
            # not the JSON 500.
            _logger.warning("event=%s-claim outcome=db-busy txn_id=%s", product, ref)
            return _reply(503, render_message("unavailable", bz), {"Retry-After": "60"})
        if claimed is None:
            _logger.warning("event=%s-claim outcome=revoked txn_id=%s", product, ref)
            return _reply(410, render_message("revoked", bz))
        code = bazibo.mint(
            bz.signing_seed, day=bazibo.day_from_iso(claimed.created_at),
            code_id=bytes.fromhex(claimed.code_id), fmt=bazibo.FORMATS[product],
        )
        _logger.info("event=%s-claim outcome=%s txn_id=%s code_id=%s", product, "issued" if claimed.new else "shown", ref, claimed.code_id)
        return _reply(200, render_code(code, bz))
