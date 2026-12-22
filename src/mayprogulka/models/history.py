from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class ParticipationHistoryItem(BaseModel):
    """Одна запись истории участия в Майской прогулке."""

    id: Optional[int] = None
    year: int
    route_id: Optional[int] = None
    route_name: str
    distance: Optional[float] = None
    source: str
    finished_at: Optional[datetime] = None
    participant_id: Optional[int] = None
    form_id: Optional[str] = None
    external_id: Optional[str] = None


class ParticipationHistoryResponse(BaseModel):
    history: list[ParticipationHistoryItem]
    total: int = 0
    limit: int = 50
    offset: int = 0


class ParticipationHistoryImportRecord(BaseModel):
    """Запись из старого сервиса для импорта истории (до 2026 года)."""

    user_id: Optional[int] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    year: int = Field(..., ge=1900, le=2025)
    route_name: str = Field(..., min_length=1)
    distance: Optional[float] = None
    finished_at: Optional[datetime] = None
    external_id: Optional[str] = None

    @model_validator(mode="after")
    def require_owner_identifier(self) -> "ParticipationHistoryImportRecord":
        if self.user_id is None and not self.email and not self.phone_number:
            raise ValueError(
                "Нужно указать user_id, email или phone_number для привязки истории"
            )
        return self


class ParticipationHistoryImportRequest(BaseModel):
    records: list[ParticipationHistoryImportRecord]


class ParticipationHistoryImportResponse(BaseModel):
    created: int = 0
    skipped: int = 0
    errors: list[str] = []
