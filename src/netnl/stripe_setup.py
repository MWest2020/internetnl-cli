"""`netnl-stripe-setup`: create (or find) everything Stripe needs for the
Bazibo web unlock (openspec/changes/add-bazibo-unlock D12), through the
Stripe API, with a restricted key in `STRIPE_API_KEY`:

- the Product "Bazibo volledige versie (web)";
- a one-time Price of EUR 1.00;
- a Payment Link for it that redirects to the claim page after payment
  (`CLAIM_URL`, design.md D14; Checkout always asks for the buyer's email
  address);
- a Webhook Endpoint at https://api.westerweel.work/webhooks/stripe for
  `checkout.session.completed` and `checkout.session.async_payment_succeeded`.

Idempotent: every object carries the metadata `bazibo=web-unlock`, and an
object that exists is reused. Stripe shows a webhook endpoint's secret only
when it is created; for an endpoint that exists the secret is not printed
(`--new-webhook-secret` deletes and recreates it).

Prints the payment link's URL, `NETNL_STRIPE_PAYMENT_LINK_ID` and, for a new
endpoint, `NETNL_STRIPE_WEBHOOK_SECRET`, for the operator to put in the
`netnl-bridge` Secret. Nothing else is printed or logged: never the key, and
the secret only in that one line.

Restricted key permissions: Products, Prices, Payment Links and Webhook
Endpoints, each "Write". Test mode first: a test key makes test objects.

`--product nines` does the same for Nines' web unlock (MWest2020/nines #82):
the Product "Nines supporter unlock", EUR 1.00, metadata `nines=web-unlock`,
a Payment Link that redirects to https://api.westerweel.work/nines/claim and
an endpoint at https://api.westerweel.work/webhooks/stripe/nines; it prints
the `NETNL_NINES_STRIPE_*` names. Test mode first, live only on Mark's word.

`--claim-redirect-only PLINK` touches one existing Payment Link and nothing
else (no product, price or endpoint is looked up or made): it sets the
link's after-completion to a redirect to `CLAIM_URL` unless it already is
one. Needs only Payment Links "Write".
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import IO, Callable

API = "https://api.stripe.com"
TAG_KEY, TAG_VALUE = "bazibo", "web-unlock"
PRODUCT_NAME = "Bazibo volledige versie (web)"
UNIT_AMOUNT, CURRENCY = 100, "eur"
CONFIRMATION = "Bedankt! Je code komt binnen een paar minuten per mail. / Thanks! Your code arrives by email within minutes."
# Where a completed checkout lands (`netnl.bazibo_claim`); Stripe fills in
# the session id.
CLAIM_URL = "https://api.westerweel.work/bazibo/claim?session_id={CHECKOUT_SESSION_ID}"
ENDPOINT = "https://api.westerweel.work/webhooks/stripe"
EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")
API_VERSION = "2024-06-20"


# Per product: the metadata tag, the product's name, the claim page, the
# webhook endpoint and the settings' names (Bazibo's are the constants above).
PRODUCTS = {
    "bazibo": {
        "tag": (TAG_KEY, TAG_VALUE), "name": PRODUCT_NAME, "claim": CLAIM_URL,
        "endpoint": ENDPOINT, "env": "NETNL_STRIPE",
    },
    "nines": {
        "tag": ("nines", "web-unlock"), "name": "Nines supporter unlock",
        "claim": "https://api.westerweel.work/nines/claim?session_id={CHECKOUT_SESSION_ID}",
        "endpoint": "https://api.westerweel.work/webhooks/stripe/nines", "env": "NETNL_NINES_STRIPE",
    },
}

Requester = Callable[[str, str, list[tuple[str, str]]], dict]


class StripeError(Exception):
    pass


def urllib_requester(key: str, timeout: int = 30) -> Requester:
    """`(method, path, params) -> JSON`; form-encoded, as Stripe's API wants."""

    def request(method: str, path: str, params: list[tuple[str, str]]) -> dict:
        data = urllib.parse.urlencode(params).encode() if method == "POST" else None
        url = API + path + (("?" + urllib.parse.urlencode(params)) if method == "GET" and params else "")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Stripe-Version": API_VERSION,
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("error", {}).get("message", "")
            except Exception:  # noqa: BLE001
                message = ""
            raise StripeError(f"Stripe answered {exc.code} on {method} {path}: {message[:200]}") from None
        except urllib.error.URLError as exc:
            raise StripeError(f"Stripe not reachable ({type(exc.reason).__name__})") from None

    return request


