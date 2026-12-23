from datetime import date, datetime
from typing import Iterable, NamedTuple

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


def _normalize_person(value: str | None) -> str | None:
    """ФИО к сравнимому виду: без пробелов по краям, в нижнем регистре."""
    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _sort_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min
    if value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


class _OwnerContext(NamedTuple):
    """Данные кабинета для привязки записей истории при чтении.

    История не хранит ссылку на аккаунт, поэтому кабинет узнаёт «свои»
    записи по совпадению личности участников и контактов.
    """

    emails: set[str]
    phones: set[str]
    person_keys: list[tuple]

    @property
    def contacts(self) -> set[str]:
        return self.emails | self.phones


class ParticipationHistoryService:
    """История участия в Майской прогулке.

    Записи person-centric: описывают участника (ФИО, дата рождения,
    контакты), а не аккаунт. Один кабинет (users) ведёт несколько
    участников (participants) — это разные множества, поэтому история
    не хранит ссылку на аккаунт: принадлежность записи кабинету
    вычисляется при чтении (см. _row_is_visible).
    """

    @staticmethod
    async def record_finish(
        db: AsyncSession,
        participant: Participant,
        finished_at: datetime | None = None,
    ) -> ParticipationHistory | None:
        """Сохранить участие в истории при финишировании участника.

        Идемпотентно: для одного participant создаётся не более одной записи.
        Запись копирует данные личности из participants (source="current").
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
            participant_id=participant.id,
            year=route.year,
            route_id=route.id,
            route_name=route.name,
            distance=route.distance,
            source="current",
            surname=participant.surname,
            name=participant.name,
            middle_name=participant.middle_name,
            date_of_birth=participant.date_of_birth,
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
            surname=history.surname,
            name=history.name,
            middle_name=history.middle_name,
            date_of_birth=history.date_of_birth,
        )

    @staticmethod
    def _person_key(
        surname: str | None,
        name: str | None,
        middle_name: str | None,
        date_of_birth: date | None,
    ) -> tuple[str | None, str | None, str | None, date | None]:
        """Сравнимый ключ личности: ФИО в нижнем регистре + дата рождения."""
        return (
            _normalize_person(surname),
            _normalize_person(name),
            _normalize_person(middle_name),
            date_of_birth,
        )

    @staticmethod
    async def _owner_context(
        db: AsyncSession,
        user: User,
    ) -> _OwnerContext:
        """Контакты кабинета и ключи личностей его участников.

        Участники (participants) — люди кабинета: один аккаунт ведёт
        несколько участников (семья), поэтому личности собираются из
        participants, а не из аккаунта.
        """
        participants = (
            (
                await db.execute(
                    select(Participant).where(Participant.user_id == user.id)
                )
            )
            .scalars()
            .all()
        )

        emails: set[str] = set()
        account_email = _normalize_email(user.email)
        if account_email:
            emails.add(account_email)

        phones: set[str] = set()
        person_keys: list[tuple] = []
        for participant in participants:
            email = _normalize_email(participant.email)
            phone = _normalize_phone(participant.phone_number)
            if email:
                emails.add(email)
            if phone:
                phones.add(phone)
            person_keys.append(
                ParticipationHistoryService._person_key(
                    participant.surname,
                    participant.name,
                    participant.middle_name,
                    participant.date_of_birth,
                )
            )

        return _OwnerContext(
            emails=emails,
            phones=phones,
            person_keys=person_keys,
        )

    @staticmethod
    def _identity_matches(
        row: ParticipationHistory,
        person_keys: list[tuple],
    ) -> bool:
        """Совпадение личности записи с одним из участников кабинета.

        Фамилия и имя сравниваются строго; отчество и дата рождения —
        с допуском на неполноту данных (NULL с одной стороны считается
        совпадением), чтобы не терять записи из-за пропущенного поля в
        старом сервисе. Совпадающая дата рождения отсекает тёзок.
        """
        row_key = ParticipationHistoryService._person_key(
            row.surname, row.name, row.middle_name, row.date_of_birth
        )
        if row_key[0] is None or row_key[1] is None:
            return False

        for surname, name, middle_name, date_of_birth in person_keys:
            if surname != row_key[0] or name != row_key[1]:
                continue
            if (
                middle_name is not None
                and row_key[2] is not None
                and middle_name != row_key[2]
            ):
                continue
            if (
                date_of_birth is not None
                and row_key[3] is not None
                and date_of_birth != row_key[3]
            ):
                continue
            return True
        return False

    @staticmethod
    def _row_is_visible(
        row: ParticipationHistory,
        user: User,
        context: _OwnerContext,
    ) -> bool:
        """Правила привязки записи истории к кабинету.

        1. Email записи совпадает с email аккаунта — аккаунт уникален
           в системе, запись принадлежит этой семье.
        2. Личность записи совпадает с участником кабинета и пересекаются
           контакты (email/телефон записи с контактами кабинета) — защита
           от общих телефонов разных семей.
        3. У записи нет контактов, но личность совпала (такая запись
           обязана нести дату рождения) — совпадения личности достаточно.
        4. Исторические записи без ФИО видны только по пересечению
           контактов.
        """
        row_contacts = {
            contact
            for contact in (
                _normalize_email(row.email),
                _normalize_phone(row.phone_number),
            )
            if contact
        }

        account_email = _normalize_email(user.email)
        if account_email and account_email in row_contacts:
            return True

        if _normalize_person(row.surname) and _normalize_person(row.name):
            if not ParticipationHistoryService._identity_matches(
                row, context.person_keys
            ):
                return False
            if not row_contacts:
                return True
            return bool(row_contacts & context.contacts)

        return bool(row_contacts & context.contacts)

    @staticmethod
    async def get_history(
        db: AsyncSession,
        user: User,
        year: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ParticipationHistoryResponse:
        """История участия кабинета.

        Записи истории не привязаны к аккаунту, поэтому принадлежность
        вычисляется при чтении: по уникальному email аккаунта, либо по
        совпадению личности участника кабинета и пересечению контактов.
        Дополнительно выводятся уже завершённые участия из participants,
        для которых ещё нет записи истории.
        """

        context = await ParticipationHistoryService._owner_context(db, user)

        # Предварительное сужение выборки на уровне SQL: окончательная
        # проверка привязки выполняется в Python (LOWER() в SQLite
        # не работает с кириллицей, поэтому ФИО сравнивается только там).
        # Записи без личности не могут привязаться никак, кроме контактов.
        prefilter = []
        if context.emails:
            prefilter.append(
                func.lower(ParticipationHistory.email).in_(context.emails)
            )
        if context.phones:
            prefilter.append(
                ParticipationHistory.phone_number.in_(context.phones)
            )
        prefilter.append(
            and_(
                ParticipationHistory.surname.is_not(None),
                ParticipationHistory.name.is_not(None),
            )
        )

        history_conditions = []
        if year is not None:
            history_conditions.append(ParticipationHistory.year == year)
        history_conditions.append(or_(*prefilter))

        result = await db.execute(
            select(ParticipationHistory, Participant)
            .outerjoin(
                Participant,
                ParticipationHistory.participant_id == Participant.id,
            )
            .where(*history_conditions)
        )

        explicit_items: list[ParticipationHistoryItem] = []
        explicit_participant_ids: set[int] = set()
        for history, participant in result.all():
            if not ParticipationHistoryService._row_is_visible(
                history, user, context
            ):
                continue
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
                    surname=participant.surname,
                    name=participant.name,
                    middle_name=participant.middle_name,
                    date_of_birth=participant.date_of_birth,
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
    async def import_records(
        db: AsyncSession,
        records: Iterable[ParticipationHistoryImportRecord],
    ) -> ParticipationHistoryImportResponse:
        """Импортировать историю прошлых лет из старого сервиса.

        Записи описывают участника (ФИО + дискриминатор: email, телефон
        или дата рождения) и не привязываются к аккаунту: пользователь
        и участник это разные множества. Идемпотентность: повторный
        импорт той же личности (ФИО + дата рождения) в том же году на
        том же маршруте пропускается. Повторный импорт с новыми
        контактами не обновляет контакты уже созданных записей.
        """

        created = 0
        skipped = 0
        errors: list[str] = []

        # Тождества уже существующих импортированных записей. Сравнение
        # выполняется в Python: LOWER() в SQLite не работает с кириллицей.
        existing_identities = {
            (
                _normalize_person(row[0]),
                _normalize_person(row[1]),
                _normalize_person(row[2]),
                row[3],
                row[4],
                _normalize_person(row[5]),
            )
            for row in (
                await db.execute(
                    select(
                        ParticipationHistory.surname,
                        ParticipationHistory.name,
                        ParticipationHistory.middle_name,
                        ParticipationHistory.date_of_birth,
                        ParticipationHistory.year,
                        ParticipationHistory.route_name,
                    ).where(ParticipationHistory.source == "import")
                )
            ).all()
        }

        for index, record in enumerate(records):
            try:
                route_name = record.route_name.strip()
                if not route_name:
                    raise ValueError("Пустое название маршрута")

                surname = record.surname.strip()
                name = record.name.strip()
                if not surname or not name:
                    raise ValueError("ФИО участника обязательно")

                middle_name = (record.middle_name or "").strip() or None
                date_of_birth = record.date_of_birth
                email = _normalize_email(record.email)
                phone = _normalize_phone(record.phone_number)

                identity = (
                    _normalize_person(surname),
                    _normalize_person(name),
                    _normalize_person(middle_name),
                    date_of_birth,
                    record.year,
                    _normalize_person(route_name),
                )
                if identity in existing_identities:
                    skipped += 1
                    continue
                existing_identities.add(identity)

                db.add(
                    ParticipationHistory(
                        participant_id=None,
                        route_id=None,
                        year=record.year,
                        route_name=route_name,
                        distance=record.distance,
                        source="import",
                        surname=surname,
                        name=name,
                        middle_name=middle_name,
                        date_of_birth=date_of_birth,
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
