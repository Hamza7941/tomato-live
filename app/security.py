import asyncio
import hashlib
import hmac
import os
import time
from dataclasses import dataclass

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings
from app.errors import AppError

bearer = HTTPBearer(auto_error=False, description="JWT from /api/auth/login (or the eval hook)")


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


async def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = await asyncio.to_thread(_scrypt, password, salt)
    return f"scrypt${salt.hex()}${digest.hex()}"


async def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        _, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    digest = await asyncio.to_thread(_scrypt, password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(digest.hex(), digest_hex)


def create_token(user_id: str, role: str, ttl_s: int | None = None) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": user_id, "role": role, "iat": now, "exp": now + (ttl_s or settings.jwt_ttl_s)},
        settings.jwt_secret, algorithm="HS256",
    )


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.ExpiredSignatureError:
        raise AppError(401, "token_expired", "Token has expired")
    except jwt.InvalidTokenError:
        raise AppError(401, "invalid_token", "Invalid authentication token")


@dataclass(frozen=True)
class Principal:
    id: str
    role: str


def principal_from_token(token: str) -> Principal:
    claims = decode_token(token)
    return Principal(id=claims["sub"], role=claims.get("role", ""))


async def get_principal(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
    if creds is None:
        raise AppError(401, "unauthorized", "Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    return principal_from_token(creds.credentials)


def require_roles(*roles: str):
    async def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role not in roles:
            raise AppError(403, "forbidden", f"This endpoint requires role: {', '.join(roles)}")
        return principal
    return dependency
