"""All Redis key names in one place."""
GEO = "riders:geo"          # GEO set of online riders
SEEN = "riders:seen"        # ZSET rider_id -> last ping (epoch ms)
STREAM = "dispatch:stream"  # work queue (Redis Stream)
DELAYED = "dispatch:delayed"  # ZSET of delayed jobs (retries, offer expiry) scored by run-at epoch seconds
GROUP = "dispatchers"


def order_assigned(oid): return f"order:{oid}:assigned"   # rider_id once an offer was accepted
def order_offer(oid): return f"order:{oid}:offer"         # offer_id of the single outstanding offer (TTL)
def order_tried(oid): return f"order:{oid}:tried"         # riders already offered this order
def order_meta(oid): return f"order:{oid}:meta"           # hash used by the ping fan-out
def order_chan(oid): return f"order:{oid}"                # pub/sub channel for live tracking
def order_dispatching(oid): return f"order:{oid}:dispatching"
def rider_load(rid): return f"rider:{rid}:load"           # accepted, undelivered orders
def rider_pending(rid): return f"rider:{rid}:pending"     # ZSET offer_id -> expiry (ms)
def rider_orders(rid): return f"rider:{rid}:orders"       # SET of active order ids
def rider_loc(rid): return f"rider:{rid}:loc"             # hash lat,lng,ts
def rider_cap(rid): return f"rider:{rid}:cap"
