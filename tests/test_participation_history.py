"""Проверки истории участия в Майской прогулке.

История person-centric: записи описывают участника (ФИО, дата рождения,
контакты), а не аккаунт. Привязка к кабинету вычисляется при чтении.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime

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
        self.assertEqual(rows[0].source, "current")
        # Запись хранит данные участника, а не аккаунта.
        self.assertEqual(rows[0].surname, "Иванов")
        self.assertEqual(rows[0].name, "Иван")
        self.assertEqual(rows[0].date_of_birth, date(1990, 1, 1))
        # Контакты нормализуются при записи.
        self.assertEqual(rows[0].email, "participant@example.com")
        self.assertEqual(rows[0].phone_number, "+70000000000")
        self.assertNotIn("user_id", ParticipationHistory.__table__.columns)
        self.assertNotIn("external_id", ParticipationHistory.__table__.columns)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].year, 2026)
        self.assertEqual(history.history[0].surname, "Иванов")

    async def test_import_old_service_history_and_idempotency(self) -> None:
        records = [
            ParticipationHistoryImportRecord(
                surname="Иванов",
                name="Иван",
                email="participant@example.com",
                year=2024,
                route_name="Маршрут 2024",
                distance=12.0,
            ),
            ParticipationHistoryImportRecord(
                surname="Петров",
                name="Пётр",
                email="other@example.com",
                year=2023,
                route_name="Маршрут 2023",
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
        self.assertEqual(history.history[0].surname, "Иванов")

    async def test_family_shared_contacts_same_route_not_deduped(self) -> None:
        # Двое членов семьи с общими контактами прошли один маршрут в
        # одном году: дедуп по личности, а не по аккаунту.
        self.db.add(
            Participant(
                user_id=self.user.id,
                route_id=self.route.id,
                form_id="P2026-MARIA",
                surname="Иванова",
                name="Мария",
                date_of_birth=date(1992, 3, 3),
                gender="female",
                phone_number="+70000000000",
                email=self.user.email,
                payment_status="paid",
            )
        )
        await self.db.commit()

        records = [
            ParticipationHistoryImportRecord(
                surname="Иванов",
                name="Иван",
                email="participant@example.com",
                year=2024,
                route_name="Маршрут 2024",
            ),
            ParticipationHistoryImportRecord(
                surname="Иванова",
                name="Мария",
                email="participant@example.com",
                year=2024,
                route_name="Маршрут 2024",
            ),
        ]
        result = await ParticipationHistoryService.import_records(self.db, records)
        self.assertEqual(result.created, 2)
        self.assertEqual(result.errors, [])

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 2)
        self.assertEqual(
            {item.name for item in history.history}, {"Иван", "Мария"}
        )

    async def test_unlinked_import_is_shown_by_email(self) -> None:
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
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

    async def test_homonym_with_shared_phone_is_hidden(self) -> None:
        # Тёзка из другой семьи: телефон общий, дата рождения другая —
        # запись чужому кабинету не показывается.
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
            phone_number="+70000000000",
            date_of_birth=date(1985, 5, 5),
            year=2021,
            route_name="Маршрут 2021",
        )
        result = await ParticipationHistoryService.import_records(self.db, [record])
        self.assertEqual(result.created, 1)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 0)

    async def test_identity_match_without_contacts(self) -> None:
        # Запись без контактов, но с ФИО и датой рождения: видна по
        # совпадению личности.
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
            date_of_birth=date(1990, 1, 1),
            year=2020,
            route_name="Маршрут 2020",
        )
        result = await ParticipationHistoryService.import_records(self.db, [record])
        self.assertEqual(result.created, 1)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].year, 2020)

    async def test_identity_match_with_foreign_contact_is_hidden(self) -> None:
        # Личность совпала, но контакт записи чужой — не показываем:
        # совпадение ФИО без пересечения контактов недостаточно.
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
            date_of_birth=date(1990, 1, 1),
            phone_number="+79995556666",
            year=2018,
            route_name="Маршрут 2018",
        )
        result = await ParticipationHistoryService.import_records(self.db, [record])
        self.assertEqual(result.created, 1)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 0)

    async def test_account_email_shows_record_even_with_other_birth_date(self) -> None:
        # Email аккаунта уникален в системе: запись семьи показывается,
        # даже если старый сервис записал другую дату рождения.
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
            email="participant@example.com",
            date_of_birth=date(1985, 5, 5),
            year=2019,
            route_name="Маршрут 2019",
        )
        result = await ParticipationHistoryService.import_records(self.db, [record])
        self.assertEqual(result.created, 1)

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)

    async def test_finish_record_is_idempotent(self) -> None:
        # Повторный финиш не создаёт вторую запись.
        await ScanService._update_participant_status(
            self.db, self.participant, 2
        )
        await self.db.commit()

        first = await ParticipationHistoryService.record_finish(
            self.db, self.participant
        )
        self.assertIsNotNone(first)
        second = await ParticipationHistoryService.record_finish(
            self.db, self.participant
        )
        self.assertEqual(second.id, first.id)

        rows = (
            await self.db.execute(select(ParticipationHistory))
        ).scalars().all()
        self.assertEqual(len(rows), 1)

    async def test_finish_normalizes_contacts(self) -> None:
        # Контакты участника приводятся к единому виду при записи.
        self.participant.email = "  PARTICIPANT@Example.COM "
        self.participant.phone_number = " +7 000 000-00-00 "
        await self.db.commit()
        await ScanService._update_participant_status(
            self.db, self.participant, 2
        )
        await self.db.commit()

        rows = (
            await self.db.execute(select(ParticipationHistory))
        ).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].email, "participant@example.com")

    async def test_derived_history_without_record(self) -> None:
        # Участие завершено, но записи истории нет (данные, созданные до
        # появления таблицы истории): кабинет всё равно видит участие.
        self.participant.has_finished = True
        self.participant.finished_at = datetime(2026, 5, 1, 12, 0, 0)
        await self.db.commit()

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)
        item = history.history[0]
        self.assertEqual(item.source, "current")
        self.assertIsNone(item.id)
        self.assertEqual(item.participant_id, self.participant.id)
        self.assertEqual(item.form_id, "P2026-TEST")
        self.assertEqual(item.surname, "Иванов")
        self.assertEqual(item.name, "Иван")

    async def test_records_are_isolated_between_accounts(self) -> None:
        # История одного кабинета не видна другому.
        other = User(
            username="other",
            email="other@example.com",
            hashed_password="hash",
            role="user",
        )
        self.db.add(other)
        await self.db.flush()
        self.db.add(
            Participant(
                user_id=other.id,
                route_id=self.route.id,
                form_id="P2026-OTHER",
                surname="Сидоров",
                name="Сидор",
                date_of_birth=date(1980, 2, 2),
                gender="male",
                phone_number="+71112223344",
                email="other@example.com",
                payment_status="paid",
            )
        )
        await self.db.commit()

        await ParticipationHistoryService.import_records(
            self.db,
            [
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Иван",
                    email=self.user.email,
                    year=2024,
                    route_name="Маршрут 2024",
                ),
            ],
        )

        own = await ParticipationHistoryService.get_history(self.db, self.user)
        self.assertEqual(own.total, 1)

        foreign = await ParticipationHistoryService.get_history(self.db, other)
        self.assertEqual(foreign.total, 0)

    async def test_user_without_participants_sees_family_history(self) -> None:
        # Кабинет без участников: семейная история видна по уникальному
        # email аккаунта.
        fresh = User(
            username="fresh",
            email="fresh@example.com",
            hashed_password="hash",
            role="user",
        )
        self.db.add(fresh)
        await self.db.commit()

        await ParticipationHistoryService.import_records(
            self.db,
            [
                ParticipationHistoryImportRecord(
                    surname="Свежов",
                    name="Семён",
                    email="fresh@example.com",
                    year=2024,
                    route_name="Маршрут 2024",
                ),
            ],
        )

        history = await ParticipationHistoryService.get_history(self.db, fresh)
        self.assertEqual(history.total, 1)
        self.assertEqual(history.history[0].surname, "Свежов")

    async def test_identity_tolerance_on_partial_data(self) -> None:
        # Отчество и дата рождения не обязаны совпадать, если у одной из
        # сторон поле пустое; разные отчества не совпадают.
        self.db.add(
            Participant(
                user_id=self.user.id,
                route_id=self.route.id,
                form_id="P2026-PETR",
                surname="Иванов",
                name="Пётр",
                middle_name="Сергеевич",
                date_of_birth=date(1965, 7, 7),
                gender="male",
                phone_number="+74445556666",
                # Отдельный email: чтобы работало правило «личность +
                # контакты», а не «email аккаунта».
                email="petr@example.com",
                payment_status="paid",
            )
        )
        await self.db.commit()

        result = await ParticipationHistoryService.import_records(
            self.db,
            [
                # Отчество отсутствует в старой выгрузке — совпадает.
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Пётр",
                    email="petr@example.com",
                    year=2019,
                    route_name="Маршрут 2019",
                ),
                # Дата рождения отсутствует в старой выгрузке — совпадает.
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Пётр",
                    email="petr@example.com",
                    year=2018,
                    route_name="Маршрут 2018",
                ),
                # Другое отчество — не совпадает, запись скрыта.
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Пётр",
                    middle_name="Андреевич",
                    email="petr@example.com",
                    year=2017,
                    route_name="Маршрут 2017",
                ),
            ],
        )
        self.assertEqual(result.created, 3)
        self.assertEqual(result.errors, [])

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 2)
        self.assertEqual(
            {item.year for item in history.history}, {2019, 2018}
        )

    async def test_history_sorted_by_year_desc(self) -> None:
        # Финиш текущего года и импорт прошлых лет в одном ответе.
        await ScanService._update_participant_status(
            self.db, self.participant, 2
        )
        await self.db.commit()
        await ParticipationHistoryService.import_records(
            self.db,
            [
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Иван",
                    email=self.user.email,
                    year=2024,
                    route_name="Маршрут 2024",
                ),
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Иван",
                    email=self.user.email,
                    year=2022,
                    route_name="Маршрут 2022",
                ),
            ],
        )

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 3)
        self.assertEqual(
            [item.year for item in history.history], [2026, 2024, 2022]
        )
        self.assertEqual(
            [item.source for item in history.history],
            ["current", "import", "import"],
        )

    async def test_import_dedup_within_batch(self) -> None:
        # Дубликат внутри одного файла импорта пропускается.
        record = ParticipationHistoryImportRecord(
            surname="Иванов",
            name="Иван",
            email=self.user.email,
            year=2024,
            route_name="Маршрут 2024",
        )
        result = await ParticipationHistoryService.import_records(
            self.db, [record, record.model_copy()]
        )
        self.assertEqual(result.created, 1)
        self.assertEqual(result.skipped, 1)

    async def test_import_reports_errors_and_keeps_batch(self) -> None:
        # Ошибка одной записи не прерывает пакет.
        records = [
            ParticipationHistoryImportRecord(
                surname="Иванов",
                name="Иван",
                email=self.user.email,
                year=2024,
                route_name="Маршрут 2024",
            ),
            # Пробел вместо фамилии проходит схему, отклоняется сервисом.
            ParticipationHistoryImportRecord(
                surname=" ",
                name="Пётр",
                email=self.user.email,
                year=2023,
                route_name="Маршрут 2023",
            ),
        ]
        result = await ParticipationHistoryService.import_records(
            self.db, records
        )
        self.assertEqual(result.created, 1)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("Запись #2", result.errors[0])
        self.assertIn("ФИО участника обязательно", result.errors[0])

        history = await ParticipationHistoryService.get_history(
            self.db, self.user
        )
        self.assertEqual(history.total, 1)

    async def test_import_empty_batch(self) -> None:
        result = await ParticipationHistoryService.import_records(self.db, [])
        self.assertEqual(result.created, 0)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(result.errors, [])

    async def test_import_requires_person_fields(self) -> None:
        # Без фамилии запись не принимается.
        with self.assertRaises(ValidationError):
            ParticipationHistoryImportRecord(
                name="Иван",
                email="participant@example.com",
                year=2024,
                route_name="Маршрут 2024",
            )
        # Без дискриминатора (email / телефон / дата рождения) тоже.
        with self.assertRaises(ValidationError):
            ParticipationHistoryImportRecord(
                surname="Иванов",
                name="Иван",
                year=2024,
                route_name="Маршрут 2024",
            )

    async def test_import_rejects_current_year(self) -> None:
        with self.assertRaises(ValidationError):
            ParticipationHistoryImportRecord(
                surname="Иванов",
                name="Иван",
                email="participant@example.com",
                year=2026,
                route_name="Текущий год",
            )

    async def test_history_filters_by_year_and_paginates(self) -> None:
        await ParticipationHistoryService.import_records(
            self.db,
            [
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Иван",
                    email=self.user.email,
                    year=2023,
                    route_name="Маршрут 2023",
                ),
                ParticipationHistoryImportRecord(
                    surname="Иванов",
                    name="Иван",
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
