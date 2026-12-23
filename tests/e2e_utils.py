"""Общая инфраструктура e2e-тестов HTTP API.

Тесты гоняются через настоящее приложение (``entrypoint.app``) с
переопределением зависимости ``get_db`` на SQLite-базу в памяти:

* lifespan не запускается (``TestClient`` используется без context
  manager), поэтому реальный файл ``database.db`` не создаётся и не
  изменяется, а дефолтный админ admin/admin не заводится;
* пользователи персонала (typist/registrar/marker/organizer/admin)
  создаются напрямую в базе через :func:`add_user`, потому что
  ``POST /auth/register`` всегда даёт роль "user"; токены для них
  подписываются напрямую (:func:`token_for`), чтобы не платить за
  bcrypt на каждом тесте — проверка токена по-прежнему проходит через
  ``get_current_user`` на каждом запросе.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import date
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from mayprogulka.database.database import Base, get_db
from mayprogulka.database.models import (
    Checkpoint,
    CheckpointAssignment,
    CheckpointPositions,
    Map,
    Participant,
    Route,
    User,
)
from mayprogulka.entrypoint import app
from mayprogulka.routes.v1.auth.service import (
    create_access_token,
    get_password_hash,
)
from mayprogulka.utils.form_id import generate_form_id

API = "/api/v1"

#: Пароль всех пользователей, создаваемых напрямую в базе.
TEST_PASSWORD = "e2e-password"

# bcrypt дорог: считаем хеш один раз на весь набор тестов.
_SHARED_HASH = get_password_hash(TEST_PASSWORD)


# ---------------------------------------------------------------------------
# Клиент и схема
# ---------------------------------------------------------------------------


def make_client(test: unittest.TestCase) -> tuple[TestClient, async_sessionmaker]:
    """Клиент поверх in-memory БД; очистка регистрируется в тесте.

    Возвращает (TestClient, фабрика сессий). Lifespan приложения не
    выполняется — база в памяти создаётся напрямую по метаданным.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def create_schema() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(create_schema())

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app, raise_server_exceptions=True)

    def cleanup() -> None:
        app.dependency_overrides.pop(get_db, None)
        client.close()
        asyncio.run(engine.dispose())

    test.addCleanup(cleanup)
    return client, factory


# ---------------------------------------------------------------------------
# Пользователи и токены
# ---------------------------------------------------------------------------


def add_user(
    factory: async_sessionmaker,
    username: str,
    *,
    role: str = "user",
    is_active: bool = True,
) -> int:
    """Создать пользователя напрямую в базе, вернуть его id."""

    async def create() -> int:
        async with factory() as session:
            user = User(
                username=username,
                # example.com/email допустимы; зарезервированные домены
                # вроде .test pydantic EmailStr отвергает.
                email=f"{username}@e2e-tests.com",
                hashed_password=_SHARED_HASH,
                role=role,
                is_active=is_active,
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    return asyncio.run(create())


def token_for(user_id: int) -> dict[str, str]:
    """Bearer-заголовки для пользователя (токен подписывается напрямую).

    ``create_access_token`` ждёт ключ ``user_id`` и сам переносит его в
    стандартное поле JWT ``sub``.
    """
    return {
        "Authorization": "Bearer " + create_access_token({"user_id": user_id})
    }


def auth_headers(client: TestClient, username: str) -> dict[str, str]:
    """Заголовки после реального входа через POST /auth/login."""
    response = client.post(
        f"{API}/auth/login",
        json={"username": username, "password": TEST_PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["access_token"]}


# ---------------------------------------------------------------------------
# Справочные данные: маршруты, КП, участники, карты, назначения
# ---------------------------------------------------------------------------


def add_route(
    factory: async_sessionmaker,
    *,
    name: str = "Пять километров",
    year: int = 2026,
    distance: float = 5.0,
    is_active: bool = True,
    code: str | None = None,
) -> int:
    async def create() -> int:
        async with factory() as session:
            route = Route(
                year=year,
                name=name,
                distance=distance,
                is_active=is_active,
                code=code,
            )
            session.add(route)
            await session.commit()
            await session.refresh(route)
            return route.id

    return asyncio.run(create())


def add_checkpoint(
    factory: async_sessionmaker,
    route_id: int,
    position: int,
    *,
    name: str | None = None,
    code: str | None = None,
    barcode: str | None = None,
    coordinates: str = "55.75,37.61",
) -> int:
    async def create() -> int:
        async with factory() as session:
            checkpoint = Checkpoint(
                route_id=route_id,
                barcode=barcode or f"C2026-{uuid4().hex[:8]}",
                name=name or f"КП-{position}",
                address="Стартовая площадь",
                coordinates=coordinates,
                code=code,
            )
            session.add(checkpoint)
            await session.flush()
            session.add(
                CheckpointPositions(
                    checkpoint_id=checkpoint.id,
                    route_id=route_id,
                    position=position,
                )
            )
            await session.commit()
            await session.refresh(checkpoint)
            return checkpoint.id

    return asyncio.run(create())


def add_participant(
    factory: async_sessionmaker,
    route_id: int,
    *,
    surname: str = "Иванов",
    name: str = "Иван",
    middle_name: str | None = None,
    user_id: int | None = None,
    payment_status: str = "unpaid",
    has_started: bool = False,
    has_finished: bool = False,
    started_at=None,
    finished_at=None,
    gender: str = "male",
    date_of_birth: date = date(1990, 1, 1),
    phone_number: str = "+70000000001",
    email: str | None = None,
    form_id: str | None = None,
) -> tuple[int, str]:
    """Создать участника; вернуть (id, form_id)."""

    async def create() -> tuple[int, str]:
        async with factory() as session:
            participant = Participant(
                route_id=route_id,
                form_id=form_id or generate_form_id(),
                surname=surname,
                name=name,
                middle_name=middle_name,
                date_of_birth=date_of_birth,
                gender=gender,
                phone_number=phone_number,
                email=email or f"{surname.lower()}.{name.lower()}@e2e.test",
                user_id=user_id,
                payment_status=payment_status,
                has_started=has_started,
                has_finished=has_finished,
                started_at=started_at,
                finished_at=finished_at,
            )
            session.add(participant)
            await session.commit()
            await session.refresh(participant)
            return participant.id, participant.form_id

    return asyncio.run(create())


def add_map(
    factory: async_sessionmaker,
    *,
    participant_id: int | None = None,
    barcode: str | None = None,
) -> str:
    """Создать карту; вернуть её barcode."""

    async def create() -> str:
        async with factory() as session:
            map_obj = Map(
                participant_id=participant_id,
                barcode=barcode or f"MP2026-{uuid4().hex[:16]}",
            )
            session.add(map_obj)
            await session.commit()
            await session.refresh(map_obj)
            return map_obj.barcode

    return asyncio.run(create())


def assign(factory: async_sessionmaker, user_id: int, checkpoint_id: int) -> None:
    """Назначить КП маркеру напрямую в базе."""

    async def create() -> None:
        async with factory() as session:
            session.add(
                CheckpointAssignment(user_id=user_id, checkpoint_id=checkpoint_id)
            )
            await session.commit()

    asyncio.run(create())
