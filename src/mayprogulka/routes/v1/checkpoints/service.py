from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, and_
from fastapi import HTTPException

from mayprogulka.database.models import (
    Checkpoint,
    CheckpointPass,
    CheckpointPositions,
    MarkerAssignment,
    Route,
)
from mayprogulka.models.checkpoints import (
    CheckpointCreateRequest,
    CheckpointUpdateRequest,
    CheckpointResponse,
    BatchCheckpointCreateRequest,
)
from mayprogulka.utils.checkpoint_barcode import generate_checkpoint_barcode


class CheckpointService:
    
    @staticmethod
    async def get_by_route(db: AsyncSession, route_id: int) -> list[CheckpointResponse]:
        """Получить все КП маршрута, отсортированные по порядку прохождения."""
        result = await db.execute(
            select(Checkpoint, CheckpointPositions.position)
            .join(
                CheckpointPositions,
                and_(
                    CheckpointPositions.checkpoint_id == Checkpoint.id,
                    CheckpointPositions.route_id == route_id,
                ),
            )
            .order_by(CheckpointPositions.position)
        )
        return [
            CheckpointResponse(
                id=cp.id,
                barcode=cp.barcode,
                route_id=route_id,
                name=cp.name,
                address=cp.address,
                coordinates=cp.coordinates,
                position=position,
                code=cp.code,
            )
            for cp, position in result.all()
        ]
    
    @staticmethod
    async def create(
        db: AsyncSession, 
        data: CheckpointCreateRequest
    ) -> CheckpointResponse:
        """Создать один контрольный пункт."""
        cp_fields = data.model_dump(exclude={"position"})
        checkpoint = Checkpoint(**cp_fields, barcode=generate_checkpoint_barcode())
        db.add(checkpoint)
        await db.flush()

        # Инкрементное добавление номера позиции
        result = await db.execute(
            select(func.max(CheckpointPositions.position))
            .where(CheckpointPositions.route_id == data.route_id)
        )
        max_position = result.scalar_one_or_none()

        if max_position is None:
            max_position = 0

        position: int = max_position + 1

        db.add(
            CheckpointPositions(
                checkpoint_id=checkpoint.id,
                route_id=data.route_id,
                position=position,
            )
        )
        await db.commit()
        await db.refresh(checkpoint)
        return CheckpointResponse(
            id=checkpoint.id,
            barcode=checkpoint.barcode,
            route_id=checkpoint.route_id,
            name=checkpoint.name,
            address=checkpoint.address,
            coordinates=checkpoint.coordinates,
            position=position,
            code=checkpoint.code,
        )
    
    @staticmethod
    async def update(
        db: AsyncSession,
        checkpoint_id: int,
        data: CheckpointUpdateRequest
    ) -> CheckpointResponse:
        """Обновить данные контрольного пункта.

        Помимо текстовых полей можно изменить маршрут КП (``route_id``) и его
        позицию на маршруте (``position``). При переносе на другой маршрут
        старая связь ``CheckpointPositions`` удаляется, а КП получает новую
        позицию (указанную явно или следующую свободную в конце маршрута).
        """
        result = await db.execute(
            select(Checkpoint).where(Checkpoint.id == checkpoint_id)
        )
        checkpoint = result.scalar_one_or_none()
        
        if not checkpoint:
            raise HTTPException(status_code=404, detail="КП не найден")
        
        update_data = data.model_dump(exclude_unset=True)
        requested_route_id = update_data.pop("route_id", None)
        requested_position = update_data.pop("position", None)
        old_route_id = checkpoint.route_id

        target_route_id = old_route_id
        if requested_route_id is not None and requested_route_id != old_route_id:
            route_exists = await db.execute(
                select(Route.id).where(Route.id == requested_route_id)
            )
            if route_exists.scalar_one_or_none() is None:
                raise HTTPException(status_code=404, detail="Маршрут не найден")
            target_route_id = requested_route_id

        # Обновляем только переданные текстовые поля.
        for field, value in update_data.items():
            if value is not None:
                setattr(checkpoint, field, value)

        # Все связи КП с маршрутами. В норме одна, но старые данные могли
        # оставить лишние строки после прежних переносов.
        links_result = await db.execute(
            select(CheckpointPositions).where(
                CheckpointPositions.checkpoint_id == checkpoint.id
            )
        )
        links = list(links_result.scalars().all())
        current_link = next(
            (link for link in links if link.route_id == old_route_id),
            None,
        )

        if (
            requested_position is None
            and current_link is not None
            and target_route_id == old_route_id
        ):
            # Маршрут не меняется и позиция не передана — сохраняем текущую.
            position = current_link.position
        else:
            if requested_position is None:
                # Перенос без явной позиции: в конец выбранного маршрута.
                max_result = await db.execute(
                    select(func.max(CheckpointPositions.position)).where(
                        CheckpointPositions.route_id == target_route_id,
                        CheckpointPositions.checkpoint_id != checkpoint.id,
                    )
                )
                max_position = max_result.scalar_one_or_none() or 0
                position = max_position + 1
            else:
                position = requested_position

            conflict_result = await db.execute(
                select(CheckpointPositions.id).where(
                    CheckpointPositions.route_id == target_route_id,
                    CheckpointPositions.position == position,
                    CheckpointPositions.checkpoint_id != checkpoint.id,
                )
            )
            if conflict_result.scalar_one_or_none() is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Позиция {position} уже занята на выбранном маршруте"
                    ),
                )

        # Убираем устаревшие связи, оставляя одну актуальную.
        for link in links:
            if link is not current_link:
                await db.delete(link)

        if current_link is None:
            current_link = CheckpointPositions(
                checkpoint_id=checkpoint.id,
                route_id=target_route_id,
                position=position,
            )
            db.add(current_link)
        else:
            current_link.route_id = target_route_id
            current_link.position = position

        checkpoint.route_id = target_route_id

        await db.commit()
        await db.refresh(checkpoint)
        await db.refresh(current_link)
        return CheckpointResponse(
            id=checkpoint.id,
            barcode=checkpoint.barcode,
            route_id=checkpoint.route_id,
            name=checkpoint.name,
            address=checkpoint.address,
            coordinates=checkpoint.coordinates,
            position=current_link.position,
            code=checkpoint.code,
        )
    
    @staticmethod
    async def delete(db: AsyncSession, checkpoint_id: int) -> None:
        """
        Удалить КП. 
        Запрещено, если по этому КП уже есть отметки участников.
        """
        result = await db.execute(
            select(Checkpoint).where(Checkpoint.id == checkpoint_id)
        )
        checkpoint = result.scalar_one_or_none()
        
        if not checkpoint:
            raise HTTPException(status_code=404, detail="КП не найден")
        
        # Проверяем, есть ли уже прохождения через этот КП
        passes_count_result = await db.execute(
            select(func.count(CheckpointPass.id))
            .where(CheckpointPass.checkpoint_id == checkpoint_id)
        )
        passes_count = passes_count_result.scalar() or 0

        if passes_count > 0:
            raise HTTPException(
                status_code=403,
                detail="Нельзя удалить КП, по которому уже есть отметки участников"
            )

        # Снимаем назначения маркерам, чтобы не оставлять висячие записи.
        await db.execute(
            delete(MarkerAssignment).where(
                MarkerAssignment.checkpoint_id == checkpoint_id
            )
        )
        await db.delete(checkpoint)
        await db.commit()
    
    @staticmethod
    async def create_batch(
        db: AsyncSession,
        data: BatchCheckpointCreateRequest
    ) -> dict:
        """
        Массовое создание КП для маршрута.
        Обрабатывает частичные ошибки: валидные КП создаются, невалидные попадают в errors.
        """
        created_count = 0
        errors = []
        valid_checkpoints = []
        positions = []

        # Инкрементное добавление номера позиции
        result = await db.execute(
            select(func.max(CheckpointPositions.position))
            .where(CheckpointPositions.route_id == data.route_id)
        )
        max_position = result.scalar_one_or_none()

        if max_position is None:
            max_position = 0
        position = max_position + 1
        
        for idx, cp_data in enumerate(data.checkpoints):
            try:
                # route_id берётся из data.route_id, position — в таблицу связей.
                cp_dict = cp_data.model_dump(exclude={'route_id', 'position'})
                checkpoint = Checkpoint(route_id=data.route_id, barcode=generate_checkpoint_barcode(), **cp_dict)
                valid_checkpoints.append(checkpoint)
                positions.append((checkpoint, position))
                position += 1
            except Exception as e:
                errors.append({"index": idx, "error": f"Ошибка валидации: {str(e)}"})

        if valid_checkpoints:
            db.add_all(valid_checkpoints)
            try:
                await db.flush()
                db.add_all(
                    CheckpointPositions(
                        checkpoint_id=checkpoint.id,
                        route_id=data.route_id,
                        position=position,
                    )
                    for checkpoint, position in positions
                )
                await db.commit()
                created_count = len(valid_checkpoints)
            except Exception as e:
                await db.rollback()
                errors.append({"index": -1, "error": f"Ошибка базы данных: {str(e)}"})
                created_count = 0
        
        return {"created_count": created_count, "errors": errors}