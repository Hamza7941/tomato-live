# Tomato Live: order dispatch and live tracking backend
## Live deployment

- **API base URL:** https://tomato-live-api-p2ed.onrender.com
- **Swagger docs:** https://tomato-live-api-p2ed.onrender.com/docs

Hosted on Render's free tier, so the first request after idle can take ~50 s while the instance wakes up. 

FastAPI + Postgres + Redis. One deployable (`docker compose up`), clear modules, OpenAPI at **`/docs`**.

```
 customer ─POST /orders──▶ ┌─────────┐        ┌──────────────┐
 restaurant ─POST status──▶│  API    │──SQL──▶│  Postgres    │ orders, offers, events, payments
 rider ─POST location─────▶│ FastAPI │        └──────────────┘
 payment mock ─webhook────▶│         │──────▶ ┌──────────────┐
 customer ◀──SSE /track────│         │◀──────▶│  Redis       │ GEO + last-seen, Lua guards,
                           └────┬────┘ pub/sub│              │ stream queue, delayed ZSET, pub/sub
                                │ READY       └──────▲───────┘
                           XADD │                    │ Lua: offer / accept (atomic)
                                ▼                    │
                         ┌─────────────────────────────┴──┐
                         │ dispatch worker (async)        │  consumer group on a Redis Stream
                         │ consume · mover · sweeper ·    │  runs embedded, or `python -m app.worker`
                         │ reclaim · reconciler           │  any number of instances is safe
                         └────────────────────────────────┘
```

Dispatch **never runs inside an HTTP request**: moving an order to `READY` only does `XADD` to a stream.

## Run it

```bash
docker compose up --build            # API on http://localhost:8000, docs at /docs
pytest tests/test_unit.py            # pure unit tests, no services needed
pytest tests/test_integration.py     # dispatch races etc. against the running stack
python scripts/simulate.py --riders 100 --orders 200 --duration 120   # G2 simulator
docker compose --profile scale up --scale worker=3                    # extra dispatch workers
```

