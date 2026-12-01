# campus-cms

Back office for Campus (Django + DRF). The accountant creates courses, sets
their price (MXN) and, later, sees sales and stats. It also sells them:
checkout through a payment gateway (Stripe today), webhooks, orders, and the
course access in Open edX that comes with a payment. Open edX keeps the course
content (authored in Studio), users, enrollments and progress; the CMS owns
the product: price, sale status, marketing content, orders and payments.
Both sides are linked by the course key (`course-v1:Org+Number+Run`).

The admin UI lives in Campus (Nuxt, `/admin`); this service only exposes APIs.

## Running it (Tutor dev, from `plataforma-equipo`)

The Tutor plugin in `tutor/campuscms.py` (symlinked into `tutor-plugins/`) adds
the `campus-cms` container to `tutor dev`, with this repo mounted at `/app`, so
code changes reload on their own.

```bash
make update   # first time: enables the plugin, builds the image, runs init
```

`tutor dev do init` (part of `make update`) creates:

- the `campus_cms` MySQL database and user,
- the LMS service account `campus_cms_worker` (staff, no password) and its
  OAuth client-credentials application `campus-cms-service`,
- the CMS tables and the Contadores group (`migrate`).

- API: http://campus-cms.local.openedx.io:8010/api/health/
- Check the Open edX connection:
  `make tutor ARGS="dev exec campus-cms python manage.py check_openedx"`

## Who can do what

Nobody has a CMS password. People log in to the LMS, and the LMS JWT it keeps
in the `edx-jwt-cookie-header-payload` + `edx-jwt-cookie-signature` cookies
(shared domain) is the API credential: Campus' server joins the two cookies and
calls the CMS with `Authorization: JWT <header.payload.signature>`. The CMS
checks the signature with the LMS public key, the issuer and the audience, and
creates/updates the local user linked by the LMS `user_id` (`LmsAccount`).
Session auth is off for the API, so there is no CSRF to deal with.

Only members of the **Contadores** group (or superusers) can use the product
API. Grant or remove the role by Open edX username, even before their first
login:

```bash
make tutor ARGS="dev exec campus-cms python manage.py contador <username>"
make tutor ARGS="dev exec campus-cms python manage.py contador <username> --remove"
```

## API

