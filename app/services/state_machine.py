"""Order state machine. Pure: no I/O, easy to unit test."""
PLACED, ACCEPTED, READY, PICKED_UP, DELIVERED, CANCELLED = (
    "PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED",
)
ALL_STATUSES = (PLACED, ACCEPTED, READY, PICKED_UP, DELIVERED, CANCELLED)
TERMINAL = frozenset({DELIVERED, CANCELLED})

TRANSITIONS: dict[str, frozenset[str]] = {
    PLACED: frozenset({ACCEPTED, CANCELLED}),
    ACCEPTED: frozenset({READY, CANCELLED}),
    READY: frozenset({PICKED_UP, CANCELLED}),
    PICKED_UP: frozenset({DELIVERED}),   # once food left the restaurant it can no longer be cancelled
    DELIVERED: frozenset(),
    CANCELLED: frozenset(),
}

# Which target statuses each role may request (ownership is checked separately).
ROLE_TARGETS: dict[str, frozenset[str]] = {
    "restaurant": frozenset({ACCEPTED, READY, PICKED_UP, CANCELLED}),
    "rider": frozenset({PICKED_UP, DELIVERED}),
    "customer": frozenset({CANCELLED}),
    "admin": frozenset(ALL_STATUSES),
}
CUSTOMER_CANCEL_FROM = frozenset({PLACED, ACCEPTED})


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


def allowed_next(current: str) -> list[str]:
    return sorted(TRANSITIONS.get(current, frozenset()))
