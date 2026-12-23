
from pathlib import Path

from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy import select, text
from sqlalchemy.orm import DeclarativeBase

from .enums import ALL_ROLES, Role


# Путь к файлу базы данных.
DB_PATH = Path(__file__).resolve().parent / "database.db"

# Подключение к SQLite.
DATABASE_URL = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "admin"
ADMIN_EMAIL = "admin@example.com"

# Движок для работы с базой данных.
engine = create_async_engine(
    DATABASE_URL,
    echo=True,
)


# Фабрика асинхронных сессий.
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# Базовый класс для всех моделей.
class Base(DeclarativeBase):
    pass


# DDL пересоздания participation_history без user_id. SQLite не умеет
# DROP COLUMN для колонки, участвующей во внешнем ключе
# (user_id REFERENCES users(id)), поэтому таблица пересоздаётся
# классической процедурой из документации SQLite.
PARTICIPATION_HISTORY_COPY_COLUMNS = (
    "id",
    "participant_id",
    "year",
    "route_id",
    "route_name",
    "distance",
    "source",
    "surname",
    "name",
    "middle_name",
    "date_of_birth",
    "email",
    "phone_number",
    "finished_at",
    "created_at",
)

PARTICIPATION_HISTORY_NEW_DDL = """
CREATE TABLE participation_history_new (
    id INTEGER NOT NULL PRIMARY KEY,
    participant_id INTEGER REFERENCES participants (id),
    year INTEGER NOT NULL,
    route_id INTEGER REFERENCES routes (id),
    route_name VARCHAR NOT NULL,
    distance FLOAT,
    source VARCHAR NOT NULL DEFAULT 'current',
    surname VARCHAR,
    name VARCHAR,
    middle_name VARCHAR,
    date_of_birth DATE,
    email VARCHAR,
    phone_number VARCHAR,
    finished_at DATETIME,
    created_at DATETIME NOT NULL
)
"""


async def migrate_participation_history(connection) -> None:
    """Мягкая миграция participation_history: person-centric схема.

    * добавляет колонки данных личности (surname/name/middle_name/date_of_birth);
    * заполняет личность из participants для записей, созданных по участию;
    * удаляет user_id — история описывает участника, а не аккаунт
      (пользователь и участник это разные множества; принадлежность записи
      кабинету вычисляется при чтении по совпадению личности и контактов);
    * пересоздаёт индексы таблицы.

    Идемпотентна: безопасно вызывается при каждом старте приложения.
    """
    info = await connection.execute(
        text("PRAGMA table_info(participation_history)")
    )
    existing = {row[1] for row in info.fetchall()}
    if not existing:
        return

    # 1. Новые колонки данных личности.
    person_columns = {
        "surname": "TEXT",
        "name": "TEXT",
        "middle_name": "TEXT",
        "date_of_birth": "DATE",
    }
    for column, definition in person_columns.items():
        if column not in existing:
            await connection.execute(
                text(
                    f"ALTER TABLE participation_history ADD COLUMN "
                    f"{column} {definition}"
                )
            )

    # 2. Записи, созданные по участию, получают данные личности из
    # participants (исторические строки могли не иметь ФИО).
    await connection.execute(
        text(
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
        )
    )

    # 3. Удаление user_id: пересоздание таблицы. DROP COLUMN невозможен,
    # пока колонка участвует во внешнем ключе (user_id REFERENCES users).
    info = await connection.execute(
        text("PRAGMA table_info(participation_history)")
    )
    existing = {row[1] for row in info.fetchall()}
    if "user_id" in existing:
        await connection.execute(
            text("DROP INDEX IF EXISTS ix_participation_history_user_id")
        )
        await connection.execute(
            text("DROP INDEX IF EXISTS ix_participation_history_user_year")
        )
        await connection.execute(text(PARTICIPATION_HISTORY_NEW_DDL))
        copy_columns = [
            column
            for column in PARTICIPATION_HISTORY_COPY_COLUMNS
            if column in existing
        ]
        joined = ", ".join(copy_columns)
        await connection.execute(
            text(
                f"INSERT INTO participation_history_new ({joined}) "
                f"SELECT {joined} FROM participation_history"
            )
        )
        await connection.execute(text("DROP TABLE participation_history"))
        await connection.execute(
            text(
                "ALTER TABLE participation_history_new "
                "RENAME TO participation_history"
            )
        )
        print("OK: participation_history.user_id удалён (таблица пересоздана)")

    # 4. Индексы (пересоздаются всегда — идемпотентно).
    await connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_participation_history_year "
            "ON participation_history(year)"
        )
    )
    await connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_participation_history_participant_id "
            "ON participation_history(participant_id)"
        )
    )
    await connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_participation_history_person_year "
            "ON participation_history(surname, name, year)"
        )
    )


