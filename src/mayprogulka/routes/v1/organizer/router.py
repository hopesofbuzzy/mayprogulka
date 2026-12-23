from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from mayprogulka.database.database import get_db
from mayprogulka.database.models import User
from mayprogulka.models.checkpoints import CheckpointCsvImportResponse
from mayprogulka.models.marker import (
    MarkerAssignmentUpdate,
    MarkerAssignmentsResponse,
    MarkerListResponse,
)
from mayprogulka.models.organizer import (
    CheckpointAssignRequest,
    CheckpointAssignmentResponse,
    EventStatsResponse,
    OrganizerParticipantListResponse,
)
from mayprogulka.models.routes import (
    RouteCsvImportResponse,
    RouteMediaResponse,
)
from mayprogulka.routes.v1.auth.service import require_organizer
from mayprogulka.routes.v1.marker.service import MarkerService
from mayprogulka.routes.v1.routes.service import RouteService
from .csv_service import (
    CheckpointCsvImportService,
    RouteCsvImportService,
)
from .service import OrganizerService

router = APIRouter(prefix="/organizer", tags=["organizer"])


# ==================== CSV-ИМПОРТ МАРШРУТОВ И КП ====================

@router.get(
    "/routes/csv-template",
    response_class=Response,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
@router.get(
    "/routes/template",
    response_class=Response,
    include_in_schema=False,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def get_routes_csv_template(
    current_user: User = Depends(require_organizer),
):
    """Шаблон CSV для загрузки маршрутов."""
    return Response(
        content=RouteCsvImportService.template(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="routes_template.csv"'
        },
    )


@router.post(
    "/routes/import-csv",
    response_model=RouteCsvImportResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
@router.post(
    "/routes/upload-csv",
    response_model=RouteCsvImportResponse,
    include_in_schema=False,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def import_routes_csv(
    file: UploadFile = File(...),
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Загрузить маршруты из CSV-файла (отдельная загрузка)."""
    content = await file.read()
    if not content.strip():
        raise HTTPException(status_code=400, detail="CSV-файл пуст")
    return await RouteCsvImportService.import_csv(db, content)


@router.get(
    "/checkpoints/csv-template",
    response_class=Response,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
@router.get(
    "/checkpoints/template",
    response_class=Response,
    include_in_schema=False,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def get_checkpoints_csv_template(
    current_user: User = Depends(require_organizer),
):
    """Шаблон CSV для загрузки контрольных пунктов и их привязки к маршрутам."""
    return Response(
        content=CheckpointCsvImportService.template(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="checkpoints_template.csv"'
        },
    )


@router.post(
    "/checkpoints/import-csv",
    response_model=CheckpointCsvImportResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
@router.post(
    "/checkpoints/upload-csv",
    response_model=CheckpointCsvImportResponse,
    include_in_schema=False,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def import_checkpoints_csv(
    file: UploadFile = File(...),
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Загрузить контрольные пункты из CSV-файла (отдельная загрузка).

    Привязка к маршрутам многие-ко-многим: один checkpoint_code может
    встречаться в строках разных маршрутов и переиспользует один КП.
    """
    content = await file.read()
    if not content.strip():
        raise HTTPException(status_code=400, detail="CSV-файл пуст")
    return await CheckpointCsvImportService.import_csv(db, content)


@router.post(
    "/routes/{route_id}/media",
    response_model=RouteMediaResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def upload_route_media(
    route_id: int,
    photo: UploadFile | None = File(default=None),
    route_file: UploadFile | None = File(default=None),
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Загрузить фото маршрута и/или исходный файл маршрута для участников."""
    return await RouteService.upload_media(
        db, route_id, photo=photo, route_file=route_file
    )


@router.get(
    "/stats",
    response_model=EventStatsResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def get_event_stats(
    route_id: int | None = None,
    year: int | None = None,
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """
    Статистика мероприятия: зарегистрированы, оплатили, стартовали,
    финишировали, находятся на маршруте. Плюс разбивка по маршрутам и КП.
    """
    return await OrganizerService.get_stats(db, route_id=route_id, year=year)


@router.get(
    "/participants",
    response_model=OrganizerParticipantListResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def list_participants(
    route_id: int | None = None,
    payment_status: str | None = Query(default=None, pattern="^(paid|unpaid)$"),
    has_started: bool | None = None,
    has_finished: bool | None = None,
    is_stub: bool | None = None,
    search: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Список участников с фильтрами — для организатора мероприятия.

    ``is_stub=true`` — заглушки, созданные сканом карт без анкеты.
    """
    return await OrganizerService.list_participants(
        db=db,
        route_id=route_id,
        payment_status=payment_status,
        has_started=has_started,
        has_finished=has_finished,
        is_stub=is_stub,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/markers",
    response_model=MarkerListResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def list_markers(
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Пользователи с ролью marker и количество назначенных им КП."""
    return await MarkerService.list_markers(db)


@router.get(
    "/markers/{marker_id}/assignments",
    response_model=MarkerAssignmentsResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def get_marker_assignments(
    marker_id: int,
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Какие КП назначены конкретному маркеру."""
    return await MarkerService.get_assignments(db, marker_id)


@router.put(
    "/markers/{marker_id}/assignments",
    response_model=MarkerAssignmentsResponse,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def replace_marker_assignments(
    marker_id: int,
    data: MarkerAssignmentUpdate,
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """
    Полностью заменить набор КП, назначенных маркеру.

    Организатор может назначить маркеру только существующие КП.
    Пользователь должен уже иметь роль marker.
    """
    return await MarkerService.replace_assignments(
        db,
        marker_id=marker_id,
        checkpoint_ids=data.checkpoint_ids,
    )


@router.post(
    "/checkpoints/{checkpoint_id}/assign",
    response_model=CheckpointAssignmentResponse,
    status_code=201,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def assign_checkpoint(
    checkpoint_id: int,
    data: CheckpointAssignRequest,
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Назначить маркера на КП: 201 / 404 / 422 / 409."""
    return await OrganizerService.assign_checkpoint(
        db,
        checkpoint_id=checkpoint_id,
        user_id=data.user_id,
    )


@router.delete(
    "/checkpoints/{checkpoint_id}/assign/{user_id}",
    status_code=204,
    openapi_extra={"x-roles": ["organizer", "admin"]},
)
async def unassign_checkpoint(
    checkpoint_id: int,
    user_id: int,
    current_user: User = Depends(require_organizer),
    db: AsyncSession = Depends(get_db),
):
    """Снять назначение: 204 / 404."""
    await OrganizerService.unassign_checkpoint(
        db,
        checkpoint_id=checkpoint_id,
        user_id=user_id,
    )
    return None
