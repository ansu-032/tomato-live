from datetime import datetime, timedelta, timezone
import uuid

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from src.config import settings
from src.errors import AppError
from src.models import Role

bearer_scheme = HTTPBearer(auto_error=False)


class CurrentUser(BaseModel):
    id: str
    role: Role


def create_access_token(user_id: str, role: str, expires_hours: int = 24) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=expires_hours)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> CurrentUser:
    from src.main import AUTH_VERIFICATION_ENABLED

    if not AUTH_VERIFICATION_ENABLED:
        return CurrentUser(id=str(uuid.uuid4()), role=Role.ADMIN)

    if credentials is None or not credentials.credentials:
        raise AppError(401, "UNAUTHORIZED", "Missing bearer token")

    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        user_id = payload.get("sub")
        role_str = payload.get("role")
        if not user_id or not role_str:
            raise AppError(401, "INVALID_TOKEN", "Token missing subject or role")
        return CurrentUser(id=user_id, role=Role(role_str))
    except jwt.PyJWTError as exc:
        raise AppError(401, "INVALID_TOKEN", "Invalid or expired token") from exc


def require_role(*allowed_roles: Role):
    async def _checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in allowed_roles:
            raise AppError(403, "FORBIDDEN", f"Role '{user.role}' is not permitted for this action")
        return user

    return _checker
