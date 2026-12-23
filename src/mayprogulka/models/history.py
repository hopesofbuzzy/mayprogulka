from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class ParticipationHistoryItem(BaseModel):
    """Одна запись истории участия в Майской прогулке.

    Запись описывает участника (человека), а не аккаунт: личность
    передаётся полями surname/name/middle_name/date_of_birth.
    participant_id и form_id заполняются только для финишей текущего
    года (source="current").
    """

    id: Optional[int] = None
    year: int
    route_id: Optional[int] = None
    route_name: str
    distance: Optional[float] = None
    source: str
    finished_at: Optional[datetime] = None
    participant_id: Optional[int] = None
    form_id: Optional[str] = None
    surname: Optional[str] = None
    name: Optional[str] = None
    middle_name: Optional[str] = None
    date_of_birth: Optional[date] = None


class ParticipationHistoryResponse(BaseModel):
    history: list[ParticipationHistoryItem]
    total: int = 0
    limit: int = 50
    offset: int = 0


class ParticipationHistoryImportRecord(BaseModel):
    """Запись об участии из старого сервиса (до 2026 года).

    Запись описывает участника, а не аккаунт: обязательны ФИО, а для
    последующей привязки к кабинету нужен хотя бы один дискриминатор —
    email, телефон или дата рождения. Идентификаторы старого сервиса
    (user_id, external_id) не хранятся: пользователь и участник это
    разные множества, а повторный импорт дедуплицируется по тождеству
    личности (ФИО + дата рождения), году и названию маршрута.
    """

    surname: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    middle_name: Optional[str] = None
    date_of_birth: Optional[date] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    year: int = Field(..., ge=1900, le=2025)
    route_name: str = Field(..., min_length=1)
    distance: Optional[float] = None
    finished_at: Optional[datetime] = None

    @model_validator(mode="after")
    def require_person_matcher(self) -> "ParticipationHistoryImportRecord":
        if not self.email and not self.phone_number and self.date_of_birth is None:
            raise ValueError(
                "Нужен хотя бы один дискриминатор участника: "
                "email, phone_number или date_of_birth"
            )
        return self


class ParticipationHistoryImportRequest(BaseModel):
    records: list[ParticipationHistoryImportRecord]


class ParticipationHistoryImportResponse(BaseModel):
    created: int = 0
    skipped: int = 0
    errors: list[str] = []
