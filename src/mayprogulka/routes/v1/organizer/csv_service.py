"""CSV-импорт маршрутов и контрольных пунктов для организатора."""

from __future__ import annotations

import csv
import io

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mayprogulka.database.models import (
    Checkpoint,
    CheckpointPositions,
    Route,
)
from mayprogulka.models.checkpoints import CheckpointCsvImportResponse
from mayprogulka.models.routes import CsvImportError, RouteCsvImportResponse
from mayprogulka.utils.checkpoint_barcode import generate_checkpoint_barcode


ROUTE_CSV_COLUMNS = [
    "code",
    "year",
    "name",
    "distance",
    "description",
    "is_active",
]

CHECKPOINT_CSV_COLUMNS = [
    "route_code",
    "route_year",
    "route_name",
    "position",
    "checkpoint_code",
    "name",
    "address",
    "coordinates",
]


def _make_template(columns: list[str], rows: list[list[str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return buffer.getvalue()


ROUTE_CSV_TEMPLATE = _make_template(
    ROUTE_CSV_COLUMNS,
    [
        [
            "may-2026-10km",
            "2026",
            "Майская прогулка — 10 км",
            "10.0",
            "Основной маршрут",
            "true",
        ],
        [
            "may-2026-5km",
            "2026",
            "Майская прогулка — 5 км",
            "5.0",
            "Короткий маршрут",
            "true",
        ],
    ],
)

CHECKPOINT_CSV_TEMPLATE = _make_template(
    CHECKPOINT_CSV_COLUMNS,
    [
        [
            "may-2026-10km",
            "2026",
            "Майская прогулка — 10 км",
            "1",
            "start",
            "Старт",
            "Москва, проспект Мира, 1",
            "55.7500,37.6100",
        ],
        [
            "may-2026-10km",
            "2026",
            "Майская прогулка — 10 км",
            "2",
            "finish",
            "Финиш",
            "Москва, парк Сокольники",
            "55.7900,37.6700",
        ],
        [
            "may-2026-5km",
            "2026",
            "Майская прогулка — 5 км",
            "1",
            "start",
            "Старт",
            "Москва, проспект Мира, 1",
            "55.7500,37.6100",
        ],
        [
            "may-2026-5km",
            "2026",
            "Майская прогулка — 5 км",
            "2",
            "finish",
            "Финиш",
            "Москва, парк Сокольники",
            "55.7900,37.6700",
        ],
    ],
)


def read_csv_rows(content: bytes) -> list[tuple[int, dict[str, str]]]:
    """Разобрать CSV в список (номер строки, нормализованная строка)."""

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=400, detail="CSV-файл должен быть в кодировке UTF-8"
        )

    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="CSV-файл пуст")

    header_line = lines[0]
    delimiter = max(
        [",", ";", "\t"],
        key=lambda candidate: header_line.count(candidate),
    )
    if header_line.count(delimiter) == 0:
        delimiter = ","

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="В CSV-файле нет заголовка")

    reader.fieldnames = [
        (field or "").strip().lower() for field in reader.fieldnames
    ]
    rows: list[tuple[int, dict[str, str]]] = []
    for row_number, raw_row in enumerate(reader, start=2):
        row = {
            key: (value or "").strip()
            for key, value in raw_row.items()
            if key is not None
        }
        if not any(row.values()):
            continue
        rows.append((row_number, row))
    if not rows:
        raise HTTPException(
            status_code=400, detail="CSV-файл не содержит строк с данными"
        )
    return rows


def _value(row: dict[str, str], *names: str) -> str:
    for name in names:
        value = row.get(name, "").strip()
        if value:
            return value
    return ""


def _parse_bool(value: str, default: bool = True) -> bool:
    if not value:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on", "да"}:
        return True
    if normalized in {"0", "false", "no", "n", "off", "нет"}:
        return False
    raise ValueError(f"Некорректное значение is_active: {value!r}")


def _parse_float(value: str, field: str) -> float:
    try:
        return float(value.replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"Некорректное число в поле {field}: {value!r}")


