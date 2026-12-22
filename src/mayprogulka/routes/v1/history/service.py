from datetime import datetime
from typing import Iterable

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mayprogulka.database.models import (
    Participant,
    ParticipationHistory,
    Route,
    User,
)
from mayprogulka.models.history import (
    ParticipationHistoryImportRecord,
    ParticipationHistoryImportResponse,
    ParticipationHistoryItem,
    ParticipationHistoryResponse,
)


def _normalize_email(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _normalize_phone(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip()
    return normalized or None


def _sort_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min
    if value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


class ParticipationHistoryService:
    """История участия в Майской прогулке."""

    @staticmethod
    async def record_finish(
        db: AsyncSession,
        participant: Participant,
        finished_at: datetime | None = None,
    ) -> ParticipationHistory | None:
        """Сохранить участие в истории при финишировании участника.

        Идемпотентно: для одного participant создаётся не более одной записи.
        Вызывающий код отвечает за commit.
        """

        existing = (
            await db.execute(
                select(ParticipationHistory).where(
                    ParticipationHistory.participant_id == participant.id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.finished_at is None:
                existing.finished_at = (
                    finished_at or participant.finished_at or datetime.utcnow()
                )
            return existing

        route = await db.get(Route, participant.route_id)
        if route is None:
            return None

        history = ParticipationHistory(
            user_id=participant.user_id,
            participant_id=participant.id,
            year=route.year,
            route_id=route.id,
            route_name=route.name,
            distance=route.distance,
            source="current",
            email=_normalize_email(participant.email),
            phone_number=_normalize_phone(participant.phone_number),
            finished_at=(
                finished_at or participant.finished_at or datetime.utcnow()
            ),
        )
        db.add(history)
        return history

    @staticmethod
    def _history_item(
        history: ParticipationHistory,
        participant: Participant | None = None,
    ) -> ParticipationHistoryItem:
        return ParticipationHistoryItem(
            id=history.id,
            year=history.year,
            route_id=history.route_id,
            route_name=history.route_name,
            distance=history.distance,
            source=history.source,
            finished_at=history.finished_at,
            participant_id=history.participant_id,
            form_id=participant.form_id if participant is not None else None,
            external_id=history.external_id,
        )

    @staticmethod
    async def get_history(
        db: AsyncSession,
        user: User,
        year: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ParticipationHistoryResponse:
        """История участия текущего пользователя.

        Возвращает сохранённые записи (импорт прошлых лет и финиши текущего
        года), а также подстраховочно подтягивает уже завершённые участия
        из таблицы participants, если для них ещё нет записи истории.
        """

        email = _normalize_email(user.email)
        user_phone_subquery = select(Participant.phone_number).where(
            Participant.user_id == user.id
        )

        owner_conditions = [ParticipationHistory.user_id == user.id]
        unlinked_conditions = []
        if email:
            unlinked_conditions.append(
                func.lower(ParticipationHistory.email) == email
            )
        unlinked_conditions.append(
            ParticipationHistory.phone_number.in_(user_phone_subquery)
        )
        owner_conditions.append(
            and_(
                ParticipationHistory.user_id.is_(None),
                or_(*unlinked_conditions),
            )
        )

        history_conditions = [or_(*owner_conditions)]
        if year is not None:
            history_conditions.append(ParticipationHistory.year == year)

        result = await db.execute(
            select(ParticipationHistory, Participant)
            .outerjoin(
                Participant,
                ParticipationHistory.participant_id == Participant.id,
            )
            .where(*history_conditions)
        )
        explicit_rows = result.all()

        explicit_items: list[ParticipationHistoryItem] = []
        explicit_participant_ids: set[int] = set()
        for history, participant in explicit_rows:
            explicit_items.append(
                ParticipationHistoryService._history_item(history, participant)
            )
            if history.participant_id is not None:
                explicit_participant_ids.add(history.participant_id)

        # Совместимость с уже завершёнными участиями, созданными до
        # появления таблицы истории (или напрямую через БД).
        derived_conditions = [
            Participant.user_id == user.id,
            Participant.has_finished.is_(True),
        ]
        if year is not None:
            derived_conditions.append(Route.year == year)
        derived_result = await db.execute(
            select(Participant, Route)
            .join(Route, Participant.route_id == Route.id)
            .where(*derived_conditions)
        )
        derived_items: list[ParticipationHistoryItem] = []
        for participant, route in derived_result.all():
            if participant.id in explicit_participant_ids:
                continue
            derived_items.append(
                ParticipationHistoryItem(
                    id=None,
                    year=route.year,
                    route_id=route.id,
                    route_name=route.name,
                    distance=route.distance,
                    source="current",
                    finished_at=participant.finished_at,
                    participant_id=participant.id,
                    form_id=participant.form_id,
                    external_id=None,
                )
            )

        items = explicit_items + derived_items
        items.sort(
            key=lambda item: (
                item.year,
                _sort_datetime(item.finished_at),
                item.id or 0,
            ),
            reverse=True,
        )

        total = len(items)
        page = items[offset : offset + limit]
        return ParticipationHistoryResponse(
            history=page,
            total=total,
            limit=limit,
            offset=offset,
        )

    @staticmethod
    async def _resolve_user_id(
        db: AsyncSession,
        record: ParticipationHistoryImportRecord,
    ) -> int | None:
        if record.user_id is not None:
            user = await db.get(User, record.user_id)
            if user is None:
                raise ValueError(f"Пользователь с id={record.user_id} не найден")
            return user.id

        email = _normalize_email(record.email)
        phone = _normalize_phone(record.phone_number)

        user = None
        if email:
            user = (
                await db.execute(
                    select(User).where(func.lower(User.email) == email)
                )
            ).scalar_one_or_none()
        if user is None and phone:
            participant_user_id = (
                await db.execute(
                    select(Participant.user_id)
                    .where(
                        Participant.phone_number == phone,
                        Participant.user_id.is_not(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if participant_user_id is not None:
                user = await db.get(User, participant_user_id)
        if user is None and email:
            participant_user_id = (
                await db.execute(
                    select(Participant.user_id)
                    .where(
                        func.lower(Participant.email) == email,
                        Participant.user_id.is_not(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if participant_user_id is not None:
                user = await db.get(User, participant_user_id)

        return user.id if user is not None else None

    @staticmethod
    async def import_records(
        db: AsyncSession,
        records: Iterable[ParticipationHistoryImportRecord],
    ) -> ParticipationHistoryImportResponse:
        """Импортировать историю прошлых лет из старого сервиса.

        Записи идемпотентны: повторный импорт той же записи (по external_id
        или по совпадению владельца, года и названия маршрута) пропускается.
        """

        created = 0
        skipped = 0
        errors: list[str] = []

        for index, record in enumerate(records):
            try:
                route_name = record.route_name.strip()
                if not route_name:
                    raise ValueError("Пустое название маршрута")

                user_id = await ParticipationHistoryService._resolve_user_id(
                    db, record
                )
                email = _normalize_email(record.email)
                phone = _normalize_phone(record.phone_number)

                if user_id is not None and email is None:
                    user = await db.get(User, user_id)
                    if user is not None:
                        email = _normalize_email(user.email)

                if record.external_id is not None:
                    existing = (
                        await db.execute(
                            select(ParticipationHistory.id).where(
                                ParticipationHistory.external_id
                                == str(record.external_id)
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        skipped += 1
                        continue

                if user_id is not None:
                    owner_condition = ParticipationHistory.user_id == user_id
                elif email is not None:
                    owner_condition = and_(
                        ParticipationHistory.user_id.is_(None),
                        func.lower(ParticipationHistory.email) == email,
                    )
                elif phone is not None:
                    owner_condition = and_(
                        ParticipationHistory.user_id.is_(None),
                        ParticipationHistory.phone_number == phone,
                    )
                else:
                    raise ValueError("Не удалось определить владельца записи")

                duplicate = (
                    await db.execute(
                        select(ParticipationHistory.id).where(
                            owner_condition,
                            ParticipationHistory.year == record.year,
                            func.lower(ParticipationHistory.route_name)
                            == route_name.lower(),
                        )
                    )
                ).scalar_one_or_none()
                if duplicate is not None:
                    skipped += 1
                    continue

                db.add(
                    ParticipationHistory(
                        user_id=user_id,
                        participant_id=None,
                        year=record.year,
                        route_id=None,
                        route_name=route_name,
                        distance=record.distance,
                        source="import",
                        external_id=(
                            str(record.external_id)
                            if record.external_id is not None
                            else None
                        ),
                        email=email,
                        phone_number=phone,
                        finished_at=record.finished_at,
                    )
                )
                created += 1
            except ValueError as exc:
                errors.append(f"Запись #{index + 1}: {exc}")
            except Exception as exc:  # pragma: no cover - защита пакетного импорта
                errors.append(f"Запись #{index + 1}: ошибка импорта: {exc}")

        await db.commit()
        return ParticipationHistoryImportResponse(
            created=created,
            skipped=skipped,
            errors=errors,
        )
