"""AI support: answers come only from tool results (real order data). Rules path is the always-on fallback."""
import json
import logging
import re
import time
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select

from app import keys as k
from app.config import settings
from app.db import SessionLocal
from app.models import Order, OrderEvent
from app.rds import rds
from app.security import Principal
from app.services.delay import HUMAN, classify
from app.services.geo import haversine_km
from app.services.orders import can_view, order_json
from app.services.state_machine import TERMINAL
from app.services.tracking import build_snapshot

log = logging.getLogger("tomato.support")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_LATE = re.compile(r"\b(late|delay\w*|slow|why|taking (so )?long|long time|stuck|still waiting)\b", re.I)
_WHERE = re.compile(r"\b(where|track\w*|status|location|eta|when|arriv\w*|how long|update)\b", re.I)

TOOL_SPECS = [
    {"name": "get_order", "description": "Get status, payment status, timestamps, rider and ETA for one order. Call this before saying anything about an order.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "get_rider_location", "description": "Get the assigned rider's last known position and distance to the customer for an order.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "get_order_events", "description": "Get the timeline of events (status changes, offers) for an order.",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "classify_delay", "description": "Classify whether an order is late and why (rules-based, uses real timestamps).",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "list_my_orders", "description": "List the caller's most recent orders (id and status). Use when no order id is known.",
     "input_schema": {"type": "object", "properties": {}}},
]


# ------------------------------------------------------------------ facts + classification (shared with ops)
async def build_facts(orders: list[Order]) -> dict[str, dict]:
    if not orders:
        return {}
    ids = [o.id for o in orders]
    async with SessionLocal() as s:
        evs = (await s.execute(select(OrderEvent).where(OrderEvent.order_id.in_(ids)).order_by(OrderEvent.id))).scalars().all()
    by_order: dict[str, list[OrderEvent]] = defaultdict(list)
    for e in evs:
        by_order[e.order_id].append(e)
    riders = sorted({o.rider_id for o in orders if o.rider_id})
    seen = dict(zip(riders, await rds.zmscore(k.SEEN, riders))) if riders else {}
    now_ms = time.time() * 1000
    facts = {}
    for o in orders:
        evl = by_order[o.id]
        accepted = next((e.created_at for e in evl if e.type == "offer_accepted"), None)
        last_seen = seen.get(o.rider_id) if o.rider_id else None
        facts[o.id] = {
            "status": o.status, "payment_status": o.payment_status, "created_at": o.created_at, "accepted_at": o.accepted_at,
            "ready_at": o.ready_at, "assigned_at": accepted, "picked_up_at": o.picked_up_at, "delivered_at": o.delivered_at,
            "cancelled_at": o.cancelled_at, "rider_id": o.rider_id,
            "offers_expired": sum(1 for e in evl if e.type == "offer_expired"),
            "offers_declined": sum(1 for e in evl if e.type == "offer_declined"),
            "rider_silent_s": (now_ms - last_seen) / 1000 if last_seen else None,
            "transit_estimate_s": max(300, haversine_km(o.pickup_lat, o.pickup_lng, o.dropoff_lat, o.dropoff_lng) * 1.3 / settings.avg_speed_kmh * 3600),
        }
    return facts


async def classify_orders(orders: list[Order]) -> dict[str, dict]:
    now = datetime.now(timezone.utc)
    return {oid: classify(f, now) for oid, f in (await build_facts(orders)).items()}


# ------------------------------------------------------------------ tools (access-checked)
class SupportTools:
    def __init__(self, principal: Principal):
        self.p = principal
        self.called: list[dict] = []
        self.order: dict | None = None  # last order the tools returned (used to ground the LLM answer)
        self.delay: dict | None = None
        self.location: dict | None = None

    async def _get(self, order_id: str) -> Order | None:
        async with SessionLocal() as s:
            o = await s.get(Order, order_id) if _UUID.fullmatch(order_id or "") else None
        return o if o is not None and can_view(o, self.p) else None

    async def call(self, name: str, args: dict) -> dict:
        self.called.append({"name": name, "input": args})
        try:
            return await getattr(self, f"t_{name}")(**args)
        except (AttributeError, TypeError):
            return {"error": f"unknown tool or bad arguments: {name}"}

    async def t_list_my_orders(self) -> dict:
        col = {"customer": Order.customer_id, "restaurant": Order.restaurant_id, "rider": Order.rider_id}.get(self.p.role)
        if col is None:
            return {"error": "admins must specify an order_id", "orders": []}
        async with SessionLocal() as s:
            rows = (await s.execute(select(Order).where(col == self.p.id).order_by(Order.created_at.desc()).limit(5))).scalars().all()
        return {"orders": [{"id": o.id, "status": o.status, "created_at": o.created_at.isoformat()} for o in rows]}

    async def t_get_order(self, order_id: str) -> dict:
        o = await self._get(order_id)
        if o is None:
            return {"error": "order not found or not accessible"}
        snap = await build_snapshot(o)
        self.order = {**order_json(o), "eta_seconds": snap["eta_seconds"], "eta_at": snap["eta_at"]}
        return self.order

    async def t_get_rider_location(self, order_id: str) -> dict:
        o = await self._get(order_id)
        if o is None:
            return {"error": "order not found or not accessible"}
        snap = await build_snapshot(o)
        rider = snap["rider"]
        if not rider:
            return {"assigned": False, "message": "no rider assigned yet"}
        out = {"assigned": True, **rider, "eta_seconds": snap["eta_seconds"]}
        if rider["lat"] is not None:
            out["km_to_customer"] = round(haversine_km(rider["lat"], rider["lng"], o.dropoff_lat, o.dropoff_lng), 2)
        self.location = out
        return out

    async def t_get_order_events(self, order_id: str) -> dict:
        o = await self._get(order_id)
        if o is None:
            return {"error": "order not found or not accessible"}
        async with SessionLocal() as s:
            evs = (await s.execute(select(OrderEvent).where(OrderEvent.order_id == o.id).order_by(OrderEvent.id))).scalars().all()
        return {"events": [{"type": e.type, "at": e.created_at.isoformat(), "data": e.data} for e in evs]}

    async def t_classify_delay(self, order_id: str) -> dict:
        o = await self._get(order_id)
        if o is None:
            return {"error": "order not found or not accessible"}
        self.delay = (await classify_orders([o]))[o.id]
        return self.delay


