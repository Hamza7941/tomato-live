from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal
from app.errors import AppError
from app.models import User
from app.schemas import LoginIn, RegisterIn
from app.security import Principal, create_token, get_principal, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_response(user: User) -> dict:
    return {"access_token": create_token(user.id, user.role), "token_type": "bearer", "user": {"id": user.id, "role": user.role}}


@router.post("/register", status_code=201, summary="Create a customer, restaurant or rider account")
async def register(body: RegisterIn):
    if body.role == "restaurant" and (body.lat is None or body.lng is None):
        raise AppError(422, "validation_error", "Restaurants must provide lat and lng", [{"field": "lat", "message": "required for restaurants"}])
    user = User(role=body.role, email=body.email, password_hash=await hash_password(body.password), name=body.name,
                lat=body.lat, lng=body.lng, capacity=body.capacity)
    try:
        async with SessionLocal() as s:
            s.add(user)
            await s.commit()
    except IntegrityError:
        raise AppError(409, "email_taken", "An account with this email already exists")
    return _token_response(user)


@router.post("/login", summary="Exchange email + password for a JWT")
async def login(body: LoginIn):
    async with SessionLocal() as s:
        user = (await s.execute(select(User).where(User.email == body.email.strip().lower()))).scalar_one_or_none()
    if user is None or not await verify_password(body.password, user.password_hash):
        raise AppError(401, "invalid_credentials", "Wrong email or password")
    return _token_response(user)


@router.get("/me", summary="Who am I")
async def me(p: Principal = Depends(get_principal)):
    return {"id": p.id, "role": p.role}
