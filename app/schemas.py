import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STATUS_VALUES = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _point(v):
    """Accept {lat,lng} plus the usual aliases (latitude/longitude, lon, long)."""
    if isinstance(v, dict):
        lat = v.get("lat", v.get("latitude"))
        lng = v.get("lng", v.get("lon", v.get("long", v.get("longitude"))))
        if lat is not None and lng is not None:
            return {"lat": lat, "lng": lng}
    return None


class Location(BaseModel):
    model_config = ConfigDict(extra="ignore")
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, v):
        return _point(v) or v


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    email: str = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)
    role: Literal["customer", "restaurant", "rider"]
    name: str | None = Field(default=None, max_length=120)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=2, ge=1, le=10)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL.match(v):
            raise ValueError("invalid email address")
        return v


class LoginIn(BaseModel):
    email: str
    password: str


class OrderItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(min_length=1, max_length=120)
    price: Decimal = Field(ge=0, le=100000)
    qty: int = Field(default=1, ge=1, le=100)


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    restaurant_id: str = Field(min_length=1, max_length=64)
    items: list[OrderItem] = Field(default_factory=list, max_length=50)
    total: Decimal | None = Field(default=None, gt=0, le=1000000)
    delivery: Location | None = None
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, v):
        if not isinstance(v, dict):
            return v
        d = dict(v)
        d["restaurant_id"] = d.get("restaurant_id") or d.get("restaurantId") or d.get("restaurant")
        items = d.get("items") or d.get("order_items") or []
        if isinstance(items, list):
            d["items"] = [
                {
                    "name": str(it.get("name") or it.get("title") or it.get("item") or it.get("item_id") or it.get("sku") or "item"),
                    "price": it.get("price", it.get("unit_price", it.get("amount", 0))),
                    "qty": it.get("qty", it.get("quantity", it.get("count", 1))),
                } if isinstance(it, dict) else it
                for it in items
            ]
        loc = None
        for key in ("delivery", "delivery_location", "dropoff", "drop", "customer_location", "location", "destination"):
            loc = _point(d.get(key))
            if loc:
                break
        d["delivery"] = loc or _point(d)
        if d.get("total") is None:
            d["total"] = d.get("amount")
        return d

    @model_validator(mode="after")
    def _need_amount(self):
        if not self.items and self.total is None:
            raise ValueError("provide at least one item (or a total)")
        return self


class StatusIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: STATUS_VALUES

    @model_validator(mode="before")
    @classmethod
    def _upper(cls, v):
        if isinstance(v, dict) and isinstance(v.get("status"), str):
            return {**v, "status": v["status"].strip().upper()}
        return v


class LocationIn(Location):
    pass


class ActorsIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    riders: int = Field(default=0, ge=0, le=2000)
    restaurants: int = Field(default=0, ge=0, le=500)
    customers: int = Field(default=0, ge=0, le=5000)
    near: Location
    rider_capacity: int = Field(default=2, ge=1, le=10)


class SupportIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    question: str = Field(min_length=2, max_length=1000)
    order_id: str | None = Field(default=None, max_length=64)
