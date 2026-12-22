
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