def _parse_int(value: str, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Некорректное целое в поле {field}: {value!r}")


class RouteCsvImportService:
    @staticmethod
    def template() -> str:
        return ROUTE_CSV_TEMPLATE

    @staticmethod
    async def _find_by_year_name(
        db: AsyncSession, year: int, name: str
    ) -> list[Route]:
        result = await db.execute(select(Route).where(Route.year == year))
        target = name.strip().casefold()
        return [
            route
            for route in result.scalars().all()
            if route.name.strip().casefold() == target
        ]

    @staticmethod
    async def import_csv(
        db: AsyncSession, content: bytes
    ) -> RouteCsvImportResponse:
        rows = read_csv_rows(content)
        created = 0
        updated = 0
        skipped = 0
        errors: list[CsvImportError] = []
        seen_codes: set[str] = set()

        for row_number, row in rows:
            try:
                code = _value(row, "code", "route_code")
                year_raw = _value(row, "year", "route_year")
                name = _value(row, "name", "route_name")
                distance_raw = _value(row, "distance", "distance_km")
                if not year_raw:
                    raise ValueError("Не указан год маршрута (year)")
                if not name:
                    raise ValueError("Не указано название маршрута (name)")
                if not distance_raw:
                    raise ValueError("Не указана дистанция (distance)")
                year = _parse_int(year_raw, "year")
                distance = _parse_float(distance_raw, "distance")
                if distance < 0:
                    raise ValueError("Дистанция не может быть отрицательной")
                description = row.get("description") or None
                is_active = _parse_bool(
                    _value(row, "is_active", "active"), True
                )

                if code:
                    if code in seen_codes:
                        raise ValueError(f"Дубликат code маршрута в файле: {code}")
                    seen_codes.add(code)

                route: Route | None = None
                if code:
                    route = (
                        await db.execute(select(Route).where(Route.code == code))
                    ).scalar_one_or_none()

                if route is None:
                    matches = await RouteCsvImportService._find_by_year_name(
                        db, year, name
                    )
                    if len(matches) > 1:
                        raise ValueError(
                            "Неоднозначный маршрут: найдено несколько маршрутов "
                            f"с year={year} и name={name!r}; укажите уникальный code"
                        )
                    if len(matches) == 1:
                        matched = matches[0]
                        if code and matched.code and matched.code != code:
                            raise ValueError(
                                f"Маршрут {year}/{name!r} уже имеет code={matched.code!r}"
                            )
                        route = matched

                if route is None:
                    route = Route(
                        year=year,
                        name=name,
                        distance=distance,
                        description=description,
                        is_active=is_active,
                        code=code or None,
                    )
                    db.add(route)
                    await db.flush()
                    created += 1
                    continue

                changed = False
                new_values = {
                    "year": year,
                    "name": name,
                    "distance": distance,
                    "description": description,
                    "is_active": is_active,
                }
                for field, value in new_values.items():
                    if getattr(route, field) != value:
                        setattr(route, field, value)
                        changed = True
                if code and route.code != code:
                    route.code = code
                    changed = True
                if changed:
                    updated += 1
                else:
                    skipped += 1
            except ValueError as exc:
                errors.append(CsvImportError(row=row_number, error=str(exc)))
            except Exception as exc:  # pragma: no cover - защита импорта
                errors.append(
                    CsvImportError(row=row_number, error=f"Ошибка импорта: {exc}")
                )

        await db.commit()
        return RouteCsvImportResponse(
            created=created,
            updated=updated,
            skipped=skipped,
            errors=errors,
        )


class CheckpointCsvImportService:
    @staticmethod
    def template() -> str:
        return CHECKPOINT_CSV_TEMPLATE

    @staticmethod
    async def _resolve_route(
        db: AsyncSession, row: dict[str, str]
    ) -> Route:
        route_code = _value(row, "route_code", "route")
        route_year_raw = _value(row, "route_year", "year")
        route_name = _value(row, "route_name")

        route: Route | None = None
        if route_code:
            route = (
                await db.execute(select(Route).where(Route.code == route_code))
            ).scalar_one_or_none()
            if route is None:
                raise ValueError(f"Маршрут с code={route_code!r} не найден")
            if route_year_raw and route.year != _parse_int(
                route_year_raw, "route_year"
            ):
                raise ValueError(
                    f"route_code={route_code!r} не соответствует route_year"
                )
            if (
                route_name
                and route.name.strip().casefold() != route_name.strip().casefold()
            ):
                raise ValueError(
                    f"route_code={route_code!r} не соответствует route_name"
                )
            return route

        if not route_year_raw or not route_name:
            raise ValueError(
                "Укажите route_code или пару route_year + route_name"
            )
        year = _parse_int(route_year_raw, "route_year")
        result = await db.execute(select(Route).where(Route.year == year))
        target = route_name.strip().casefold()
        matches = [
            candidate
            for candidate in result.scalars().all()
            if candidate.name.strip().casefold() == target
        ]
        if not matches:
            raise ValueError(
                f"Маршрут year={year}, name={route_name!r} не найден; "
                "сначала загрузите маршруты"
            )
        if len(matches) > 1:
            raise ValueError(
                f"Неоднозначный маршрут year={year}, name={route_name!r}: "
                "найдено несколько записей"
            )
        return matches[0]

    @staticmethod
    async def import_csv(
        db: AsyncSession, content: bytes
    ) -> CheckpointCsvImportResponse:
        rows = read_csv_rows(content)
        created = 0
        updated = 0
        linked = 0
        skipped = 0
        errors: list[CsvImportError] = []
        checkpoints_by_code: dict[str, Checkpoint] = {}
        checkpoint_data_by_code: dict[str, tuple[str, str, str]] = {}

        for row_number, row in rows:
            try:
                route = await CheckpointCsvImportService._resolve_route(db, row)

                position_raw = _value(row, "position", "order")
                if not position_raw:
                    raise ValueError("Не указана позиция КП (position)")
                position = _parse_int(position_raw, "position")
                if position <= 0:
                    raise ValueError("Позиция КП должна быть больше нуля")

                checkpoint_code = _value(row, "checkpoint_code", "code")
                if not checkpoint_code:
                    raise ValueError("Не указан checkpoint_code")
                name = _value(row, "name", "checkpoint_name")
                address = _value(row, "address")
                coordinates = _value(row, "coordinates", "coords")
                if not name or not address or not coordinates:
                    raise ValueError(
                        "Для КП обязательны поля name, address и coordinates"
                    )

                data_tuple = (name, address, coordinates)
                previous_data = checkpoint_data_by_code.get(checkpoint_code)
                if previous_data is not None and previous_data != data_tuple:
                    raise ValueError(
                        f"Конфликт данных для checkpoint_code={checkpoint_code!r}"
                    )
                checkpoint_data_by_code[checkpoint_code] = data_tuple

                checkpoint = checkpoints_by_code.get(checkpoint_code)
                if checkpoint is None:
                    checkpoint = (
                        await db.execute(
                            select(Checkpoint).where(
                                Checkpoint.code == checkpoint_code
                            )
                        )
                    ).scalar_one_or_none()

                link = None
                if checkpoint is not None:
                    link = (
                        await db.execute(
                            select(CheckpointPositions).where(
                                CheckpointPositions.route_id == route.id,
                                CheckpointPositions.checkpoint_id
                                == checkpoint.id,
                            )
                        )
                    ).scalar_one_or_none()

                position_changes = link is None or link.position != position
                if position_changes:
                    conflict_query = select(CheckpointPositions.id).where(
                        CheckpointPositions.route_id == route.id,
                        CheckpointPositions.position == position,
                    )
                    if checkpoint is not None:
                        conflict_query = conflict_query.where(
                            CheckpointPositions.checkpoint_id != checkpoint.id
                        )
                    conflict = (
                        await db.execute(conflict_query)
                    ).scalar_one_or_none()
                    if conflict is not None:
                        raise ValueError(
                            f"Позиция {position} уже занята другим КП "
                            f"на маршруте {route.id}"
                        )

                if checkpoint is None:
                    checkpoint = Checkpoint(
                        route_id=route.id,
                        code=checkpoint_code,
                        barcode=(
                            _value(row, "barcode")
                            or generate_checkpoint_barcode()
                        ),
                        name=name,
                        address=address,
                        coordinates=coordinates,
                    )
                    db.add(checkpoint)
                    await db.flush()
                    checkpoints_by_code[checkpoint_code] = checkpoint
                    created += 1
                else:
                    checkpoints_by_code[checkpoint_code] = checkpoint
                    changed = False
                    if checkpoint.name != name:
                        checkpoint.name = name
                        changed = True
                    if checkpoint.address != address:
                        checkpoint.address = address
                        changed = True
                    if checkpoint.coordinates != coordinates:
                        checkpoint.coordinates = coordinates
                        changed = True
                    if checkpoint.code != checkpoint_code:
                        checkpoint.code = checkpoint_code
                        changed = True
                    if changed:
                        updated += 1

                if link is not None:
                    if link.position == position:
                        skipped += 1
                        continue
                    link.position = position
                    await db.flush()
                    updated += 1
                    continue

                db.add(
                    CheckpointPositions(
                        checkpoint_id=checkpoint.id,
                        route_id=route.id,
                        position=position,
                    )
                )
                await db.flush()
                linked += 1
            except ValueError as exc:
                errors.append(CsvImportError(row=row_number, error=str(exc)))
            except Exception as exc:  # pragma: no cover - защита импорта
                errors.append(
                    CsvImportError(row=row_number, error=f"Ошибка импорта: {exc}")
                )

        await db.commit()
        return CheckpointCsvImportResponse(
            created=created,
            updated=updated,
            linked=linked,
            skipped=skipped,
            errors=[error.model_dump() for error in errors],
        )
