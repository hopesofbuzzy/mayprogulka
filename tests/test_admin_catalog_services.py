"""Интеграционные проверки сервисов центра управления.

Тесты используют отдельную SQLite-базу в памяти и не зависят от рабочей БД.
"""

from __future__ import annotations

import unittest
from datetime import date

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from mayprogulka.database.database import Base
from mayprogulka.database.models import (
    Checkpoint,
    CheckpointPositions,
    Participant,
    Route,
)
from mayprogulka.models.checkpoints import CheckpointUpdateRequest
from mayprogulka.models.routes import RouteUpdateRequest
from mayprogulka.routes.v1.checkpoints.service import CheckpointService
from mayprogulka.routes.v1.routes.service import RouteService


class AdminCatalogServicesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.session_factory = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
        )
        self.db = self.session_factory()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def _route(self, name: str, year: int = 2026) -> Route:
        route = Route(year=year, name=name, distance=10.0, is_active=True)
        self.db.add(route)
        await self.db.commit()
        await self.db.refresh(route)
        return route

    async def _checkpoint(
        self,
        route: Route,
        name: str,
        position: int,
    ) -> Checkpoint:
        checkpoint = Checkpoint(
            route_id=route.id,
            barcode=f"CP-{name}",
            name=name,
            address="Адрес",
            coordinates="55.75,37.61",
        )
        self.db.add(checkpoint)
        await self.db.flush()
        self.db.add(
            CheckpointPositions(
                checkpoint_id=checkpoint.id,
                route_id=route.id,
                position=position,
            )
        )
        await self.db.commit()
        await self.db.refresh(checkpoint)
        return checkpoint

    async def test_route_year_can_be_updated(self) -> None:
        route = await self._route("Старый маршрут", year=2025)
        payload = RouteUpdateRequest(year=2027).model_dump(exclude_unset=True)

        updated = await RouteService.update_route(self.db, route.id, payload)

        self.assertEqual(updated.year, 2027)

    async def test_checkpoint_can_move_to_another_route(self) -> None:
        first = await self._route("Первый")
        second = await self._route("Второй")
        checkpoint = await self._checkpoint(first, "КП-1", position=1)

        response = await CheckpointService.update(
            self.db,
            checkpoint.id,
            CheckpointUpdateRequest(route_id=second.id),
        )

        self.assertEqual(response.route_id, second.id)
        self.assertEqual(response.position, 1)

        old_route_points = await CheckpointService.get_by_route(self.db, first.id)
        new_route_points = await CheckpointService.get_by_route(self.db, second.id)
        self.assertEqual(old_route_points, [])
        self.assertEqual([point.id for point in new_route_points], [checkpoint.id])

    async def test_checkpoint_position_is_returned_when_only_name_changes(self) -> None:
        route = await self._route("Маршрут")
        checkpoint = await self._checkpoint(route, "КП-1", position=3)

        response = await CheckpointService.update(
            self.db,
            checkpoint.id,
            CheckpointUpdateRequest(name="Новое имя"),
        )

        self.assertEqual(response.position, 3)
        self.assertEqual(response.name, "Новое имя")

    async def test_checkpoint_move_to_taken_position_returns_conflict(self) -> None:
        first = await self._route("Первый")
        second = await self._route("Второй")
        await self._checkpoint(second, "Занятый", position=1)
        checkpoint = await self._checkpoint(first, "КП-1", position=1)

        with self.assertRaises(HTTPException) as context:
            await CheckpointService.update(
                self.db,
                checkpoint.id,
                CheckpointUpdateRequest(route_id=second.id, position=1),
            )

        self.assertEqual(context.exception.status_code, 409)

    async def test_used_route_delete_returns_conflict_and_keeps_route(self) -> None:
        route = await self._route("Используемый")
        self.db.add(
            Participant(
                route_id=route.id,
                form_id="FORM-1",
                surname="Иванов",
                name="Иван",
                date_of_birth=date(1990, 1, 1),
                gender="male",
                phone_number="+70000000000",
                email="ivan@example.com",
            )
        )
        await self.db.commit()

        with self.assertRaises(HTTPException) as context:
            await RouteService.delete_route(self.db, route.id)

        self.assertEqual(context.exception.status_code, 409)
        stored = await RouteService.get_route_by_id(self.db, route.id)
        self.assertTrue(stored.is_active)

    async def test_unused_route_is_deleted(self) -> None:
        route = await self._route("Свободный")

        await RouteService.delete_route(self.db, route.id)

        with self.assertRaises(HTTPException) as context:
            await RouteService.get_route_by_id(self.db, route.id)
        self.assertEqual(context.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
