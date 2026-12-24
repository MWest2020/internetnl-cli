# One code for all our apps: store buyers, home app, devices per app

Mark, 16 Dec 2026: "Straks moet een aankoop overal onze apps kunnen vrijgeven, zolang het niet in
strijd is met de T&C van de stores. En we moeten een mechanisme hebben dat een code niet x keer
gebruikt wordt, en daar moeten we duidelijk over zijn." And later the same day: "de appcode werkt
voor 10 devices van die app en 3x een andere app."

Everything here is a **preview**: it is off until the switches below are set, and the apps call it
only behind their `'test'` flags.

## The rules

- One code (`BZB1.…`, format unchanged: product byte 1) unlocks every app in the registry. Today
  that is Bazibo and Zirabo; Nines keeps its own `NINES1.` codes and code path.
- A code has a **home app**: where it was bought. Web purchases (Stripe, BMC) and every code from
  before: `bazibo`. A store purchase: the app it was made in (`NETNL_BAZIBO_PLAY_PRODUCTS` /
  `_APPLE_PRODUCTS`, third field). Kept server side in `bazibo_issuance.home`, so the apps' offline
  check never changes and old app versions keep working.
- **Devices per (code, app)**: up to the home limit in the home app (10), up to the guest limit in
  each other app (3). From `NETNL_BAZIBO_APP_LIMITS` (`app:home:guest`, comma-separated, the first
  entry must be `bazibo`), default `bazibo:10:3,zirabo:10:3`. A new app (bazibo-draw, bazibo-code,
  attago, later nines) is one more entry plus its app sending `"app": "<name>"`; no code change.
- **Abuse cap**: a code is revoked for every device once it has had `NETNL_BAZIBO_AUTO_REVOKE_AT`
  (default now 50) activations in all apps together. A device that comes back after being
  forgotten counts as one more activation, so forgetting never resets the road to the cap.
- **One device id is a different device in every app** (the app goes into the keyed hash), so a
  place in one app never counts in another. A device refused with 409 waits in line: it gets the next
  place that frees up in that app. A forgotten device that comes back joins the end of the line.
- **Self-service forget**: `POST /bazibo/devices/forget` frees places in one app. Nothing about a
  device is stored but a keyed hash of a random id, so a parent cannot pick a device by name: the
  choices are "all other devices" and "this device".