# Создание таблиц.
async def create_db():
    # Импортируем модели, чтобы SQLAlchemy узнал о таблицах.
    import mayprogulka.database.models  # noqa: F401

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        # Мягкая миграция новых колонок для уже существующих SQLite-баз.
        soft_columns = {
            "routes": {
                "code": "TEXT",
                "photo_url": "TEXT",
                "route_file_url": "TEXT",
            },
            "checkpoints": {
                "code": "TEXT",
            },
            "participants": {
                # Заглушки для сканов карт без анкеты (см. ScanService).
                "is_stub": "BOOLEAN NOT NULL DEFAULT 0",
            },
        }
        for table, columns in soft_columns.items():
            info = await connection.execute(text(f"PRAGMA table_info({table})"))
            existing = {row[1] for row in info.fetchall()}
            for column, definition in columns.items():
                if column not in existing:
                    await connection.execute(
                        text(
                            f"ALTER TABLE {table} ADD COLUMN "
                            f"{column} {definition}"
                        )
                    )
        await connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_routes_code "
                "ON routes(code) WHERE code IS NOT NULL"
            )
        )
        await connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_checkpoints_code "
                "ON checkpoints(code) WHERE code IS NOT NULL"
            )
        )
        # Мягкая миграция истории участия: отказ от user_id. История
        # person-centric — описывает участника, а не аккаунт (пользователь
        # и участник это разные множества); принадлежность записи кабинету
        # вычисляется при чтении по совпадению личности и контактов.
        await migrate_participation_history(connection)
        # Мягкая миграция: раньше новым пользователям выдавалась роль
        # "participant". Теперь participant — это запись в таблице
        # participants, а базовая роль аккаунта называется "user".
        allowed = ", ".join(f"'{role}'" for role in ALL_ROLES)
        await connection.execute(
            text(
                f"UPDATE users SET role = :user_role "
                f"WHERE role IS NULL OR role NOT IN ({allowed})"
            ),
            {"user_role": Role.USER.value},
        )


# Получение сессии для работы с БД.
async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


# Закрытие движка после завершения работы приложения.
async def close_db():
    await engine.dispose()

# Создание учётной записи админа
async def create_default_admin():
    """Создание администратора по умолчанию, если его нет."""
    from mayprogulka.database.models import User
    from mayprogulka.routes.v1.auth.service import get_password_hash

    async with AsyncSessionLocal() as session:
        # Проверяем, есть ли уже админ
        result = await session.execute(
            select(User).where(User.username == ADMIN_USERNAME)
        )
        existing_admin = result.scalar_one_or_none()
        
        if existing_admin:
            print(f"OK: админ '{ADMIN_USERNAME}' уже существует")
            return
        
        # Создаем админа
        admin = User(
            username=ADMIN_USERNAME,
            email=ADMIN_EMAIL,
            hashed_password=get_password_hash(ADMIN_PASSWORD),
            role=Role.ADMIN.value,
            is_active=True,
        )
        session.add(admin)
        await session.commit()
        await session.refresh(admin)
        
        print(f"OK: создан админ по умолчанию: {ADMIN_USERNAME} / {ADMIN_PASSWORD}")