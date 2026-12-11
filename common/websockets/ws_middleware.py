from channels.db import database_sync_to_async
from django.contrib.auth.models import AnonymousUser
from urllib.parse import parse_qs
from authflow.authentication import CustomJWtAuth
from rest_framework_simplejwt.tokens import AccessToken

from accounts.services.suspensions import (
    resolve_business_id_for_user,
    verify_jwt_penalty_state,
)


@database_sync_to_async
def authenticate_ws_token(token):
    try:
        access = AccessToken(token)
        auth = CustomJWtAuth()
        user = auth.get_user(access)
        active_profile = access.get("active_profile")
        business_id = access.get("business_id")
        if business_id is None:
            business_id = resolve_business_id_for_user(user, active_profile)
        penalty_state, _ = verify_jwt_penalty_state(
            access,
            user.id,
            role=active_profile,
            business_id=business_id,
        )
        return {
            "user": user,
            "token": access,
            "active_profile": active_profile,
            "business_id": business_id,
            "penalty_state": penalty_state,
            "is_suspended": bool(penalty_state.get("suspended")),
        }
    except Exception:
        return {
            "user": AnonymousUser(),
            "token": None,
            "active_profile": None,
            "business_id": None,
            "penalty_state": None,
            "is_suspended": False,
        }


class TokenAuthMiddleware:

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        query = parse_qs(scope["query_string"].decode())
        token = query.get("token", [None])[0]

        if token:
            result = await authenticate_ws_token(token)
            scope["user"] = result["user"]
            scope["token"] = result["token"]
            scope["active_profile"] = result["active_profile"]
            scope["business_id"] = result["business_id"]
            scope["penalty_state"] = result["penalty_state"]
            scope["is_suspended"] = result["is_suspended"]
        else:
            scope["user"] = AnonymousUser()
            scope["token"] = None
            scope["active_profile"] = None
            scope["business_id"] = None
            scope["penalty_state"] = None
            scope["is_suspended"] = False

        return await self.app(scope, receive, send)
