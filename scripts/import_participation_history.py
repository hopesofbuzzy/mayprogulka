"""Импорт истории участия прошлых лет (до 2026 года) из старого сервиса.

Поддерживаются JSON (список записей или {"records": [...]}) и CSV с колонками:
surname, name, middle_name, date_of_birth, email, phone_number, year,
route_name, distance, finished_at.

Записи описывают участника (ФИО + дискриминатор: email, телефон или дата
рождения), а не аккаунт. Идентификаторы старого сервиса (user_id,
external_id) не хранятся: повторный импорт дедуплицируется по тождеству
личности (ФИО + дата рождения), году и названию маршрута.

Пример:
    uv run scripts/import_participation_history.py old_history.json
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
from pathlib import Path

from pydantic import TypeAdapter

from mayprogulka.database.database import AsyncSessionLocal, create_db
from mayprogulka.models.history import ParticipationHistoryImportRecord
from mayprogulka.routes.v1.history.service import ParticipationHistoryService

RECORDS_ADAPTER = TypeAdapter(list[ParticipationHistoryImportRecord])


def load_records(path: Path) -> list[ParticipationHistoryImportRecord]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".csv":
        reader = csv.DictReader(io.StringIO(text))
        raw = [
            {key: (value if value != "" else None) for key, value in row.items()}
            for row in reader
        ]
    else:
        parsed = json.loads(text)
        raw = parsed.get("records", []) if isinstance(parsed, dict) else parsed
    return RECORDS_ADAPTER.validate_python(raw)


async def run(path: Path) -> int:
    records = load_records(path)
    await create_db()
    async with AsyncSessionLocal() as db:
        result = await ParticipationHistoryService.import_records(db, records)

    print(
        f"Импорт истории завершён: создано={result.created}, "
        f"пропущено={result.skipped}, ошибок={len(result.errors)}"
    )
    for error in result.errors:
        print(f"  ERROR: {error}")
    return 0 if not result.errors else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="Путь к JSON/CSV файлу")
    parser.add_argument("--file", dest="file_option", help="Путь к JSON/CSV файлу")
    args = parser.parse_args()
    file_path = args.file_option or args.file
    if not file_path:
        parser.error("Укажите путь к файлу импорта")
    return asyncio.run(run(Path(file_path)))


if __name__ == "__main__":
    raise SystemExit(main())
