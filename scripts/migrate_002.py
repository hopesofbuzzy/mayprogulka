"""Идемпотентная миграция 002: история участия становится person-centric.

Что делает:
* добавляет participation_history.surname / name / middle_name / date_of_birth;
* заполняет данные личности для записей, созданных по участию
  (participant_id), из таблицы participants;
* удаляет индексы и колонку participation_history.user_id — история
  больше не ссылается на аккаунт: пользователь и участник это разные
  множества, принадлежность записи кабинету вычисляется при чтении;
* создаёт индексы ix_participation_history_year,
  uq_participation_history_participant_id, ix_participation_history_person_year;
* печатает предупреждение об импортированных записях без ФИО: без
  личности запись не привяжется к кабинету. Такие записи нужно удалить
  и переимпортировать историю по новым правилам (флаг --drop-orphans
  делает это автоматически).

Колонка user_id участвует во внешнем ключе, поэтому SQLite не может
выполнить DROP COLUMN напрямую — таблица пересоздаётся классической
процедурой из документации SQLite (DDL берётся из database.py, чтобы
скрипт и мягкая миграция при старте совпадали).

Запуск:
    uv run python scripts/migrate_002.py [путь_к_database.db] [--drop-orphans]
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from mayprogulka.database.database import (
    PARTICIPATION_HISTORY_COPY_COLUMNS,
    PARTICIPATION_HISTORY_NEW_DDL,
)

DEFAULT_DB = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mayprogulka"
    / "database"
    / "database.db"
)

# Индексы, ссылающиеся на user_id: удаляются до пересоздания таблицы.
USER_ID_INDEXES = (
    "ix_participation_history_user_id",
    "ix_participation_history_user_year",
)

PERSON_COLUMNS = {
    "surname": "TEXT",
    "name": "TEXT",
    "middle_name": "TEXT",
    "date_of_birth": "DATE",
}


def columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def add_column_if_missing(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    if column in columns(connection, table):
        return
    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    print(f"+ {table}.{column}")


def backfill_person_from_participants(
    connection: sqlite3.Connection,
) -> None:
    """Заполнить данные личности для записей, созданных по участию."""
    if "surname" not in columns(connection, "participation_history"):
        return
    updated = connection.execute(
        """
        UPDATE participation_history
        SET surname = (
                SELECT p.surname FROM participants p
                WHERE p.id = participation_history.participant_id
            ),
            name = (
                SELECT p.name FROM participants p
                WHERE p.id = participation_history.participant_id
            ),
            middle_name = (
                SELECT p.middle_name FROM participants p
                WHERE p.id = participation_history.participant_id
            ),
            date_of_birth = (
                SELECT p.date_of_birth FROM participants p
                WHERE p.id = participation_history.participant_id
            )
        WHERE participant_id IS NOT NULL AND surname IS NULL
        """
    ).rowcount
    if updated:
        print(f"~ данные личности перенесены из participants: {updated}")


def drop_user_id(connection: sqlite3.Connection) -> None:
    """Удалить user_id пересозданием таблицы.

    SQLite не может DROP COLUMN, пока колонка участвует во внешнем
    ключе (user_id REFERENCES users(id)), поэтому таблица создаётся
    заново без неё, данные переносятся, старая таблица удаляется.
    """
    table_columns = columns(connection, "participation_history")
    if "user_id" not in table_columns:
        print("OK: participation_history.user_id уже отсутствует")
        return

    for index_name in USER_ID_INDEXES:
        connection.execute(f"DROP INDEX IF EXISTS {index_name}")
        print(f"- индекс {index_name}")

    connection.execute(PARTICIPATION_HISTORY_NEW_DDL)
    copy_columns = [
        column
        for column in PARTICIPATION_HISTORY_COPY_COLUMNS
        if column in table_columns
    ]
    joined = ", ".join(copy_columns)
    connection.execute(
        f"INSERT INTO participation_history_new ({joined}) "
        f"SELECT {joined} FROM participation_history"
    )
    connection.execute("DROP TABLE participation_history")
    connection.execute(
        "ALTER TABLE participation_history_new RENAME TO participation_history"
    )
    print("- participation_history.user_id (таблица пересоздана)")

    violations = connection.execute(
        "PRAGMA foreign_key_check(participation_history)"
    ).fetchall()
    if violations:
        print(
            f"WARN: нарушение внешних ключей после пересоздания: {violations}",
            file=sys.stderr,
        )


def recreate_indexes(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE INDEX IF NOT EXISTS ix_participation_history_year "
        "ON participation_history(year)"
    )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS "
        "uq_participation_history_participant_id "
        "ON participation_history(participant_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS ix_participation_history_person_year "
        "ON participation_history(surname, name, year)"
    )
    print("OK: индексы participation_history пересозданы")


def handle_orphans(
    connection: sqlite3.Connection, drop_orphans: bool
) -> None:
    """Импортированные записи без ФИО не привяжутся к кабинету."""
    if "surname" not in columns(connection, "participation_history"):
        return
    orphans = connection.execute(
        "SELECT id, year, route_name, email, phone_number "
        "FROM participation_history "
        "WHERE source = 'import' AND surname IS NULL"
    ).fetchall()
    if not orphans:
        return
    print(
        f"WARN: найдено импортированных записей без ФИО: {len(orphans)}",
        file=sys.stderr,
    )
    for row in orphans[:10]:
        print(f"  id={row[0]} year={row[1]} route={row[2]!r}", file=sys.stderr)
    if drop_orphans:
        connection.execute(
            "DELETE FROM participation_history "
            "WHERE source = 'import' AND surname IS NULL"
        )
        print(f"~ удалено записей без ФИО: {len(orphans)}")
    else:
        print(
            "  Удалите их и переимпортируйте историю по новым правилам "
            "(scripts/import_participation_history.py), либо перезапустите "
            "миграцию с флагом --drop-orphans.",
            file=sys.stderr,
        )


def migrate(db_path: Path, drop_orphans: bool = False) -> int:
    if not db_path.exists():
        print(f"ERROR: база не найдена: {db_path}", file=sys.stderr)
        return 1

    connection = sqlite3.connect(db_path)
    try:
        with connection:
            for column, definition in PERSON_COLUMNS.items():
                add_column_if_missing(
                    connection, "participation_history", column, definition
                )

            backfill_person_from_participants(connection)
            drop_user_id(connection)
            recreate_indexes(connection)
            handle_orphans(connection, drop_orphans)

        print("OK: миграция 002 применена (идемпотентно)")
        return 0
    finally:
        connection.close()


def main() -> int:
    args = [arg for arg in sys.argv[1:] if arg != "--drop-orphans"]
    drop_orphans = "--drop-orphans" in sys.argv
    db_path = Path(args[0]) if args else DEFAULT_DB
    return migrate(db_path, drop_orphans)


if __name__ == "__main__":
    raise SystemExit(main())
