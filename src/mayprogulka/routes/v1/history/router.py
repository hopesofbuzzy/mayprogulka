import csv
import io
import json

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from mayprogulka.database.database import get_db
from mayprogulka.database.models import User
from mayprogulka.models.history import (
    ParticipationHistoryImportRecord,
    ParticipationHistoryImportRequest,
    ParticipationHistoryImportResponse,
)
from mayprogulka.routes.v1.auth.service import require_admin
from .service import ParticipationHistoryService

router = APIRouter(prefix="/admin", tags=["admin"])

_RECORDS_ADAPTER = TypeAdapter(list[ParticipationHistoryImportRecord])


def _normalize_records(
    data: ParticipationHistoryImportRequest | list[ParticipationHistoryImportRecord],
) -> list[ParticipationHistoryImportRecord]:
    if isinstance(data, ParticipationHistoryImportRequest):
        return data.records
    return data


@router.post(
    "/participation-history/import",
    response_model=ParticipationHistoryImportResponse,
    openapi_extra={"x-roles": ["admin"]},
)
@router.post(
    "/history/import",
    response_model=ParticipationHistoryImportResponse,
    include_in_schema=False,
    openapi_extra={"x-roles": ["admin"]},
)
async def import_participation_history(
    data: ParticipationHistoryImportRequest | list[ParticipationHistoryImportRecord],
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Импорт истории участия прошлых лет (до 2026 года) из старого сервиса."""
    return await ParticipationHistoryService.import_records(
        db, _normalize_records(data)
    )


@router.post(
    "/participation-history/import-file",
    response_model=ParticipationHistoryImportResponse,
    openapi_extra={"x-roles": ["admin"]},
)
async def import_participation_history_file(
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Импорт истории из JSON- или CSV-файла старого сервиса."""
    content = await file.read()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=400, detail="Файл должен быть в кодировке UTF-8"
        )

    filename = (file.filename or "").lower()
    try:
        if filename.endswith(".csv") or (
            not filename.endswith(".json") and "," in text.splitlines()[0]
        ):
            reader = csv.DictReader(io.StringIO(text))
            raw_records = [
                {key: (value if value != "" else None) for key, value in row.items()}
                for row in reader
            ]
        else:
            parsed = json.loads(text)
            raw_records = (
                parsed.get("records", []) if isinstance(parsed, dict) else parsed
            )
        records = _RECORDS_ADAPTER.validate_python(raw_records)
    except (json.JSONDecodeError, ValidationError, IndexError, KeyError) as exc:
        raise HTTPException(
            status_code=422, detail=f"Некорректный файл импорта: {exc}"
        )

    return await ParticipationHistoryService.import_records(db, records)