| Method | URL | Who | Description |
|---|---|---|---|
| GET | `/api/health/` | anyone | Service and database are up |
| GET | `/api/v1/me/` | logged in | `{username, email, is_contador, course_org}` (`course_org`: the org of the courses the CMS creates or adopts) |
| GET | `/api/v1/catalog/` | anyone | Courses on sale, for the public site: `{id (course key), title, org, number, short_description, description, image, price, currency, on_sale, offer}` (`price` is the list price; `offer`: `{name, price, discount, ends_at}` of the running offer, or null) |
| GET | `/api/v1/catalog/{course_key}/` | anyone | One of them; archived courses are found too (`on_sale: false`), drafts and created ones aren't |
| POST | `/api/v1/checkout/` | logged in | `{"course_id", "code"?}` → `{"order_id", "checkout_url", "enrolled"}` (a 100% code enrolls right away: `checkout_url` null, `enrolled` true); errors `{"code": "course_not_found" \| "not_purchasable" \| "already_owned" \| "price_changed" \| "enrollment_failed" \| "payment_unavailable"` or a discount code error} |
| POST | `/api/v1/promotions/quote/` | anyone (logged in: also the per-person limit) | `{"course_id", "code"?}` → `{list_price, discount, price, free, code, code_ignored, promotion}`; errors `{"code": "invalid_code" \| "not_started" \| "expired" \| "not_applicable" \| "sold_out" \| "already_used" \| "too_many_attempts" \| "not_purchasable"}` |
| GET | `/api/v1/me/orders/` | logged in | The user's orders |
| POST | `/api/v1/agreements/redeem/` | logged in | `{"code", "course_id"}` → `{"order_id", "course_id"}`; errors `{"code": "invalid_code" \| "expired" \| "course_not_included" \| "already_enrolled" \| "too_many_attempts" \| "unavailable" \| "enrollment_failed"}` |
| POST | `/api/v1/webhooks/{gateway}/` | the gateway's signature | Payment gateway events: `/api/v1/webhooks/stripe/` for Stripe. 404 for an unknown gateway, 400 for an invalid signature |
| GET | `/api/v1/stats/?from=&to=` | contador | Dashboard figures for a period (dates `YYYY-MM-DD`, default last 30 days, up to a year) |
| GET | `/api/v1/orders/` | contador | Every order, 50 per page; `?status=`, `?access=`, `?course_key=`, `?origin=`, `?promotion=` (id), `?q=` (username or email) |
| GET, POST | `/api/v1/promotions/` | contador | Offers and discount codes, with `state` and `report` (uses, remaining, paid, refunded, revenue, discounts); `?q=`, `?kind=` |
| GET, PATCH, PUT, DELETE | `/api/v1/promotions/{id}/` | contador | Read / edit (the discount and the kind can't change once used) / delete (only while unused) |
| POST | `/api/v1/orders/{id}/retry-access/` | contador | Retry the Open edX access of an order now, without waiting for `reconcile_orders` |
| GET, POST | `/api/v1/products/` | contador | List (`?status=`) / create a product (JSON) |
| GET, PATCH, PUT, DELETE | `/api/v1/products/{id}/` | contador | Read / edit / delete (only before it exists in Open edX) |
| POST | `/api/v1/products/{id}/image/` | contador | Upload the image, multipart field `image` (JPG/PNG, 5 MB max) |
| POST | `/api/v1/products/{id}/create-course/` | contador | Draft → created: creates the course in Open edX |
| POST | `/api/v1/products/{id}/put-on-sale/` | contador | Created → on sale (needs price and image) |
| POST | `/api/v1/products/{id}/withdraw/` | contador | On sale → created |
| POST | `/api/v1/products/{id}/archive/` | contador | Created or on sale → archived |

A product is a course for sale: title, code (`number`) and period (`run`) that
form the course key `course-v1:{org}+{number}+{run}` (`org` comes from
`CAMPUS_CMS_COURSE_ORG`), price in MXN, descriptions, image, dates, pacing and
`authors` (Open edX usernames, checked against the LMS, that will get the
instructor role).

## Lifecycle and what goes to Open edX

```
draft ──create-course──► created ──put-on-sale──► on_sale
                            ▲  ◄──────withdraw──────┘
                            └──────► archived ◄─────┘ (archive)
```

`catalog/openedx_sync.py` makes every call as the service account:

- **create-course** (needs a start date and at least one author): Studio course
  run with title, pacing and the authors as `instructor`, then start/end dates
  (course details API) and the card image. The course key is saved as soon as
  the course exists and the status changes only at the end, so a `draft` with
  a `course_key` is a creation that failed half way: calling create-course
  again adopts the existing course and finishes it.
- **Image**: uploading a new one also replaces it in Studio.
- **Access mode**: create-course also creates the `verified` course mode,
  which buyers are enrolled in. It is never removed (Open edX requires
  `min_price` >= 1 on it; the value isn't used) and never expires: it is
  created with an explicit, empty expiration, because otherwise Open edX sets
  it to the course end minus 10 days on every Studio publish and enrollments
  start failing. Before every enrollment the CMS checks it again and fixes it
  (a mode with a date is recreated without one).
- **Sale**: price (centavos allowed) and put-on-sale / withdraw / archive only
  change the CMS. Buyers keep their access whatever the status.

Once the course exists in Open edX its key (`number`, `run`), dates, pacing and
team are managed in Studio and can't be changed here; title, descriptions,
price and image stay in the CMS. It can only be archived, not deleted.

## Sales

All the gateway code lives in `sales/gateways/` (see "Payment gateways"
below); `services.py` and the views only see the common interface.

1. Campus' `/comprar/{course_id}` calls `POST /api/v1/checkout/` as the user: a
   `pending` Order (`origin = purchase`, `gateway` = `CAMPUS_CMS_PAYMENT_GATEWAY`)
   and a checkout in that gateway (Stripe: a Checkout Session, price in
   centavos, MXN). An open checkout for the same user, product and price is
   reused, so two tabs don't make two payable checkouts. If the gateway fails,
   the answer is 502 `payment_unavailable`.
2. The gateway calls `POST /api/v1/webhooks/{gateway}/`. Its adapter verifies
   the signature and turns the event into a `GatewayEvent` with a `kind`. Events
   are deduplicated by `(gateway, external_id)` in `PaymentEvent`:
   - `paid` → Order `paid`, then access. Stripe: `checkout.session.completed`
     (card) and `checkout.session.async_payment_succeeded` (OXXO, paid later).
   - `awaiting_payment` → nothing yet (Stripe: an OXXO voucher, `completed` unpaid).
   - `failed` → Order `failed` (Stripe: `checkout.session.expired`, `async_payment_failed`).
   - `refunded` (full) → Order `refunded`, access removed, found by
     `(gateway, gateway_payment_id)`. Stripe: `charge.refunded`; partial
     refunds are `ignored` and keep the access.
   - `ignored` → only recorded.
   - A second payment for a course already paid is refunded automatically
     through the same gateway.
3. **Access** is a separate field (`Order.access`): after the payment is saved,
   the CMS enrolls the buyer as `verified` through the LMS enrollment API (and
   creates the course mode if missing). If Open edX fails, the gateway still
   gets a 200, the order stays `paid` with access `error`, and
   `reconcile_orders` retries it.

`reconcile_orders` (run it daily, and after an Open edX outage) retries access
for paid/refunded orders, settles pending orders older than 24 h whose webhook
never came (asking each order's own gateway), and reports active `verified`
enrollments with no paid order:

```bash
make tutor ARGS="dev exec campus-cms python manage.py reconcile_orders"
```

Stripe test webhooks reach the local CMS with `make stripe` (from `plataforma-equipo`).

## Payment gateways

`sales/gateways/` uses the adapter pattern:

- `base.py`: the interface. `PaymentGateway` has `create_checkout`,
  `get_checkout` (returns a `Checkout` whose `state` is `open`, `paid`,
  `awaiting_payment` or `expired`), `refund` and `parse_webhook` (verifies the
  signature and returns a `GatewayEvent`). Errors are `GatewayError`, and
  `InvalidSignature` for webhooks.
- `stripe.py`: `StripeGateway`, the only module that imports `stripe`.
- `__init__.py`: the `GATEWAYS` registry and `get_gateway(name=None)`
  (`None` → `settings.PAYMENT_GATEWAY`).

Each order keeps the gateway that charged it (`Order.gateway`, empty for
agreements and 100% codes) with `gateway_checkout_id` and `gateway_payment_id`.
`PaymentEvent` stores `gateway`, `external_id` and the raw `event_type` and
`payload`.

Adding a gateway:

1. Write `sales/gateways/<name>.py` with a `PaymentGateway` subclass whose
   `name` is `<name>`. `parse_webhook` must map each of the gateway's event
   types to a `kind` (`paid`, `awaiting_payment`, `failed`, `refunded`,
   `ignored`) and fill `order_id` (sent as `metadata["order_id"]` at checkout)
   or, for refunds, `payment_id`.
2. Add it to `GATEWAYS` in `sales/gateways/__init__.py`.
3. Point the gateway's webhooks to `/api/v1/webhooks/<name>/` and add its keys
   as settings (and to `tutor/campuscms.py`).
4. Add its tests. `sales/tests/test_gateway_contract.py` shows what the order
   logic expects from a gateway, with an in-memory `FakeGateway`.

New checkouts use `CAMPUS_CMS_PAYMENT_GATEWAY` (one gateway at a time); existing
orders always go back to their own gateway. The minimum charge and the
reservation time in `promotions/pricing.py` are still Stripe's.

## Company agreements (convenios)

A company buys N seats outside the platform (invoice or payment link) and its
employees redeem single-use codes, managed in the Django admin (`/admin/`,
superusers) under **Convenios**:

- A **Convenio** has the company, contact, included courses (created in Open
  edX or on sale: a course not sold to the public works too), seats, code
  prefix, last day to redeem and an active flag.
- **Generar códigos** (button on the agreement, or the list action) creates
  codes like `ACME-7K3P-Q9XD` (no 0/O, 1/I/L; `secrets`), never more than the
  seats. Voided codes nobody used don't count, so they can be replaced.
- **Exportar CSV**: code, status, user, redeem date, course, access removed date.
- **Anular códigos** (codes list). Voiding a used code, deactivating the
  agreement or letting it expire **doesn't remove anyone's access**: it only
  stops new redeems.
- **Quitar acceso** ("Quién los usó" in Campus, `POST /api/v1/agreements/{id}/revoke/`
  `{"ids"}`, or the Django admin action) is what takes the course away: the
  code becomes `revoked` (who and when are kept, and its seat is free again),
  its order `cancelled`, and Open edX unenrolls the user. If Open edX doesn't
  answer, the order stays with access `error` and `reconcile_orders` (or
  "Reintentar" in Ventas) finishes it. The user can redeem a new code later.
- The agreement page shows seats / generated / used / available and who
  redeemed each code, and when.

Redeeming (`POST /api/v1/agreements/redeem/`, from Campus' `/cursos/{id}`
"¿Tienes un código de tu empresa?" or the shareable `/canjear/{id}` page):
the code is normalized (`acme 7k3p q9xd` works), checked (available, agreement
active and not past its day, course included and created/on sale) and, unless
the user already has the course, taken with a conditional `UPDATE` in the
same transaction that creates the order (`origin = agreement`, amount 0) and
enrolls the user with the same `sync_access` online payments use. If Open edX
doesn't enroll them, everything rolls back and the code stays available.
Open edX calls in that transaction time out after 8 s.

Unknown, used and voided codes get the same answer. Failed attempts are
limited to 10 per user and 30 per IP every 15 minutes; they're deleted after
24 h (as new ones come in, and with
`make tutor ARGS="dev exec campus-cms python manage.py purge_redeem_attempts"`).
Agreement orders don't count in the dashboard money figures.

## Promotions (ofertas y códigos de descuento)

App `promotions`, managed from Campus' admin (`/admin/promociones`, contadores)
or the Django admin. Prices are computed in the CMS (`promotions/pricing.py`):
the gateway only receives the final amount (Stripe gets it as `price_data`, no
Stripe coupons), so adding another gateway doesn't move these rules.

- **Oferta**: applies by itself to anyone (new course, season sale). The
  catalog sends it as `offer` and the site shows the list price crossed out.
  Up to 99%: an offer never gives a course away.
- **Código de descuento**: applies when the buyer types it on the course page
  (`/cursos/{id}?codigo=X` opens it already applied). Up to 100%: a free
  course skips Stripe and enrolls right away (`origin = promotion`, amount 0;
  if Open edX fails, nothing is used).
- Percent or fixed amount; some courses or all; optional start/end; optional
  total uses; uses per person (codes; 1 by default).
- Discounts don't stack: with an offer and a code, the lowest price wins.
- A paid price never goes below $10 MXN (Stripe's minimum).
- A use counts when paid, and stays counted after a refund. An open checkout
  holds a use for 30 minutes (the Stripe session closes then), so a code with
  few uses left isn't oversold; an OXXO voucher paid later is honored anyway.
- Orders keep `list_price`, `discount`, `promotion` and `promotion_code`.
- Wrong codes are limited to 10 per user and 30 per IP every 15 minutes.

## Dashboard figures

`sales/stats.py`, in MXN and by local day (`TIME_ZONE`, Mexico City):

- **gross** ("Entró"): orders paid in the period, by `paid_at`, including ones refunded later;
- **refunds**: orders refunded in the period, by `refunded_at`;
- **net**: gross − refunds (a day with more refunds than sales goes negative);
- **discounts**: what promotions took off the list price of the orders paid in
  the period (100% codes included, though they aren't sales).

Each response also has the same totals for the same number of days right
before (`previous`, for the % change), a series per day (per week, starting on
Monday, past 62 days), a row per course (any with movement, plus those on
sale), and what needs attention now regardless of the period: orders whose
access failed and pending orders. Amounts are strings ("1234.50"), never floats.

## Tests

```bash
make tutor ARGS="dev exec campus-cms python manage.py test"
```

## Settings (environment variables)

| Variable | Default |
|---|---|
| `CAMPUS_CMS_SECRET_KEY` | insecure dev value |
| `CAMPUS_CMS_DEBUG` | `false` |
| `CAMPUS_CMS_ALLOWED_HOSTS` | `localhost,127.0.0.1` |
| `CAMPUS_CMS_MYSQL_HOST` / `_PORT` / `_DATABASE` / `_USERNAME` / `_PASSWORD` | SQLite when no host is set |
| `CAMPUS_CMS_OPENEDX_LMS_URL` | `http://local.openedx.io:8000` |
| `CAMPUS_CMS_OPENEDX_STUDIO_URL` | `http://cms:8000` |
| `CAMPUS_CMS_OAUTH2_CLIENT_ID` / `_SECRET` | service account credentials |
| `CAMPUS_CMS_OPENEDX_JWT_PUBLIC_JWK_SET` | `{"keys": []}` (no logins) |
| `CAMPUS_CMS_OPENEDX_JWT_ISSUER` | `http://local.openedx.io/oauth2` |
| `CAMPUS_CMS_OPENEDX_JWT_AUDIENCE` | `openedx` |
| `CAMPUS_CMS_COURSE_ORG` | `Campus` |
| `CAMPUS_CMS_PAYMENT_GATEWAY` | `stripe` (gateway for new checkouts, a name in `sales.gateways.GATEWAYS`) |
| `CAMPUS_CMS_STRIPE_SECRET_KEY` / `_WEBHOOK_SECRET` | `""` (from each machine's `.env`; test keys only) |
| `CAMPUS_CMS_PUBLIC_SITE_URL` | `http://www.local.openedx.io:3000` (Stripe returns buyers to `/cursos/{course_key}`) |

In development the Tutor plugin sets all of them; the secrets are generated
once per machine and stored in `.tutor/config.yml`.