def _tagged(obj: dict, tag: tuple[str, str] = (TAG_KEY, TAG_VALUE)) -> bool:
    return (obj.get("metadata") or {}).get(tag[0]) == tag[1]


def _list(request: Requester, path: str, params: list[tuple[str, str]]) -> list[dict]:
    out: list[dict] = []
    after = None
    for _ in range(20):  # at most 2000 objects
        page = request("GET", path, params + [("limit", "100")] + ([("starting_after", after)] if after else []))
        data = page.get("data") or []
        out.extend(data)
        if not page.get("has_more") or not data:
            break
        after = data[-1]["id"]
    return out


def _redirect_params(url: str) -> list[tuple[str, str]]:
    return [("after_completion[type]", "redirect"), ("after_completion[redirect][url]", url)]


def set_claim_redirect(request: Requester, link_id: str, url: str = CLAIM_URL,
                       tag: tuple[str, str] = (TAG_KEY, TAG_VALUE)) -> bool:
    """Point one existing Payment Link's after-completion at `url`. Returns
    whether it changed. Refuses a link without metadata
    `bazibo=web-unlock`: that is not ours to change."""
    link = request("GET", f"/v1/payment_links/{link_id}", [])
    if not _tagged(link, tag):
        raise StripeError(f"{link_id} has no metadata {tag[0]}={tag[1]}: not changed")
    after = link.get("after_completion") or {}
    if after.get("type") == "redirect" and (after.get("redirect") or {}).get("url") == url:
        return False
    updated = request("POST", f"/v1/payment_links/{link_id}", _redirect_params(url))
    got = updated.get("after_completion") or {}
    if got.get("type") != "redirect" or (got.get("redirect") or {}).get("url") != url:
        raise StripeError(f"{link_id}: Stripe did not keep the redirect")
    return True


def ensure(request: Requester, *, endpoint: str | None = None, new_secret: bool = False,
           which: str = "bazibo") -> dict:
    """Find or create the four objects. Returns what to print. `endpoint`
    defaults to the product's own webhook URL."""
    spec = PRODUCTS[which]
    endpoint = endpoint or spec["endpoint"]
    key, value = spec["tag"]
    tag = [(f"metadata[{key}]", value)]
    tagged = lambda obj: _tagged(obj, spec["tag"])  # noqa: E731
    made: list[str] = []

    product = next((p for p in _list(request, "/v1/products", [("active", "true")]) if tagged(p)), None)
    if product is None:
        product = request("POST", "/v1/products", [("name", spec["name"])] + tag)
        made.append("product")

    price = next((
        p for p in _list(request, "/v1/prices", [("product", product["id"]), ("active", "true")])
        if p.get("unit_amount") == UNIT_AMOUNT and p.get("currency") == CURRENCY and p.get("type") == "one_time"
    ), None)
    if price is None:
        price = request("POST", "/v1/prices", [
            ("product", product["id"]), ("unit_amount", str(UNIT_AMOUNT)), ("currency", CURRENCY),
        ] + tag)
        made.append("price")

    link = next((pl for pl in _list(request, "/v1/payment_links", [("active", "true")]) if tagged(pl)), None)
    if link is None:
        link = request("POST", "/v1/payment_links", [
            ("line_items[0][price]", price["id"]), ("line_items[0][quantity]", "1"),
        ] + _redirect_params(spec["claim"]) + tag)
        made.append("payment link")

    secret = None
    same_url = [h for h in _list(request, "/v1/webhook_endpoints", []) if h.get("url") == endpoint]
    foreign = [h for h in same_url if not tagged(h)]
    if foreign:
        # A second endpoint on the same URL would get every event twice with
        # another secret (401s and Stripe failure mails for days).
        raise StripeError(
            f"an endpoint for {endpoint} exists without metadata {key}={value} "
            f"({foreign[0]['id']}): tag it or delete it in the Dashboard, then run this again"
        )
    if not same_url or new_secret:
        # create first, delete the old ones after: never left without one
        hook = request("POST", "/v1/webhook_endpoints", [("url", endpoint), ("api_version", API_VERSION)] + [
            (f"enabled_events[{i}]", e) for i, e in enumerate(EVENTS)
        ] + tag)
        secret = hook.get("secret")
        made.append("webhook endpoint")
        for h in same_url:
            request("DELETE", f"/v1/webhook_endpoints/{h['id']}", [])

    return {
        "made": made,
        "livemode": bool(link.get("livemode")),
        "url": link.get("url"),
        "link_id": link["id"],
        "secret": secret,
    }


