"""Webhook signature scheme: header `t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Pure."""
import hashlib
import hmac


def compute(secret: str, t: int, raw_body: bytes) -> str:
    return hmac.new(secret.encode(), str(t).encode() + b"." + raw_body, hashlib.sha256).hexdigest()


def sign_header(secret: str, t: int, raw_body: bytes) -> str:
    return f"t={t},v1={compute(secret, t, raw_body)}"


def parse_header(header: str) -> tuple[int, list[str]]:
    t: int | None = None
    sigs: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            t = int(value)
        elif key == "v1" and value:
            sigs.append(value)
    if t is None or not sigs:
        raise ValueError("missing t or v1")
    return t, sigs


def verify(secret: str, header: str | None, raw_body: bytes, now: float, tolerance_s: int = 300) -> tuple[bool, str]:
    """Return (ok, reason). Checks the signature over the *raw* bytes, then the timestamp window."""
    if not header:
        return False, "missing_signature"
    try:
        t, sigs = parse_header(header)
    except ValueError:
        return False, "malformed_signature"
    expected = compute(secret, t, raw_body)
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        return False, "signature_mismatch"
    if abs(now - t) > tolerance_s:
        return False, "timestamp_out_of_tolerance"  # correctly signed but too old/new: a replay
    return True, "ok"
