"""Distance and ETA maths. Pure."""
import math

from app.config import settings

EARTH_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(a))


def travel_seconds(straight_km: float) -> float:
    """Straight-line km -> seconds on roads (road factor inflates the distance)."""
    return straight_km * settings.road_factor / settings.avg_speed_kmh * 3600


def eta_seconds(status: str, rider: tuple[float, float] | None, pickup: tuple[float, float],
                dropoff: tuple[float, float]) -> int | None:
    """Seconds until delivery. `rider` is the assigned rider's last known position (if any)."""
    leg_out = travel_seconds(haversine_km(*pickup, *dropoff))
    if status == "DELIVERED":
        return 0
    if status == "CANCELLED":
        return None
    if status == "PICKED_UP":
        return round(travel_seconds(haversine_km(*rider, *dropoff)) if rider else leg_out)
    if status == "READY":
        if rider:
            return round(travel_seconds(haversine_km(*rider, *pickup)) + settings.pickup_buffer_s + leg_out)
        return round(settings.dispatch_estimate_s + settings.pickup_buffer_s + leg_out)
    # PLACED / ACCEPTED: food still being prepared
    return round(settings.prep_estimate_s + settings.dispatch_estimate_s + settings.pickup_buffer_s + leg_out)
