"""Login, logout, current user and personal API tokens."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Request, Response, status

from app.api.deps import AuthDep, ConfigDep, ServicesDep
from app.api.middleware import csrf_cookie_name
from app.core.security import csrf_token_for
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    TokenCreate,
    TokenCreated,
    TokenRead,
    UserRead,
)
from app.schemas.common import ERROR_RESPONSES, Problem
from app.services.errors import PermissionDeniedError

router = APIRouter(prefix="/auth", tags=["auth"], responses=ERROR_RESPONSES)


@router.post(
    "/login",
    response_model=LoginResponse,
    responses={401: {"model": Problem, "description": "Invalid credentials."}},
)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    services: ServicesDep,
    config: ConfigDep,
) -> LoginResponse:
    """Sets the session cookie (`HttpOnly; Secure; SameSite=Strict`) and returns the CSRF token.

    The error is the same for an unknown user, a wrong password and a disabled account.
    """
    result = await services.auth.login(
        body.email,
        body.password.get_secret_value(),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    security = config.settings.security
    max_age = security.session_absolute_timeout_hours * 3600
    csrf = csrf_token_for(result.session_token)
    response.set_cookie(
        security.session_cookie_name,
        result.session_token,
        max_age=max_age,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    # Readable by the UI (not HttpOnly) so it can echo it in the CSRF header.
    response.set_cookie(
        csrf_cookie_name(security),
        csrf,
        max_age=max_age,
        httponly=False,
        secure=True,
        samesite="strict",
        path="/",
    )
    return LoginResponse(user=UserRead.from_domain(result.user), csrf_token=csrf)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    context: AuthDep, response: Response, services: ServicesDep, config: ConfigDep
) -> Response:
    await services.auth.logout(context)
    security = config.settings.security
    response.delete_cookie(security.session_cookie_name, path="/")
    response.delete_cookie(csrf_cookie_name(security), path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/me", response_model=UserRead)
async def me(context: AuthDep) -> UserRead:
    return UserRead.from_domain(context.user)


@router.get("/tokens", response_model=list[TokenRead])
async def list_tokens(context: AuthDep, services: ServicesDep) -> list[TokenRead]:
    return [TokenRead.from_domain(t) for t in await services.auth.list_tokens(context)]


@router.post("/tokens", response_model=TokenCreated, status_code=status.HTTP_201_CREATED)
async def create_token(body: TokenCreate, context: AuthDep, services: ServicesDep) -> TokenCreated:
    """Creates a personal `osk_` token for the CLI. The token is shown once and only its hash is
    stored. Only a browser session can mint tokens (a token cannot create more tokens)."""
    if context.via != "session":
        raise PermissionDeniedError("API tokens can only be created from a login session")
    created = await services.auth.create_token(
        context, body.name, expires_in_days=body.expires_in_days
    )
    return TokenCreated(
        **TokenRead.from_domain(created.token).model_dump(), token=created.plaintext
    )


@router.delete("/tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(token_id: UUID, context: AuthDep, services: ServicesDep) -> Response:
    await services.auth.revoke_token(context, token_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