def main(argv: list[str] | None = None, *, stdout: IO[str] | None = None, stderr: IO[str] | None = None,
         env=None, requester: Requester | None = None) -> int:
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="netnl-stripe-setup", description=__doc__.split("\n\n")[0])
    parser.add_argument("--product", choices=sorted(PRODUCTS), default="bazibo",
                        help="whose web unlock: bazibo (default) or nines")
    parser.add_argument("--endpoint", default=None, help=f"webhook URL (default {ENDPOINT}, "
                        "or the product's own)")
    parser.add_argument("--new-webhook-secret", action="store_true",
                        help="delete and recreate the webhook endpoint, to get a new secret")
    parser.add_argument("--claim-redirect-only", metavar="PLINK",
                        help="only set this payment link's after-completion redirect to the claim page")
    args = parser.parse_args(argv)
    spec = PRODUCTS[args.product]
    if args.endpoint is None:
        args.endpoint = spec["endpoint"]
    if args.claim_redirect_only is not None and not (
        args.claim_redirect_only.startswith("plink_") and args.claim_redirect_only[6:].isalnum()
    ):
        print("error: --claim-redirect-only takes a Payment Link id (plink_...)", file=stderr)
        return 1
    if not args.endpoint.startswith("https://"):
        print("error: --endpoint must be an https:// URL", file=stderr)
        return 1
    if requester is None:
        key = (env.get("STRIPE_API_KEY") or "").strip()
        if not key.startswith(("rk_", "sk_")):
            print("error: set STRIPE_API_KEY to a restricted key (rk_test_... first)", file=stderr)
            return 1
        requester = urllib_requester(key)
    if args.claim_redirect_only is not None:
        try:
            changed = set_claim_redirect(requester, args.claim_redirect_only, spec["claim"], spec["tag"])
        except StripeError as exc:
            print(f"error: {exc}", file=stderr)
            return 1
        state = "set" if changed else "already set"
        print(f"{args.claim_redirect_only}: after-completion redirect to {spec['claim']} {state}", file=stdout)
        return 0
    try:
        r = ensure(requester, endpoint=args.endpoint, new_secret=args.new_webhook_secret, which=args.product)
    except StripeError as exc:
        print(f"error: {exc}", file=stderr)
        return 1
    print(f"mode: {'LIVE' if r['livemode'] else 'test'}", file=stdout)
    env_prefix = spec["env"]
    tag_text = "=".join(spec["tag"])
    print(f"created: {', '.join(r['made']) or f'nothing (all found by metadata {tag_text})'}", file=stdout)
    print(f"payment link: {r['url']}", file=stdout)
    print(f"{env_prefix}_PAYMENT_LINK_ID={r['link_id']}", file=stdout)
    if r["secret"]:
        print(f"{env_prefix}_WEBHOOK_SECRET={r['secret']}", file=stdout)
    else:
        print(f"{env_prefix}_WEBHOOK_SECRET: unchanged (the endpoint exists; Stripe shows a secret only "
              "at creation; --new-webhook-secret makes a new one)", file=stdout)
    if not r["livemode"]:
        print(f"test mode: set {env_prefix}_ALLOW_TEST_MODE=1 for these sessions to mint codes", file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
