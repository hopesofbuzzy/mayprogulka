from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from mayprogulka.database.database import get_db
from mayprogulka.database.models import User
from mayprogulka.routes.v1.auth.service import require_admin
from mayprogulka.models.routes import (
    RouteCreateRequest,
    RouteUpdateRequest,
    RouteResponse,
    RouteListResponse,
    MapUploadResponse,
)
from .service import RouteService

router = APIRouter(tags=["routes"])


# ==================== ПУБЛИЧНЫЕ ЭНДПОИНТЫ ====================

@router.get(
    "/routes",
    response_model=RouteListResponse,
    openapi_extra={"x-roles": ["public"]},
)
async def get_routes(response: Response, db: AsyncSession = Depends(get_db)):
    """Получить список всех доступных маршрутов."""
    # Каталог используется для селектов на вкладках «Статистика» и
    # «Участники»: после изменения маршрутов клиент должен получать свежие
    # данные, а не ответ из кэша браузера.
    response.headers["Cache-Control"] = "no-store"
    routes = await RouteService.get_all_routes(db)
    return RouteListResponse(routes=[
            RouteResponse.model_validate(route, from_attributes=True)
            for route in routes
        ])

# ==================== АДМИНСКИЕ ЭНДПОИНТЫ ====================

@router.post(
    "/admin/routes",
    response_model=RouteResponse,
    status_code=201,
    tags=["admin"],
    openapi_extra={"x-roles": ["admin"]},
)
async def create_route(
    data: RouteCreateRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Создать новый маршрут (только для админов)."""
    route = await RouteService.create_route(
        db=db,
        year=data.year,
        name=data.name,
        distance=data.distance,
        description=data.description,
        is_active=data.is_active,
        code=data.code,
    )
    return route


@router.put(
    "/admin/routes/{route_id}",
    response_model=RouteResponse,
    tags=["admin"],
    openapi_extra={"x-roles": ["admin"]},
)
async def update_route(
    route_id: int,
    data: RouteUpdateRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Обновить данные маршрута (только для админов)."""
    update_data = data.model_dump(exclude_unset=True)
    route = await RouteService.update_route(db, route_id, update_data)
    return route


@router.delete(
    "/admin/routes/{route_id}",
    status_code=204,
    tags=["admin"],
    openapi_extra={"x-roles": ["admin"]},
)
async def delete_route(
    route_id: int,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Удалить маршрут (только для админов).

    Если на маршруте есть участники, возвращается 409: такие маршруты
    архивируются через PUT (``is_active = false``), а не удаляются.
    """
    await RouteService.delete_route(db, route_id)
    return None


@router.get(
    "/routes/{route_id}/geojson",
    openapi_extra={"x-roles": ["public"]},
)
async def get_route_geojson(
    route_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Маршрут и его контрольные пункты в стандартном формате GeoJSON."""
    return await RouteService.build_geojson(db, route_id)


@router.post(
    "/routes/{route_id}/map",
    response_model=MapUploadResponse,
    openapi_extra={"x-roles": ["admin"]},
)
async def upload_route_map(
    route_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Загрузить файл карты маршрута (только администратор)."""
    map_url = await RouteService.upload_map_file(db, route_id, file)
    return MapUploadResponse(map_url=map_url)