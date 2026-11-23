"""`osint admin ...`: bootstrap commands that run on the server itself.

This is the only CLI code that calls services directly (ADR-011): the very first user must exist
before anyone can authenticate against the API. Everything else goes through the REST API.
"""

from __future__ import annotations

import asyncio
import os
from typing import Annotated

import typer

from app.core.config import get_config
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.domain.enums import Role
from app.services.errors import ServiceError
from app.services.users import UserService

app = typer.Typer(help="Server administration (bootstrap).", no_args_is_help=True)

EXIT_FAILURE = 1
PASSWORD_ENV = "OSINT_ADMIN_PASSWORD"  # noqa: S105 (variable name, not a password)


async def _create_user(email: str, password: str, role: Role) -> str:
    engine = create_engine()
    try:
        factory = create_session_factory(engine)
        service = UserService(lambda: UnitOfWork(factory), get_config().settings.security)
        user = await service.create(email, password, role, actor="cli:admin")
        return str(user.id)
    finally:
        await engine.dispose()


@app.command("create-user")
def create_user(
    email: Annotated[str, typer.Option("--email", help="Login e-mail.")],
    role: Annotated[Role, typer.Option("--role", help="admin | analyst | viewer.")] = Role.ANALYST,
) -> None:
    """Create a user. The password is asked for without echo (never as an argument).

    Non-interactive bootstrap (containers, CI): set OSINT_ADMIN_PASSWORD in the environment.
    """
    password = os.environ.get(PASSWORD_ENV) or typer.prompt(
        "Password", hide_input=True, confirmation_prompt=True
    )
    try:
        user_id = asyncio.run(_create_user(email, password, role))
    except ServiceError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(EXIT_FAILURE) from exc
    typer.echo(f"created {role.value} {email.strip().lower()} ({user_id})")
