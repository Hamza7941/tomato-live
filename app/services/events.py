import json

from app import keys as k
from app.rds import rds


async def publish(order_id: str, event_type: str, data: dict) -> None:
    """Fan an event out to every SSE subscriber of this order."""
    await rds.publish(k.order_chan(order_id), json.dumps({"type": event_type, "data": data}, default=str))
