"""`osint admin create-user`: the bootstrap command (services used directly)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.security import verify_password
from app.db.base import Base
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from tests.unit.api.conftest import PASSWORD

runner = CliRunner()


@pytest.fixture
async def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"
    engine = create_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    monkeypatch.setattr("app.cli.admin.create_engine", lambda: create_engine(url))
    return url


async def stored_users(url: str) -> list[object]:
    engine = create_engine(url)
    try:
        async with UnitOfWork(create_session_factory(engine)) as uow:
            return list(await uow.users.list_all())
    finally:
        await engine.dispose()


async def test_create_user_prompts_for_the_password_without_echo(database: str) -> None:
    import asyncio

    result = await asyncio.to_thread(
        runner.invoke,
        app,
        ["admin", "create-user", "--email", "Admin@Example.org", "--role", "admin"],
        input=f"{PASSWORD}\n{PASSWORD}\n",
    )

    assert result.exit_code == 0, result.output
    assert "created admin admin@example.org" in result.output
    assert PASSWORD not in result.output  # never echoed back
    users = await stored_users(database)
    assert len(users) == 1
    user = users[0]
    assert user.email == "admin@example.org"  # type: ignore[attr-defined]
    assert user.role.value == "admin"  # type: ignore[attr-defined]
    assert verify_password(PASSWORD, user.password_hash)  # type: ignore[attr-defined]


async def test_create_user_rejects_weak_passwords_and_duplicates(database: str) -> None:
    import asyncio

    async def invoke(password: str) -> tuple[int, str]:
        result = await asyncio.to_thread(
            runner.invoke,
            app,
            ["admin", "create-user", "--email", "a@example.org"],
            input=f"{password}\n{password}\n",
        )
        return result.exit_code, result.output

    code, output = await invoke("short")
    assert code == 1
    assert "at least 12" in output
    assert await stored_users(database) == []

    assert (await invoke(PASSWORD))[0] == 0
    code, output = await invoke(PASSWORD)
    assert code == 1
    assert "already exists" in output


async def test_the_password_can_come_from_the_environment(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("OSINT_ADMIN_PASSWORD", PASSWORD)
    result = await asyncio.to_thread(
        runner.invoke,
        app,
        ["admin", "create-user", "--email", "ci@example.org", "--role", "viewer"],
    )
    assert result.exit_code == 0, result.output
    assert PASSWORD not in result.output
    assert len(await stored_users(database)) == 1


def test_the_password_is_not_a_command_line_option() -> None:
    result = runner.invoke(
        app, ["admin", "create-user", "--email", "a@example.org", "--password", "x"]
    )
    assert result.exit_code != 0
