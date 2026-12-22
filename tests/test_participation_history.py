"""Проверки истории участия в Майской прогулке."""

from __future__ import annotations

import unittest
from datetime import date

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from mayprogulka.database.database import Base
from mayprogulka.database.models import (
    Checkpoint,
    CheckpointPositions,
    Participant,
    ParticipationHistory,
    Route,
    User,
)
from mayprogulka.models.history import ParticipationHistoryImportRecord
from mayprogulka.routes.v1.history.service import ParticipationHistoryService
from mayprogulka.routes.v1.scans.service import ScanService


class ParticipationHistoryTests(unittest.IsolatedAsyncioTestCase):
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

        self.user = User(
            username="participant",
            email="participant@example.com",
            hashed_password="hash",
            role="user",
        )
        self.db.add(self.user)
        await self.db.flush()

        self.route = Route(
            year=2026,
            name="Маршрут 2026",
            distance=10.0,
            is_active=True,
        )
        self.db.add(self.route)
        await self.db.flush()

        self.start = Checkpoint(
            route_id=self.route.id,
            barcode="CP-START",
            name="Старт",
            address="Старт",
            coordinates="55.75,37.61",
        )
        self.finish = Checkpoint(
            route_id=self.route.id,
            barcode="CP-FINISH",
            name="Финиш",
            address="Финиш",
            coordinates="55.75,37.62",
        )
        self.db.add_all([self.start, self.finish])
        await self.db.flush()
        self.db.add_all(
            [
                CheckpointPositions(
                    checkpoint_id=self.start.id,
                    route_id=self.route.id,
                    position=1,
                ),
                CheckpointPositions(
                    checkpoint_id=self.finish.id,
                    route_id=self.route.id,
                    position=2,
                ),
            ]
        )

        self.participant = Participant(
            user_id=self.user.id,
            route_id=self.route.id,
            form_id="P2026-TEST",
            surname="Иванов",
            name="Иван",
            date_of_birth=date(1990, 1, 1),
            gender="male",
            phone_number="+70000000000",
            email=self.user.email,
            payment_status="paid",
            has_started=True,
        )
        self.db.add(self.participant)
        await self.db.commit()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def test_finish_creates_history_record(self) -> None:
        # Старт ещё не финиш — истории нет.
        await ScanService._update_participant_status(
            self.db, self.participant, 1
        )
        await self.db.commit()
        rows = (await self.db.execute(select(ParticipationHistory))).scalars().all()
        self.assertEqual(rows, [])

        await ScanService._update_participant_status(
            self.db, self.participant, 2
        )
        await self.db.commit()

        self.assertTrue(self.participant.has_finished)
        rows = (await self.db.execute(select(ParticipationHistory))).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].year, 2026)
        self.assertEqual(rows[0].route_name, "Маршрут 2026")
        self.assertEqual(rows[0].participant_id, self.participant.id)
        self.assertEqual(rows[0].user_id, self.user.id)
        self.assertEqual(rows[0].source, "current")

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].year, 2026)

    async def test_import_old_service_history_and_idempotency(self) -> None:
        records = [
            ParticipationHistoryImportRecord(
                email="participant@example.com",
                year=2024,
                route_name="Маршрут 2024",
                distance=12.0,
                external_id="old-1",
            ),
            ParticipationHistoryImportRecord(
                email="other@example.com",
                year=2023,
                route_name="Маршрут 2023",
                external_id="old-2",
            ),
        ]
        first = await ParticipationHistoryService.import_records(self.db, records)
        self.assertEqual(first.created, 2)
        self.assertEqual(first.errors, [])

        second = await ParticipationHistoryService.import_records(self.db, records)
        self.assertEqual(second.created, 0)
        self.assertEqual(second.skipped, 2)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].year, 2024)
        self.assertEqual(history.history[0].source, "import")
        self.assertEqual(history.history[0].route_name, "Маршрут 2024")

    async def test_unlinked_import_is_shown_by_email(self) -> None:
        record = ParticipationHistoryImportRecord(
            email="PARTICIPANT@example.com",
            year=2022,
            route_name="Маршрут 2022",
        )
        result = await ParticipationHistoryService.import_records(self.db, [record])
        self.assertEqual(result.created, 1)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].year, 2022)

    async def test_import_rejects_current_year(self) -> None:
        with self.assertRaises(ValidationError):
            ParticipationHistoryImportRecord(
                email="participant@example.com",
                year=2026,
                route_name="Текущий год",
            )

    async def test_history_filters_by_year_and_paginates(self) -> None:
        await ParticipationHistoryService.import_records(
            self.db,
            [
                ParticipationHistoryImportRecord(
                    email=self.user.email,
                    year=2023,
                    route_name="Маршрут 2023",
                ),
                ParticipationHistoryImportRecord(
                    email=self.user.email,
                    year=2024,
                    route_name="Маршрут 2024",
                ),
            ],
        )
        only_2023 = await ParticipationHistoryService.get_history(
            self.db, self.user, year=2023
        )
        self.assertEqual(only_2023.total, 1)
        self.assertEqual(only_2023.history[0].year, 2023)

        page = await ParticipationHistoryService.get_history(
            self.db, self.user, limit=1, offset=1
        )
        self.assertEqual(page.total, 2)
        self.assertEqual(len(page.history), 1)
        self.assertEqual(page.history[0].year, 2023)


if __name__ == "__main__":
    unittest.main()