Environment (see `.env.example`): `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `WEBHOOK_SECRET` (default `whsec_aiopen_r2_test`),
`ENABLE_EVAL=1` (turns on `/api/eval/actors`), `ADMIN_EMAIL/ADMIN_PASSWORD` (seeds an admin), `OFFER_TTL_SECONDS` (30),
`DISPATCH_RADIUS_KM` (5), `ANTHROPIC_API_KEY` (optional, see AI support), `RATE_LIMIT_PER_MIN`.

**Deploying** anywhere that runs a container with Postgres and Redis (Render, Railway, Fly): build the `Dockerfile`, set the env vars above
(`PORT` is honoured). Tables are created on startup.

## API

| Method & path | Who | Notes |
|---|---|---|
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | any | JWT, roles `customer restaurant rider admin` (admin is seeded from env) |
| `POST /api/orders` | customer | `Idempotency-Key` header. Body below |
| `POST /api/orders/:id/status` | owner restaurant / assigned rider / customer / admin | `{"status": "READY"}` |
| `GET /api/orders/:id` | customer, restaurant, assigned rider, admin | includes `rider` position and `eta_seconds` |
| `GET /api/orders/:id/track` | same | **SSE**, details below |
| `POST /api/riders/:id/location` | that rider | `{"lat","lng"}`, every ~5 s |
| `GET /api/riders/:id/offers` | that rider | `{"offers":[{"offer_id","order_id",...}]}` (live offers only) |
| `POST /api/riders/:id/offers/:offerId/accept` / `decline` | that rider | accept within 30 s |
| `POST /api/payments/webhook` | mock provider | `X-Signature: t=<unix>,v1=<hex>` |
| `POST /api/support/ask` | any signed-in role | `{"question", "order_id"?}` |
| `GET /api/ops/delays` | admin | delay reasons for all active orders, with counts |
| `POST /api/eval/actors` | test hook | needs `ENABLE_EVAL=1` |

Order body: `{"restaurant_id", "items":[{"name","price","qty"}], "delivery":{"lat","lng"}}`. `delivery` falls back to the customer's stored
location; common aliases (`quantity`, `latitude/longitude`, `dropoff`, ...) are accepted. `total` is computed server side.

Errors always look like `{"error": {"code": "illegal_transition", "message": "...", "details": ...}}`
(400/401/403/404/409/422/429/500).

### Order lifecycle

`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`, plus `CANCELLED` from `PLACED/ACCEPTED/READY`. Anything else is `409 illegal_transition`.

* A **successful payment webhook accepts the order** (`PLACED → ACCEPTED`). Before that the restaurant gets `409 payment_required`.
  A restaurant `ACCEPTED` after payment is an idempotent no-op.
* `PICKED_UP` needs an assigned rider; riders may only touch their own orders; customers can cancel until `ACCEPTED`.
* Transitions are compare-and-set (`UPDATE ... WHERE status = :expected`), so two racing writers cannot both win.

### Live tracking (SSE)

`GET /api/orders/:id/track` with `Authorization: Bearer <jwt>` (or `?token=<jwt>` for browser `EventSource`).

| event | data |
|---|---|
| `snapshot` (first) | `{order_id, status, rider:{id,lat,lng,ts,online}, eta_seconds, eta_at}` |
| `location` | rider position + recomputed `eta_seconds`/`eta_at`, on every ping |
| `status` | `{order_id, status, at}` |
| `assigned` | `{order_id, rider_id}` once a rider accepts |
| `end` | sent after `DELIVERED` / `CANCELLED`, then the stream closes |

ETA = road-adjusted haversine distance (×1.3 at 20 km/h): rider→customer once picked up; rider→restaurant + 2 min pickup +
restaurant→customer before; prep + dispatch estimates when no rider is assigned yet.

## How dispatch stays safe under parallelism (M4)

1. **Order → READY** commits, then `XADD dispatch:stream`. Workers (consumer group) read it.
2. The worker `GEOSEARCH`es `riders:geo` around the restaurant, nearest first, skipping riders who are offline (`riders:seen` older than 60 s),
   or were already offered this order.
3. For each candidate it runs one **Lua script** that atomically checks: the order is not assigned, the order has no live offer,
   and `accepted_load + pending_offers < capacity`; then creates the offer (30 s TTL). Because Redis runs a script alone,
   100 workers racing cannot offer one order to two riders or give a rider more than its capacity.
4. **Accept** is a second Lua script (offer still current and unexpired, order unassigned, `load + 1 <= capacity`), followed by a Postgres
   transaction with `SELECT ... FOR UPDATE` on the order. If the DB step fails the Redis state is compensated.
5. The offer row is mirrored in Postgres, where **partial unique indexes** allow at most one `OFFERED` and one `ACCEPTED` offer per order:
   a third safety net that does not trust Redis.
6. **Timeout**: each offer schedules an `expire` job in a delayed ZSET. When it fires the offer becomes `EXPIRED` and the order is re-queued;
   the next-nearest untried rider is offered. No rider free → retry every 3 s with a radius that grows from 5 km to 12 km.
7. Crash safety: unacked stream messages are reclaimed after 30 s; a reconciler re-enqueues READY orders nobody is working on.

## Other requirements

* **Locations (M3)**: a ping is one Redis pipeline (`GEOADD`, `ZADD`, `HSET`), no SQL on the hot path. A sweeper removes riders silent for 60 s from the GEO set, and
  dispatch re-checks freshness itself.
* **Payments (M6)**: HMAC-SHA256 over `"<t>.<raw body bytes>"`, constant-time compare, 5-minute window (`401` for forged, unsigned or stale).
  The provider event `id` is a primary key, so a replay returns `200 {"status":"duplicate"}` and changes nothing. The amount must equal the order `total`.
* **AI support (M7)**: `POST /api/support/ask` runs tool calls (`get_order`, `get_rider_location`, `get_order_events`, `classify_delay`, `list_my_orders`),
  all access-checked, and the answer is built only from their output; the response lists `tools_called`. Without an API key (or if the model call fails
  or does not state the real status) a deterministic composer produces the answer, so it can never invent a status. With `ANTHROPIC_API_KEY` set the
  model drives the same tools. **Delay classification** is rules over real timestamps (`payment_delay`, `restaurant_prep_delay`, `no_rider_available`,
  `rider_unresponsive`, `rider_delay_to_pickup`, `rider_detour_or_slow`, `rider_offline`), with evidence strings; admins see all active orders at `/api/ops/delays`.
* **Rate limiting (bonus)**: per user/IP fixed window in Redis, `429` + `Retry-After`; stricter buckets for pings and order creation (env-configurable).

## Layout

```
app/main.py            app, lifespan, embedded worker      app/worker.py        stream consumer, mover, sweeper, reconciler
app/routers/           auth orders riders payments         app/services/        dispatch (Lua), orders, locations, tracking,
                       tracking support ops eval                               support, delay (pure), geo (pure), signature (pure)
app/models.py          Postgres schema                     tests/               unit (pure) + integration (dispatch races)
scripts/simulate.py    200 orders / 100 moving riders
```

## Known limits

Single Redis (no cluster; Lua scripts touch keys of different riders). Rider locations are not persisted to SQL history. No batching or surge pricing yet.
Orders assigned to a rider who then goes offline are not automatically re-assigned. Schema is created with `create_all` (no migrations).