# ------------------------------------------------------------------ answers
def _fmt_eta(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    return "less than a minute" if seconds < 60 else f"about {round(seconds / 60)} min"


def _stage_sentence(o: dict, rider: dict | None) -> str:
    st = o["status"]
    if st == "CANCELLED":
        return "Your order was cancelled."
    if st == "DELIVERED":
        return f"Your order was delivered at {o.get('delivered_at')}."
    if st == "PICKED_UP":
        return "Your order has been picked up and the rider is on the way to you."
    if st == "READY":
        return "Your food is ready and the rider is heading to the restaurant." if o.get("rider_id") else "Your food is ready and we are finding the nearest free rider."
    if st == "ACCEPTED":
        return "The restaurant accepted your order and is preparing it."
    return "Your order is placed and waiting for payment confirmation." if o["payment_status"] != "PAID" else "Payment received, waiting for the restaurant."


def _compose(o: dict, rider: dict | None, delay: dict | None, want_where: bool, want_late: bool) -> str:
    parts = [f"Status: {o['status']}. {_stage_sentence(o, rider)}"]
    if want_where or not want_late:
        if rider and rider.get("lat") is not None and o["status"] not in TERMINAL:
            dist = rider.get("km_to_customer")
            parts.append(f"Your rider is {dist} km from your delivery address." if dist is not None else "Your rider's live location is available.")
        elif rider and rider.get("assigned") is not False and rider.get("lat") is None and o["status"] not in TERMINAL:
            parts.append("A rider is assigned but has not shared a live location yet.")
        eta = _fmt_eta(o.get("eta_seconds"))
        if eta and o["status"] not in TERMINAL:
            parts.append(f"Estimated arrival: {eta}.")
    if want_late and delay:
        if delay["reason"] == "on_track":
            parts.append("Your order is not delayed right now: " + HUMAN["on_track"] + ".")
        elif delay["reason"] != "cancelled":
            parts.append(f"Your order is running late because {HUMAN[delay['reason']]}.")
            parts.extend(f"- {e}" for e in delay["evidence"][:3])
    return " ".join(parts)


async def _llm_answer(tools: SupportTools, question: str, order_id: str | None) -> str | None:
    try:
        import anthropic
    except ImportError:
        return None
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    system = (
        "You are Tomato's delivery support assistant. Answer ONLY using data returned by your tools. "
        "Always call get_order first. Never guess or invent a status, time, rider or reason; if a tool returns no data, say you "
        "cannot see it. State the order's exact status word (e.g. READY) in your answer. Keep the answer under 80 words."
    )
    user = question + (f"\n(order_id: {order_id})" if order_id else "")
    messages = [{"role": "user", "content": user}]
    for _ in range(6):
        resp = await client.messages.create(model=settings.anthropic_model, max_tokens=600, system=system, tools=TOOL_SPECS, messages=messages)
        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if b.type == "text").strip() or None
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for b in resp.content:
            if b.type == "tool_use":
                out = await tools.call(b.name, dict(b.input))
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str)})
        messages.append({"role": "user", "content": results})
    return None


async def answer_question(principal: Principal, question: str, order_id: str | None) -> dict:
    tools = SupportTools(principal)
    oid = order_id or (_UUID.search(question).group(0) if _UUID.search(question) else None)
    if not oid:
        recent = (await tools.call("list_my_orders", {})).get("orders", [])
        active = [r for r in recent if r["status"] not in TERMINAL]
        oid = (active or recent or [{}])[0].get("id")
    if not oid:
        return {"answer": "I couldn't find any order on your account, so I can't tell you about a delivery yet.",
                "order_id": None, "status": None, "delay": None, "tools_called": tools.called, "source": "rules"}

    order = await tools.call("get_order", {"order_id": oid})
    if "error" in order:
        return {"answer": "I couldn't find that order on your account, so I can't give you a status for it.",
                "order_id": oid, "status": None, "delay": None, "tools_called": tools.called, "source": "rules"}

    want_late = bool(_LATE.search(question))
    want_where = bool(_WHERE.search(question)) or not want_late
    rider = await tools.call("get_rider_location", {"order_id": oid}) if order.get("rider_id") else None
    delay = await tools.call("classify_delay", {"order_id": oid})

    text, source = None, "rules"
    if settings.anthropic_api_key:
        llm_tools = SupportTools(principal)
        try:
            candidate = await _llm_answer(llm_tools, question, oid)
        except Exception as exc:  # network / API errors must never break support
            log.warning("LLM support path failed: %s", exc)
            candidate = None
        # grounding guard: the model must have looked the order up and must state the real status
        if candidate and llm_tools.order and llm_tools.order["id"] == oid and llm_tools.order["status"].lower() in candidate.lower():
            text, source, tools.called = candidate, "llm", llm_tools.called
    if text is None:
        text = _compose(order, rider, delay, want_where, want_late)
    return {"answer": text, "order_id": oid, "status": order["status"], "delay": delay, "tools_called": tools.called, "source": source}
