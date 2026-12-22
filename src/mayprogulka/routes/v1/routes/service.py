from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from fastapi import HTTPException, UploadFile
import os
import uuid
from datetime import datetime
from typing import Optional

from mayprogulka.database.models import Checkpoint, CheckpointPositions, Route
from mayprogulka.models.routes import RouteMediaResponse


class RouteService:
    @staticmethod
    async def get_all_routes(db: AsyncSession) -> list[Route]:
        """Получить список всех маршрутов."""
        result = await db.execute(
            select(Route).order_by(Route.year.desc(), Route.name)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_route_by_id(db: AsyncSession, route_id: int) -> Route:
        """Получить маршрут по ID."""
        result = await db.execute(select(Route).where(Route.id == route_id))
        route = result.scalar_one_or_none()
        if not route:
            raise HTTPException(status_code=404, detail="Маршрут не найден")
        return route

    @staticmethod
    async def create_route(
        db: AsyncSession,
        year: int,
        name: str,
        distance: float,
        description: Optional[str] = None,
        is_active: bool = True,
        code: Optional[str] = None,
    ) -> Route:
        """Создать новый маршрут."""
        route = Route(
            year=year,
            name=name,
            distance=distance,
            description=description,
            is_active=is_active,
            code=code,
        )
        db.add(route)
        await db.commit()
        await db.refresh(route)
        return route

    @staticmethod
    async def update_route(
        db: AsyncSession,
        route_id: int,
        update_data: dict,
    ) -> Route:
        """Обновить данные маршрута."""
        route = await RouteService.get_route_by_id(db, route_id)
        
        for field, value in update_data.items():
            # description и URL-поля можно явно очистить, передав null.
            # Остальные поля не должны затираться значением None.
            if field in {
                "description",
                "map_url",
                "photo_url",
                "route_file_url",
            } or value is not None:
                setattr(route, field, value)
        
        await db.commit()
        await db.refresh(route)
        return route

    @staticmethod
    async def delete_route(db: AsyncSession, route_id: int) -> None:
        """Удалить маршрут.

        Если на маршруте уже есть участники, физическое удаление запрещено:
        возвращаем 409, чтобы клиент не считал операцию успешной. Для таких
        маршрутов остаётся архивация через PUT с ``is_active = false``.
        """
        route = await RouteService.get_route_by_id(db, route_id)
        
        # Проверяем, есть ли участники на этом маршруте
        from sqlalchemy import func
        from mayprogulka.database.models import Participant
        
        result = await db.execute(
            select(func.count(Participant.id)).where(Participant.route_id == route_id)
        )
        participants_count = result.scalar() or 0
        
        if participants_count > 0:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Маршрут используется: на нём зарегистрировано участников — "
                    f"{participants_count}. Удаление невозможно; переведите маршрут "
                    f"в архив (is_active=false)."
                ),
            )

        # Удаляем, если маршрут никем не используется.
        await db.delete(route)
        await db.commit()

    @staticmethod
    async def upload_map_file(
        db: AsyncSession,
        route_id: int,
        file: UploadFile,
    ) -> str:
        """Загрузить файл карты маршрута."""
        route = await RouteService.get_route_by_id(db, route_id)
        
        # Валидация типа файла
        allowed_types = ["image/jpeg", "image/png", "application/geo+json", "application/json"]
        if file.content_type not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail=f"Недопустимый тип файла. Разрешены: JPG, PNG, GeoJSON"
            )

        if file.filename is None:
            raise HTTPException(
                status_code=400,
                detail=f"Отсутствует имя файла!"
            )
        
        # Создаем директорию для файлов, если её нет
        upload_dir = "static/maps"
        os.makedirs(upload_dir, exist_ok=True)
        
        # Генерируем уникальное имя файла
        file_ext = os.path.splitext(file.filename)[1]
        unique_filename = f"route_{route_id}_{uuid.uuid4().hex[:8]}{file_ext}"
        file_path = os.path.join(upload_dir, unique_filename)
        
        # Сохраняем файл
        with open(file_path, "wb") as buffer:
            content = await file.read()
            buffer.write(content)
        
        # Формируем URL (в продакшене это будет полный URL к файлу)
        map_url = f"/static/maps/{unique_filename}"
        
        # Обновляем маршрут
        route.map_url = map_url
        await db.commit()
        
        return map_url

    @staticmethod
    async def upload_media(
        db: AsyncSession,
        route_id: int,
        photo: UploadFile | None = None,
        route_file: UploadFile | None = None,
    ) -> RouteMediaResponse:
        """Сохранить фотографию маршрута и исходный файл маршрута."""
        route = await RouteService.get_route_by_id(db, route_id)
        if photo is None and route_file is None:
            raise HTTPException(
                status_code=400,
                detail="Нужно прикрепить фото маршрута или исходный файл маршрута",
            )

        upload_dir = os.path.join("static", "routes", str(route_id))
        os.makedirs(upload_dir, exist_ok=True)

        photo_types = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }
        file_extensions = {
            ".gpx",
            ".kml",
            ".geojson",
            ".json",
            ".csv",
            ".txt",
        }

        if photo is not None:
            if photo.content_type not in photo_types:
                raise HTTPException(
                    status_code=400,
                    detail="Фото маршрута должно быть JPG, PNG, WEBP или GIF",
                )
            photo_ext = photo_types[photo.content_type]
            photo_name = f"photo_{uuid.uuid4().hex[:8]}{photo_ext}"
            photo_path = os.path.join(upload_dir, photo_name)
            with open(photo_path, "wb") as buffer:
                buffer.write(await photo.read())
            route.photo_url = f"/static/routes/{route_id}/{photo_name}"
            # Совместимость с существующим полем карты маршрута.
            route.map_url = route.photo_url

        if route_file is not None:
            if not route_file.filename:
                raise HTTPException(status_code=400, detail="Отсутствует имя файла")
            file_ext = os.path.splitext(route_file.filename)[1].lower()
            if file_ext not in file_extensions:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Исходный файл маршрута должен быть одним из форматов: "
                        "GPX, KML, GeoJSON, JSON, CSV, TXT"
                    ),
                )
            file_name = f"route_{uuid.uuid4().hex[:8]}{file_ext}"
            file_path = os.path.join(upload_dir, file_name)
            with open(file_path, "wb") as buffer:
                buffer.write(await route_file.read())
            route.route_file_url = f"/static/routes/{route_id}/{file_name}"

        await db.commit()
        await db.refresh(route)
        return RouteMediaResponse(
            route_id=route.id,
            photo_url=route.photo_url,
            route_file_url=route.route_file_url,
            map_url=route.map_url,
        )

    @staticmethod
    async def build_geojson(db: AsyncSession, route_id: int) -> dict:
        """Экспорт маршрута и его КП в стандартный GeoJSON (RFC 7946)."""

        route = await RouteService.get_route_by_id(db, route_id)
        result = await db.execute(
            select(Checkpoint, CheckpointPositions.position)
            .join(
                CheckpointPositions,
                CheckpointPositions.checkpoint_id == Checkpoint.id,
            )
            .where(CheckpointPositions.route_id == route.id)
            .order_by(CheckpointPositions.position)
        )
        features: list[dict] = []
        line_coordinates: list[list[float]] = []
        for checkpoint, position in result.all():
            try:
                lat_raw, lon_raw = checkpoint.coordinates.split(",", 1)
                lat = float(lat_raw.strip())
                lon = float(lon_raw.strip())
            except (ValueError, AttributeError):
                continue
            coordinates = [lon, lat]
            line_coordinates.append(coordinates)
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": coordinates,
                    },
                    "properties": {
                        "id": checkpoint.id,
                        "code": checkpoint.code,
                        "barcode": checkpoint.barcode,
                        "name": checkpoint.name,
                        "address": checkpoint.address,
                        "position": position,
                    },
                }
            )
        if len(line_coordinates) >= 2:
            features.insert(
                0,
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": line_coordinates,
                    },
                    "properties": {
                        "route_id": route.id,
                        "code": route.code,
                        "name": route.name,
                        "year": route.year,
                        "distance": route.distance,
                    },
                },
            )
        return {
            "type": "FeatureCollection",
            "properties": {
                "route_id": route.id,
                "code": route.code,
                "name": route.name,
                "year": route.year,
                "distance": route.distance,
                "description": route.description,
                "photo_url": route.photo_url or route.map_url,
                "route_file_url": route.route_file_url,
            },
            "features": features,
        }