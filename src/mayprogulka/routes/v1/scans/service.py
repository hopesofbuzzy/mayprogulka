from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, func
from fastapi import HTTPException
from datetime import date, datetime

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
from mayprogulka.utils.form_id import generate_stub_form_id


class ScanService:

    @staticmethod
    async def _find_or_create_participant_by_barcode(
        db: AsyncSession,
        barcode: str,
        checkpoint: Checkpoint,
        started_at: datetime | None = None,
    ) -> tuple[Map, Participant]:
        """Найти участника по barcode карты или создать заглушку.

        Карты выдаются с запасом и могут попасть к человеку, чья
        бумажная анкета ещё не внесена в БД. Чтобы отметка на КП не
        терялась, для скана непривязанной карты создаётся
        участник-заглушка (``is_stub=True``) на маршруте КП, и карта
        привязывается к ней. Позже наборщик сопоставляет карту с
        настоящей анкетой (TypistService.match_map_to_participant) —
        заглушка сливается с реальным участником.

        ``started_at`` — время скана с устройства: заглушка считается
        стартовавшей с момента первого наблюдения на маршруте.
        """
        result = await db.execute(
            select(Map, Participant)
            .join(Participant, Map.participant_id == Participant.id)
            .where(Map.barcode == barcode)
        )
        row = result.one_or_none()
        if row:
            return row

        # Карта не привязана. Если её вообще нет — прежняя ошибка 404.
        map_result = await db.execute(
            select(Map).where(Map.barcode == barcode)
        )
        map_obj = map_result.scalar_one_or_none()
        if not map_obj:
            raise HTTPException(
                status_code=404,
                detail=f"Карта с barcode '{barcode}' не найдена или не привязана"
            )

        # КП должен принадлежать маршруту, иначе заглушку не на чем
        # создавать (проверка до записи в БД — откат всё равно произошёл
        # бы при отсутствии позиции, но без неё ошибка понятнее).
        position = await ScanService._get_position(
            db, checkpoint.id, checkpoint.route_id
        )
        if position is None:
            raise HTTPException(
                status_code=400,
                detail="КП не входит в маршрут участника",
            )

        participant = await ScanService._create_stub_participant(
            db, map_obj, checkpoint, started_at
        )
        return map_obj, participant

    @staticmethod
    async def _create_stub_participant(
        db: AsyncSession,
        map_obj: Map,
        checkpoint: Checkpoint,
        started_at: datetime | None = None,
    ) -> Participant:
        """Создать участника-заглушку и привязать к нему карту.

        Заглушка не содержит персональных данных: ФИО и контакты пустые,
        дата рождения — placeholder 1900-01-01, пол "unknown". Личность
        заполняется при сопоставлении карты с бумажной анкетой.

        Заглушка сразу считается стартовавшей: она заводится только
        фактическим сканом на маршруте, значит человек с картой уже вышел
        на маршрут — тот же смысл, что у отметки регистратора при выдаче
        карты. Статистика "стартовали"/"на маршруте" корректна независимо
        от того, на каком КП участник замечен первым.
        """
        stub = Participant(
            route_id=checkpoint.route_id,
            form_id=generate_stub_form_id(),
            surname="",
            name="",
            middle_name=None,
            date_of_birth=date(1900, 1, 1),
            gender="unknown",
            phone_number="",
            email="",
            payment_status="unpaid",
            is_stub=True,
            has_started=True,
            started_at=started_at or datetime.utcnow(),
        )
        db.add(stub)
        await db.flush()  # нужен id заглушки для привязки карты
        map_obj.participant_id = stub.id
        return stub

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
            # Финиширование — это запись об участии в истории. У заглушки
            # личности ещё нет (ФИО появятся при сопоставлении с анкетой),
            # поэтому запись истории создаётся позже — в момент слияния
            # заглушки с реальным участником.
            if not participant.is_stub:
                await ParticipationHistoryService.record_finish(
                    db, participant, now
                )

    @staticmethod
    async def recalculate_participant_status(
        db: AsyncSession,
        participant: Participant,
    ) -> None:
        """Пересчитать статусы участника по всем его отметкам.

        Используется при слиянии заглушки с реальным участником: отметки
        заглушки переносятся, и статусы старта/финиша должны учесть
        перенесённые отметки. Пересчёт аддитивный: ранее установленные
        флаги и времена (например, отметка старта регистратором без
        скана стартового КП) не сбрасываются — данные скана только
        дополняют их. Для финишировавшего участника создаётся запись
        истории (идемпотентно).
        """
        start_position, finish_position = await ScanService._get_route_bounds(
            db, participant.route_id
        )
        rows = (
            await db.execute(
                select(CheckpointPositions.position, CheckpointPass.passed_at)
                .join(
                    CheckpointPass,
                    CheckpointPass.checkpoint_id == CheckpointPositions.checkpoint_id,
                )
                .where(
                    and_(
                        CheckpointPositions.route_id == participant.route_id,
                        CheckpointPass.participant_id == participant.id,
                    )
                )
            )
        ).all()

        start_times = [t for pos, t in rows if pos == start_position]
        finish_times = [t for pos, t in rows if pos == finish_position]

        if start_times:
            participant.has_started = True
            if participant.started_at is None:
                participant.started_at = min(start_times)
        if finish_times:
            participant.has_finished = True
            if participant.finished_at is None:
                participant.finished_at = max(finish_times)

        if participant.has_finished and not participant.is_stub:
            await ParticipationHistoryService.record_finish(
                db, participant, participant.finished_at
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
        
        # 2. Ищем участника по barcode; для карты без анкеты создаётся
        #    заглушка (отметка не теряется до внесения анкеты).
        map_obj, participant = await ScanService._find_or_create_participant_by_barcode(
            db, barcode, checkpoint, started_at=scanned_at
        )
        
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
                participant_name=ScanService._display_name(participant),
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
        
        message = "Прохождение успешно записано"
        if participant.is_stub:
            message = (
                "Отметка записана для карты без анкеты (заглушка); "
                "участник появится после внесения анкеты"
            )
        return ScanResponse(
            status="success",
            barcode=barcode,
            participant_name=ScanService._display_name(participant),
            checkpoint_name=checkpoint.name,
            passed_at=passed_at,
            message=message,
        )
    
    @staticmethod
    def _display_name(participant: Participant) -> str | None:
        """Имя участника для ответа маркеру; у заглушки личности нет."""
        if participant.is_stub:
            return None
        return f"{participant.name} {participant.surname}"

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
                # Ищем участника (для карты без анкеты создаётся заглушка)
                map_obj, participant = (
                    await ScanService._find_or_create_participant_by_barcode(
                        db, scan_item.barcode, checkpoint,
                        started_at=scan_item.timestamp,
                    )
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