Wording, per app (apps, mail, claim page, site): "Werkt op 10 apparaten in Bazibo. In onze andere
apps op 3 apparaten per app. Zijn alle apparaten al in gebruik? Mail naar hallo@bazibo.nl, dan helpen
we je." No other app is named as an example (Mark, 24 Dec 2026: "Niet 1 app noemen"). The lines do
not promise that parents can remove old devices themselves: the apps' forget screen
(`apparaten-vergeten`) is off for players, so they name where to get help instead. In another app with a Bazibo code: "Deze
Bazibo-code werkt op 3 apparaten in Cortibo." The issuer's mail and claim page carry the first line
in NL/EN/DE/FR/ES with `NETNL_BAZIBO_MAIL_ALL_APPS=1` (`mail.all_apps_lines`). Each line ends with
"Deze code werkt in meerdere apps van ons. Zie welke: westerweel.work/code/" as plain text (English
/en/code/ for EN, DE, FR, ES; Mark, 23 and 24 Dec 2026: "Deze code werkt bij meerdere apps, zie
link"). Mail and claim page are outside the apps, so the address may be named there. The code's home
app is named by `_APP_NAMES` (Zirabo is called Cortibo since 18 Dec 2026; the app id stays `zirabo`).

## API (`https://api.westerweel.work`)

| Route | Body | Replies |
|---|---|---|
| `POST /bazibo/activate` | `{"code", "device", "app"?}` | 200 `{"status":"ok","devices","limit","home"}`; 409 `{"error":"limit","devices","limit","home"}`; 403 `revoked`; 400 `invalid`; 429 `rate`; 503 `off`; 403 `origin` |
| `POST /bazibo/devices/forget` | `{"code", "device", "app"?, "scope"?: "others"\|"this"}` | 200 `{"status":"ok","forgotten","devices","limit","home"}`; 404 `unknown` (scope `this`, device not counted); others as activate |
| `POST /bazibo/store-claim` | Play `{"store":"play","package","product","token"}`; Apple `{"store":"apple","bundle","product","transaction"}` | 200 `{"code","home"}`; 400 `invalid`/`product`; 402 `not-paid`; 410 `refunded`; 429 `rate`; 502 `store`; 503 `off` |
| `POST /bazibo/apple-notifications` | App Store Server Notifications V2 `{"signedPayload"}` | 200; 400 when not signed by Apple |

`app` defaults to `bazibo`, so every client from before is unchanged; `limit` is the limit of this
code in this app. Nines' `/nines/activate` replies are unchanged.

## How a store purchase is checked

- **Google Play**: `purchases.products.get` with the issuer's own service account
  (`NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT`, the JSON key). `purchaseState` 0 = paid, 1 = refunded/cancelled
  (410, and the code is revoked if one was issued), 2 = pending (402). License-tester purchases
  (`purchaseType` 0) count only with `NETNL_BAZIBO_PLAY_ALLOW_TEST=1`; promo codes count. A purchase
  the app has not acknowledged yet gets 402 (Google refunds those after three days by itself). Key:
  `play:<orderId>`, or `play:tok:<sha256 of the token>` for an order without an id.
  Refunds: `netnl-admin bazibo store-voided` (daily CronJob) reads `purchases.voidedpurchases` (29
  days, inside Google's 30) for every package and revokes those codes.
- **App Store**: `GET /inApps/v1/transactions/{id}` with an In-App Purchase key
  (`NETNL_BAZIBO_APPLE_KEY_ID`, `_ISSUER_ID`, `_PRIVATE_KEY`); the signed answer is checked offline
  against the pinned Apple Root CA - G3 (chain, Apple's marker extensions, ES256). Key:
  `apple:<originalTransactionId>`. `revocationDate` set = 410. A Family Sharing transaction
  (`inAppOwnershipType` `FAMILY_SHARED`) gets 402: one purchase, one code, the purchaser's. A refund
  notification for an order that has no code yet leaves a marker, so a claim racing it gets 410. Sandbox (TestFlight, App Review) only
  with `NETNL_BAZIBO_APPLE_ALLOW_SANDBOX=1`. Refunds: the notifications route (`REFUND`, `REVOKE`;
  `REFUND_REVERSED` lifts a refund revocation, never another kind).
- **402 `not-paid` versus 502 `store`**: 402 only when the store answered about the purchase itself
  (Play 400/404/410 about the token, such as 400 `invalid` "Invalid Value"; Apple 404
  `4040010`/`4040005`, 400 `4000006`/`4000008`). When the store cannot be asked about that app the answer
  is 502 `store`: Play 404 `applicationNotFound` (the service account has no access to the app in
  Play Console), 401/403 (`permissionDenied`, `projectNotLinked`, ...), 404 `productNotFound` (our
  product config), 429 and 5xx; Apple 401/403 (key refused), 404 `4040001`/`4040003` (account or
  app unknown to the key; production then still tries the sandbox when that is allowed), 400
  `4000002` and other 400s not about the id, the retryable 404s, 429 and 5xx. With
  `NETNL_BAZIBO_APPLE_ALLOW_SANDBOX=1`, a production "app unknown" plus a sandbox "no such
  transaction" is 402 (meant for TestFlight before release; leave the switch off after launch). The facade logs `event=bazibo-store-unavailable` with
  Google's reason or Apple's error code (never a token).
  `store-voided` skips a package the service account has no access to with `warning: no Play
  access for <package> ...` and still exits 0 when every reachable package was swept; any other
  failure on a package, or no package reachable at all, exits 1.
- One code per order: asking again (or a restore with another transaction id) returns the same code.
  A revoked-for-refund order gets 410, not a fresh code. New store codes are capped per hour
  (`NETNL_BAZIBO_STORE_MAX_PER_HOUR`, 60) apart from the web buyers' cap.

Stored: the order key, the code id, the home app, timestamps. Never the purchase token, an email, or
anything about the child. Logged: order key and code id only.

## Switches

| Variable | Default | |
|---|---|---|
| `NETNL_BAZIBO_STORE_CLAIM` | `0` | `1`: the store-claim and notification routes exist |
| `NETNL_BAZIBO_PLAY_SERVICE_ACCOUNT` | unset | Play is `off` (503) without it |
| `NETNL_BAZIBO_PLAY_PRODUCTS` | `work.westerweel.bazibo:unlock_all:bazibo,work.westerweel.zirabo:full_unlock:zirabo` | |
| `NETNL_BAZIBO_APPLE_KEY_ID` / `_ISSUER_ID` / `_PRIVATE_KEY` | unset | all three or none; Apple is `off` without them |
| `NETNL_BAZIBO_APPLE_PRODUCTS` | `work.westerweel.bazibo:unlock_all:bazibo` | |
| `NETNL_BAZIBO_PLAY_ALLOW_TEST`, `NETNL_BAZIBO_APPLE_ALLOW_SANDBOX` | `0` | preview testing only |
| `NETNL_BAZIBO_APP_LIMITS` | `bazibo:10:3,zirabo:10:3` | the app registry |
| `NETNL_BAZIBO_AUTO_REVOKE_AT` | `50` | was 100 |
| `NETNL_BAZIBO_MAIL_ALL_APPS` | `0` | `1`: the five-language line in mail and claim page |

Operator: `netnl-admin bazibo show <code_id>` now prints the home app, devices per app with their
limit, and the activations towards the cap.
