from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, func
from fastapi import HTTPException
from datetime import datetime

from mayprogulka.database.models import (
    Map,
    Participant,
    Checkpoint,
    CheckpointPass,
    CheckpointPositions,
    Route,
    User,
)
from mayprogulka.models.scans import (
    ScanResponse,
    BatchScanRequest,
    BatchScanResponse,
    BatchScanError,
    BatchScanItem,
    SelfScanResponse,
)
from mayprogulka.routes.v1.marker.service import MarkerService
from mayprogulka.routes.v1.history.service import ParticipationHistoryService


class ScanService:

    @staticmethod
    async def _find_participant_by_barcode(
        db: AsyncSession,
        barcode: str
    ) -> tuple[Map, Participant]:
        """
        Поиск участника по barcode карты.
        Возвращает (Map, Participant) или выбрасывает 404.
        """
        result = await db.execute(
            select(Map, Participant)
            .join(Participant, Map.participant_id == Participant.id)
            .where(Map.barcode == barcode)
        )
        row = result.one_or_none()
        
        if not row:
            raise HTTPException(
                status_code=404,
                detail=f"Карта с barcode '{barcode}' не найдена или не привязана"
            )
        
        return row

    @staticmethod
    async def _is_already_passed(
        db: AsyncSession,
        participant_id: int,
        checkpoint_id: int,
    ) -> bool:
        """
        Проверка, что participant ещё не сканировался на этом КП
        """
        result = await db.execute(
            select(CheckpointPass.id)
            .where(
                and_(
                    CheckpointPass.participant_id == participant_id,
                    CheckpointPass.checkpoint_id == checkpoint_id
                )
            )
        )
        already_passed = result.scalar_one_or_none()
        return already_passed is not None # КП уже пройден!
    
    @staticmethod
    async def _get_position(
        db: AsyncSession,
        checkpoint_id: int,
        route_id: int,
    ) -> int | None:
        """Позиция КП на маршруте; None — КП не входит в маршрут."""
        result = await db.execute(
            select(CheckpointPositions.position).where(
                and_(
                    CheckpointPositions.checkpoint_id == checkpoint_id,
                    CheckpointPositions.route_id == route_id,
                )
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def _get_route_bounds(
        db: AsyncSession,
        route_id: int,
    ) -> tuple[int | None, int | None]:
        """Минимальная и максимальная позиция КП на маршруте (старт и финиш)."""
        result = await db.execute(
            select(
                func.min(CheckpointPositions.position),
                func.max(CheckpointPositions.position),
            ).where(CheckpointPositions.route_id == route_id)
        )
        return result.one()

    @staticmethod
    async def _update_participant_status(
        db: AsyncSession,
        participant: Participant,
        position: int,
    ) -> None:
        """Обновление статусов и времени первого старта/финиша.

        Старт — минимальная позиция КП на маршруте участника,
        финиш — максимальная.
        """
        now = datetime.utcnow()
        start_position, finish_position = await ScanService._get_route_bounds(
            db, participant.route_id
        )
        if position == start_position and not participant.has_started:
            participant.has_started = True
            participant.started_at = now
        if position == finish_position and not participant.has_finished:
            participant.has_finished = True
            participant.finished_at = now
            # Финиширование — это запись об участии в истории.
            await ParticipationHistoryService.record_finish(
                db, participant, now
            )
    
    @staticmethod
    async def scan_single(
        db: AsyncSession,
        barcode: str,
        checkpoint_id: int,
        scanned_at: datetime | None = None,
        actor: User | None = None,
    ) -> ScanResponse:
        """
        Одиночное сканирование на КП.
        Возвращает информацию о прохождении или ошибку.
        """
        # 1. Проверяем существование КП
        result = await db.execute(
            select(Checkpoint).where(Checkpoint.id == checkpoint_id)
        )
        checkpoint = result.scalar_one_or_none()
        if not checkpoint:
            raise HTTPException(status_code=404, detail="КП не найден")

        # 1.1. Маркер может сканировать только назначенные ему КП.
        if actor is not None:
            await MarkerService.ensure_checkpoint_access(db, actor, checkpoint_id)
        
        # 2. Ищем участника по barcode
        map_obj, participant = await ScanService._find_participant_by_barcode(db, barcode)
        
        # 2.1. КП должен входить в маршрут участника.
        position = await ScanService._get_position(db, checkpoint_id, participant.route_id)
        if position is None:
            raise HTTPException(
                status_code=400,
                detail="КП не входит в маршрут участника",
            )
        
        # 2.1. КП должен входить в маршрут участника.
        # 3. Проверяем, не пройден ли чекпоинт уже
        if await ScanService._is_already_passed(db, participant.id, checkpoint_id):
            return ScanResponse(
                status="already_passed",
                barcode=barcode,
                participant_name=f"{participant.name} {participant.surname}",
                checkpoint_name=checkpoint.name,
                message="Участник уже прошёл чекпоинт",
            )
        
        # 4. Создаём запись о прохождении
        passed_at = scanned_at or datetime.utcnow()
        checkpoint_pass = CheckpointPass(
            checkpoint_id=checkpoint_id,
            participant_id=participant.id,
            passed_at=passed_at,
        )
        db.add(checkpoint_pass)
        
        # 5. Обновляем статусы участника
        await ScanService._update_participant_status(db, participant, position)
        
        await db.commit()
        
        return ScanResponse(
            status="success",
            barcode=barcode,
            participant_name=f"{participant.name} {participant.surname}",
            checkpoint_name=checkpoint.name,
            passed_at=passed_at,
            message="Прохождение успешно записано",
        )
    
    @staticmethod
    async def scan_batch(
        db: AsyncSession,
        data: BatchScanRequest,
        actor: User | None = None,
    ) -> BatchScanResponse:
        """
        Пакетное сканирование. Обрабатывает массив barcode'ов одной транзакцией.
        Критически важен для скорости на КП!
        """
        processed = 0
        already_passed = 0
        errors = []
        
        # Проверяем существование КП один раз
        result = await db.execute(
            select(Checkpoint).where(Checkpoint.id == data.checkpoint_id)
        )
        checkpoint = result.scalar_one_or_none()
        if not checkpoint:
            raise HTTPException(status_code=404, detail="КП не найден")

        # Маркер может сканировать только назначенные ему КП.
        if actor is not None:
            await MarkerService.ensure_checkpoint_access(db, actor, data.checkpoint_id)
        
        # Обрабатываем каждый barcode
        for scan_item in data.scans:
            try:
                # Ищем участника
                map_obj, participant = await ScanService._find_participant_by_barcode(
                    db, scan_item.barcode
                )
                
                # КП должен входить в маршрут участника
                position = await ScanService._get_position(
                    db, data.checkpoint_id, participant.route_id
                )
                if position is None:
                    errors.append(BatchScanError(
                        barcode=scan_item.barcode,
                        error="КП не входит в маршрут участника",
                    ))
                    continue
                
                # Проверяем, что КП не пройден
                if await ScanService._is_already_passed(
                    db, participant.id, data.checkpoint_id
                ):
                    already_passed += 1
                    continue
                
                # Создаём запись
                passed_at = scan_item.timestamp or datetime.utcnow()
                checkpoint_pass = CheckpointPass(
                    checkpoint_id=data.checkpoint_id,
                    participant_id=participant.id,
                    passed_at=passed_at,
                )
                db.add(checkpoint_pass)
                
                # Обновляем статусы
                await ScanService._update_participant_status(
                    db, participant, position
                )
                
                processed += 1
                
            except HTTPException as e:
                errors.append(BatchScanError(
                    barcode=scan_item.barcode,
                    error=str(e.detail),
                ))
            except Exception as e:
                errors.append(BatchScanError(
                    barcode=scan_item.barcode,
                    error=f"Неизвестная ошибка: {str(e)}",
                ))
        
        # Один коммит на весь батч
        await db.commit()
        
        return BatchScanResponse(
            processed=processed,
            already_passed=already_passed,
            errors=errors,
        )
    
    @staticmethod
    async def scan_self(
        db: AsyncSession,
        participant_id: int,
        checkpoint_id: int,
    ) -> SelfScanResponse:
        """
        Самостоятельная отметка участника по QR-коду КП.
        Участник авторизован, checkpoint_id берётся из QR.
        """
        # 1. Проверяем КП
        result = await db.execute(
            select(Checkpoint).where(Checkpoint.id == checkpoint_id)
        )
        checkpoint = result.scalar_one_or_none()
        if not checkpoint:
            raise HTTPException(status_code=404, detail="КП не найден")
        
        # 2. Проверяем, что участник зарегистрирован на маршрут этого КП
        result = await db.execute(
            select(Participant).where(Participant.id == participant_id)
        )
        participant = result.scalar_one_or_none()
        if not participant:
            raise HTTPException(status_code=404, detail="Участник не найден")
        
        # КП должен входить в маршрут участника (связь через CheckpointPositions).
        position = await ScanService._get_position(db, checkpoint_id, participant.route_id)
        if position is None:
            raise HTTPException(
                status_code=400,
                detail="Участник не зарегистрирован на маршрут этого КП"
            )
        
        # 3. Проверяем, нужный ли это чекпоинт для участника
        if await ScanService._is_already_passed(db, participant_id, checkpoint_id):
            return SelfScanResponse(
                status="already_passed",
                checkpoint_name=checkpoint.name,
                message="Участник уже прошёл этот КП!",
            )
        
        # 4. Создаём запись
        checkpoint_pass = CheckpointPass(
            checkpoint_id=checkpoint_id,
            participant_id=participant_id,
            passed_at=datetime.utcnow(),
        )
        db.add(checkpoint_pass)
        
        # 5. Обновляем статусы
        await ScanService._update_participant_status(db, participant, position)
        
        await db.commit()
        
        return SelfScanResponse(
            status="success",
            checkpoint_name=checkpoint.name,
            passed_at=checkpoint_pass.passed_at,
            message="Прохождение успешно записано",
        )
    
    @staticmethod
    async def scan_from_file(
        db: AsyncSession,
        checkpoint_id: int,
        barcodes: list[str],
        actor: User | None = None,
    ) -> dict:
        """
        Обработка файла со списком штрих-кодов (офлайн-синхронизация).
        Логика идентична batch, но входные данные проще.
        """
        batch_data = BatchScanRequest(
            checkpoint_id=checkpoint_id,
            scans=[BatchScanItem(barcode=b) for b in barcodes],
        )
        result = await ScanService.scan_batch(db, batch_data, actor=actor)
        return {
            "processed": result.processed,
            "already_passed": result.already_passed,
            "errors": [e.model_dump() for e in result.errors],
        }