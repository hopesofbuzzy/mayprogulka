"""Генерация номера анкеты участника."""

from datetime import datetime
from uuid import uuid4


def generate_form_id(year: int | None = None) -> str:
    """Вернуть номер анкеты в формате ``P{год}-{8 hex}``.

    Пример: ``P2026-1a2b3c4d1a2b3c4d``. Номер уникален с практической точки
    зрения; окончательную уникальность обеспечивает индекс на
    ``participants.form_id``.
    """

    if year is None:
        year = datetime.now().year
    return f"P{year}-{uuid4().hex[:16]}"


def generate_stub_form_id(year: int | None = None) -> str:
    """Вернуть номер анкеты заглушки-участника в формате ``S{год}-{16 hex}``.

    Префикс ``S`` отличает заглушки (созданы автоматически при скане
    карты без анкеты) от номеров бумажных анкет ``P...``. Уникальность,
    как и для обычных номеров, обеспечивает индекс на
    ``participants.form_id``.
    """

    if year is None:
        year = datetime.now().year
    return f"S{year}-{uuid4().hex[:16]}"
