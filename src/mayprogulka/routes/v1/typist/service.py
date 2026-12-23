from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, func, select
from fastapi import HTTPException

from mayprogulka.database.models import (
    CheckpointPass,
    Participant,
    ParticipationHistory,
    Route,
    Map,
)
from mayprogulka.models.typist import (
    PaperFormRequest,
    PaperFormResponse,
    PaperFormUpdateRequest,
    MatchRequest,
    MatchResponse,
    UnlinkedMapResponse,
)
from mayprogulka.routes.v1.scans.service import ScanService
from mayprogulka.utils.form_id import generate_form_id


class TypistService:
    
    @staticmethod
    async def create_from_paper_form(
        db: AsyncSession,
        data: PaperFormRequest
    ) -> PaperFormResponse:
        """
        Создание участника с бумажной анкеты на старте.
        Участник сразу создаётся с payment_status="paid".

        Если передан barcode карты, привязанной к заглушке, отдельный
        участник не создаётся: данные анкеты вносятся прямо в заглушку
        (_fill_stub_participant) — она уже стартовала фактическим сканом.
        """
        if data.barcode is not None:
            return await TypistService._fill_stub_participant(db, data)

        # Проверяем, что маршрут существует и активен
        result = await db.execute(
            select(Route).where(Route.id == data.route_id)
        )
        route = result.scalar_one_or_none()
        
        if not route:
            raise HTTPException(status_code=404, detail="Маршрут не найден")
        
        if not route.is_active:
            raise HTTPException(status_code=400, detail="Маршрут не активен")
        
        # Генерируем уникальный form_id
        form_id = generate_form_id()
        
        # Создаём участника с оплаченным статусом.
        # Ввод анкеты не считается стартом: старт — выдача карты
        # регистратором или скан на КП.
        participant = Participant(
            user_id=None,  # Бумажная анкета может не иметь аккаунта
            route_id=data.route_id,
            form_id=form_id,
            surname=data.surname,
            name=data.name,
            middle_name=data.middle_name,
            date_of_birth=data.date_of_birth,
            gender=data.gender,
            phone_number=data.phone_number,
            email=data.email,
            payment_status="paid",  # Сразу оплачено!
            has_finished=False,
        )
        
        db.add(participant)
        await db.commit()
        await db.refresh(participant)
        
        return PaperFormResponse(
            participant_id=participant.id,
            form_id=form_id,
            payment_status="paid",
        )

    @staticmethod
    async def _fill_stub_participant(
        db: AsyncSession,
        data: PaperFormRequest,
    ) -> PaperFormResponse:
        """Заполнить заглушку данными бумажной анкеты.

        Штатный путь для участника, чья карта отсканирована до ввода
        анкеты: вместо создания второго участника и слияния через
        POST /typist/match данные вносятся прямо в заглушку. Отметки
        и карта остаются на месте ( participant_id не меняется), флаг
        is_stub снимается, placeholder-номер S-анкеты заменяется
        обычным анкетным номером. Старт и финиш заглушки сохраняются:
        она заводилась фактическим сканом на маршруте.
        """
        result = await db.execute(
            select(Map).where(Map.barcode == data.barcode)
        )
        map_obj = result.scalar_one_or_none()
        if map_obj is None:
            raise HTTPException(status_code=404, detail="Карта не найдена")

        if map_obj.participant_id is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Карта не привязана к заглушке: вносите анкету без "
                    "barcode и связывайте карту через POST /typist/match"
                ),
            )

        stub = (
            await db.execute(
                select(Participant).where(Participant.id == map_obj.participant_id)
            )
        ).scalar_one_or_none()
        if stub is None or not stub.is_stub:
            raise HTTPException(
                status_code=400,
                detail=f"Карта уже привязана к участнику с id {map_obj.participant_id}",
            )

        # Маршрут анкеты должен совпадать с маршрутом заглушки: заглушка
        # создана сканом на КП этого маршрута, её отметки привязаны к нему.
        if data.route_id != stub.route_id:
            stub_route = (
                await db.execute(select(Route).where(Route.id == stub.route_id))
            ).scalar_one()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Заглушка создана на маршруте «{stub_route.name}» "
                    f"(id={stub.route_id}); укажите его в route_id. Если "
                    "участник должен идти по другому маршруту — вносите "
                    "анкету без barcode и связывайте карту через "
                    "POST /typist/match"
                ),
            )

        # Личность появляется: анкетные данные вносятся в заглушку.
        stub.surname = data.surname
        stub.name = data.name
        stub.middle_name = data.middle_name
        stub.date_of_birth = data.date_of_birth
        stub.gender = data.gender
        stub.phone_number = data.phone_number
        stub.email = data.email
        stub.payment_status = "paid"
        stub.is_stub = False
        stub.form_id = generate_form_id()

        # Пересчёт нужен, чтобы финишировавшая до ввода анкеты заглушка
        # получила запись истории с настоящей личностью (при сканах
        # заглушки история не писалась).
        await ScanService.recalculate_participant_status(db, stub)

        await db.commit()
        await db.refresh(stub)

        return PaperFormResponse(
            participant_id=stub.id,
            form_id=stub.form_id,
            payment_status=stub.payment_status,
        )
    
    @staticmethod
    async def update_paper_form(
        db: AsyncSession,
        participant_id: int,
        data: PaperFormUpdateRequest,
    ) -> PaperFormResponse:
        """Правка бумажной анкеты. После старта — 409."""
        result = await db.execute(
            select(Participant).where(Participant.id == participant_id)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise HTTPException(status_code=404, detail="Участник не найден")

        if participant.has_started:
            raise HTTPException(
                status_code=409,
                detail="После старта анкету изменить нельзя",
            )

        update_data = data.model_dump(exclude_unset=True)
        if update_data.get("route_id") is not None:
            route = (
                await db.execute(
                    select(Route).where(Route.id == update_data["route_id"])
                )
            ).scalar_one_or_none()
            if route is None:
                raise HTTPException(status_code=404, detail="Маршрут не найден")

        for field, value in update_data.items():
            setattr(participant, field, value)

        await db.commit()
        await db.refresh(participant)

        return PaperFormResponse(
            participant_id=participant.id,
            form_id=participant.form_id,
            payment_status=participant.payment_status,
        )

    @staticmethod
    async def match_map_to_participant(
        db: AsyncSession,
        data: MatchRequest
    ) -> MatchResponse:
        """
        Сопоставление карты с участником по номеру анкеты (form_id).
        Это ключевая операция: связывает физическую карту (barcode) с участником.

        Если карта уже привязана к заглушке (участник, созданный при скане
        карты до внесения анкеты), заглушка сливается с реальным участником:
        отметки переносятся, карта перепривязывается, заглушка удаляется,
        статусы старта/финиша и запись истории пересчитываются.
        """
        # 1. Ищем карту по barcode
        result = await db.execute(
            select(Map).where(Map.barcode == data.barcode)
        )
        map_obj = result.scalar_one_or_none()
        
        if not map_obj:
            raise HTTPException(status_code=404, detail="Карта не найдена")
        
        # 2. Ищем участника по номеру анкеты (form_id)
        result = await db.execute(
            select(Participant).where(Participant.form_id == data.form_id)
        )
        participant = result.scalar_one_or_none()
        
        if not participant:
            raise HTTPException(
                status_code=404,
                detail=f"Участник с номером анкеты '{data.form_id}' не найден"
            )

        # 3. Если карта привязана — обычному участнику она не выдаётся,
        #    а заглушка сливается с участником анкеты.
        if map_obj.participant_id is not None:
            stub_result = await db.execute(
                select(Participant).where(Participant.id == map_obj.participant_id)
            )
            stub = stub_result.scalar_one_or_none()
            if stub is None or not stub.is_stub:
                raise HTTPException(
                    status_code=400,
                    detail=f"Карта уже привязана к участнику с id {map_obj.participant_id}"
                )
            return await TypistService._merge_stub_into_participant(
                db, map_obj, stub, participant
            )

        # 4. Проверяем, что у участника ещё нет карты
        #    (uq_maps_participant_id: у участника максимум одна карта).
        existing_link = await db.execute(
            select(Map).where(Map.participant_id == participant.id)
        )
        if existing_link.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"У участника с анкетой '{data.form_id}' уже есть привязанная карта",
            )
        
        # 5. Привязываем карту к участнику
        map_obj.participant_id = participant.id
        await db.commit()
        await db.refresh(map_obj)
        
        # Конвертируем в формат для typist
        return MatchResponse(
            status="match",
            barcode=data.barcode,
            participant_id=participant.id,
            participant_name=participant.name,
            message="Карта привязана к анкете!",
        )

    @staticmethod
    async def _merge_stub_into_participant(
        db: AsyncSession,
        map_obj: Map,
        stub: Participant,
        participant: Participant,
    ) -> MatchResponse:
        """Слить заглушку с реальным участником.

        Отметки заглушки (и сама карта) переносятся на участника анкеты,
        заглушка удаляется. Статусы старта/финиша пересчитываются по всем
        отметкам участника; при финише создаётся запись истории — теперь
        с настоящей личностью (у заглушки записи истории не было).
        Свидетельство старта заглушки (заводится фактическим сканом)
        переносится на участника, даже если стартовый КП не сканировался.
        """
        # У участника анкеты не должно быть своей карты
        # (uq_maps_participant_id: у участника максимум одна карта).
        existing_link = await db.execute(
            select(Map).where(Map.participant_id == participant.id)
        )
        if existing_link.scalar_one_or_none():
            raise HTTPException(
                status_code=409,
                detail=f"У участника с анкетой '{participant.form_id}' "
                "уже есть привязанная карта",
            )

        # 1. Переносим отметки заглушки на реального участника.
        stub_passes = (
            await db.execute(
                select(CheckpointPass).where(
                    CheckpointPass.participant_id == stub.id
                )
            )
        ).scalars().all()
        for checkpoint_pass in stub_passes:
            checkpoint_pass.participant_id = participant.id

        # 2. Защита от мусорной истории заглушки (штатно заглушки не
        #    финишируют в истории: unique participant_id не должен
        #    конфликтовать при переносе).
        await db.execute(
            delete(ParticipationHistory).where(
                ParticipationHistory.participant_id == stub.id
            )
        )

        # 3. Переносим свидетельство старта: заглушка считается
        #    стартовавшей с момента своего создания (первого скана),
        #    даже если стартовый КП не сканировался. Финиш не переносим —
        #    он всегда восстанавливается из отметок при пересчёте.
        if stub.has_started and not participant.has_started:
            participant.has_started = True

        # 4. Перепривязываем карту и удаляем заглушку.
        map_obj.participant_id = participant.id
        await db.delete(stub)

        # 5. Статусы и история участника — по полному набору отметок.
        await ScanService.recalculate_participant_status(db, participant)

        # 6. Время старта: приоритет у скана стартового КП (его подставил
        #    пересчёт); если стартовый КП не сканировался — момент
        #    первого наблюдения (создания заглушки).
        if (
            participant.has_started
            and participant.started_at is None
            and stub.started_at is not None
        ):
            participant.started_at = stub.started_at

        await db.commit()
        await db.refresh(map_obj)

        return MatchResponse(
            status="match",
            barcode=map_obj.barcode,
            participant_id=participant.id,
            participant_name=participant.name,
            message=(
                "Карта привязана к анкете; отметки заглушки перенесены, "
                "заглушка удалена"
            ),
        )

    @staticmethod
    async def get_unlinked_maps(
        db: AsyncSession,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[UnlinkedMapResponse], int]:
        """Получение списка непривязанных карт с общим количеством."""
        total = (
            await db.execute(
                select(func.count(Map.id)).where(Map.participant_id.is_(None))
            )
        ).scalar_one()

        result = await db.execute(
            select(Map)
            .where(Map.participant_id.is_(None))
            .order_by(Map.id)
            .limit(limit)
            .offset(offset)
        )
        maps = result.scalars().all()

        # Конвертируем в формат для typist
        return (
            [
                UnlinkedMapResponse(
                    id=m.id,
                    barcode=m.barcode,
                    participant_id=m.participant_id
                )
                for m in maps
            ],
            total,
        )