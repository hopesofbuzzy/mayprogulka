"""E2E-тесты заглушек: скан карты без анкеты и слияние при сопоставлении.

Сценарий (контракт: §2 «Маркер», «Наборщик», §5 п. 7): карты выдаются
с запасом, участник идёт по маршруту с картой, чья бумажная анкета ещё
не внесена в БД. Скан непривязанной карты создаёт участника-заглушку
(``is_stub=True``), отметки накапливаются на ней; при сопоставлении
карты с анкетой (``POST /typist/match``) заглушка сливается с реальным
участником: отметки и карта переносятся, заглушка удаляется, статусы и
история пересчитываются с настоящей личностью.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime

from sqlalchemy import select

from mayprogulka.database.models import (
    CheckpointPass,
    Map,
    Participant,
    ParticipationHistory,
)
from tests.e2e_utils import (
    API,
    add_checkpoint,
    add_map,
    add_participant,
    add_route,
    add_user,
    assign,
    make_client,
    token_for,
)

PAPER_FORM = {
    "surname": "Сидоров",
    "name": "Сидор",
    "date_of_birth": "1985-03-15",
    "gender": "male",
    "phone_number": "+70000000002",
    "email": "sidorov@example.com",
}


class StubCreationTests(unittest.TestCase):
    """Скан непривязанной карты создаёт заглушку; отметки не теряются."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Десять километров", distance=10.0)
        self.cp1 = add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        self.cp2 = add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.marker = token_for(self.marker_id)
        for checkpoint_id in (self.cp1, self.cp2):
            assign(self.factory, self.marker_id, checkpoint_id)
        self.barcode = add_map(self.factory)  # карта без участника

    def _fetch_rows(self, model, *conditions):
        async def fetch():
            async with self.factory() as session:
                result = await session.execute(select(model).where(*conditions))
                return result.scalars().all()

        return asyncio.run(fetch())

    def test_scan_unlinked_map_creates_stub(self) -> None:
        scan = self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp1},
            headers=self.marker,
        )
        self.assertEqual(scan.status_code, 200, scan.text)
        data = scan.json()
        self.assertEqual(data["status"], "success")
        # У заглушки нет личности — имя не показывается.
        self.assertIsNone(data["participant_name"])
        self.assertIn("заглушка", data["message"])

        stubs = self._fetch_rows(Participant, Participant.is_stub.is_(True))
        self.assertEqual(len(stubs), 1)
        stub = stubs[0]
        self.assertEqual(stub.route_id, self.route_id)
        self.assertTrue(stub.form_id.startswith("S2026-"))
        self.assertEqual(stub.surname, "")
        self.assertEqual(stub.name, "")
        self.assertEqual(stub.payment_status, "unpaid")
        # Заглушка считается стартовавшей с момента создания.
        self.assertTrue(stub.has_started)
        self.assertIsNotNone(stub.started_at)

        # Карта привязана к заглушке.
        map_obj = self._fetch_rows(Map, Map.barcode == self.barcode)[0]
        self.assertEqual(map_obj.participant_id, stub.id)

        # Дедупликация работает через заглушку.
        repeat = self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp1},
            headers=self.marker,
        )
        self.assertEqual(repeat.json()["status"], "already_passed")
        self.assertIsNone(repeat.json()["participant_name"])

        # Второй КП маршрута тоже отмечается на заглушке.
        second = self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp2},
            headers=self.marker,
        )
        self.assertEqual(second.json()["status"], "success")
        passes = self._fetch_rows(CheckpointPass)
        self.assertEqual(len(passes), 2)

    def test_batch_and_file_create_stubs(self) -> None:
        batch = self.client.post(
            f"{API}/scans/batch",
            json={
                "checkpoint_id": self.cp1,
                "scans": [
                    {"barcode": self.barcode},
                    {"barcode": "MP2026-ghost"},  # карты нет вовсе — 404-ветка
                ],
            },
            headers=self.marker,
        )
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual(batch.json()["processed"], 1)
        self.assertEqual(len(batch.json()["errors"]), 1)

        file_barcode = add_map(self.factory)  # вторая непривязанная карта
        uploaded = self.client.post(
            f"{API}/scans/upload-file",
            params={"checkpoint_id": self.cp1},
            files={"file": ("scans.txt", f"{file_barcode}\n".encode(), "text/plain")},
            headers=self.marker,
        )
        self.assertEqual(uploaded.json()["processed"], 1)

        stubs = self._fetch_rows(Participant, Participant.is_stub.is_(True))
        self.assertEqual(len(stubs), 2)

    def test_stub_counts_as_started_when_first_seen_mid_route(self) -> None:
        # Первый скан заглушки на промежуточном КП (стартовый не сканировался):
        # участник всё равно считается стартовавшим (он на маршруте с картой).
        organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        route_id = add_route(self.factory, name="Три километра", distance=3.0)
        add_checkpoint(self.factory, route_id, 1, name="Старт")
        cp_mid = add_checkpoint(self.factory, route_id, 2, name="Родник")
        add_checkpoint(self.factory, route_id, 3, name="Финиш")
        assign(self.factory, self.marker_id, cp_mid)
        barcode = add_map(self.factory)

        batch = self.client.post(
            f"{API}/scans/batch",
            json={
                "checkpoint_id": cp_mid,
                "scans": [{"barcode": barcode, "timestamp": "2026-05-01T11:30:00"}],
            },
            headers=self.marker,
        )
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual(batch.json()["processed"], 1)

        stubs = self._fetch_rows(Participant, Participant.is_stub.is_(True))
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0].route_id, route_id)
        # Старт зафиксирован временем скана с устройства.
        self.assertTrue(stubs[0].has_started)
        self.assertEqual(stubs[0].started_at, datetime(2026, 5, 1, 11, 30, 0))

        # Статистика: стартовал и на маршруте (ещё не финишировал).
        stats = self.client.get(f"{API}/organizer/stats", headers=organizer).json()
        self.assertEqual(stats["totals"]["started"], 1)
        self.assertEqual(stats["totals"]["on_route"], 1)
        self.assertEqual(stats["totals"]["finished"], 0)

        started_filter = self.client.get(
            f"{API}/organizer/participants",
            params={"has_started": "true"},
            headers=organizer,
        ).json()
        self.assertEqual(started_filter["total"], 1)

    def test_stub_finish_does_not_write_history(self) -> None:
        # Заглушка проходит весь маршрут и финиширует.
        self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp1},
            headers=self.marker,
        )
        self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp2},
            headers=self.marker,
        )

        stubs = self._fetch_rows(Participant, Participant.is_stub.is_(True))
        self.assertEqual(len(stubs), 1)
        self.assertTrue(stubs[0].has_finished)
        self.assertIsNotNone(stubs[0].finished_at)

        # Личности у заглушки нет — записи истории не создаётся.
        history = self._fetch_rows(ParticipationHistory)
        self.assertEqual(history, [])

    def test_organizer_sees_stub(self) -> None:
        organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": self.cp1},
            headers=self.marker,
        )

        stubs = self._fetch_rows(Participant, Participant.is_stub.is_(True))
        stub_id = stubs[0].id

        listed = self.client.get(
            f"{API}/organizer/participants",
            params={"is_stub": "true"},
            headers=organizer,
        )
        self.assertEqual(listed.status_code, 200)
        items = listed.json()["participants"]
        self.assertEqual(listed.json()["total"], 1)
        self.assertTrue(items[0]["is_stub"])
        self.assertEqual(items[0]["participant_id"], stub_id)
        self.assertEqual(items[0]["surname"], "")

        real_only = self.client.get(
            f"{API}/organizer/participants",
            params={"is_stub": "false"},
            headers=organizer,
        ).json()
        self.assertEqual(real_only["total"], 0)

        # Заглушка присутствует в live-статистике (человек на маршруте).
        stats = self.client.get(f"{API}/organizer/stats", headers=organizer).json()
        self.assertEqual(stats["totals"]["registered"], 1)
        self.assertEqual(stats["totals"]["started"], 1)
        self.assertEqual(stats["totals"]["paid"], 0)


class StubMergeTests(unittest.TestCase):
    """Сопоставление карты с анкетой сливает заглушку с участником."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Семь километров", distance=7.0)
        self.cp1 = add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        self.cp2 = add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.marker = token_for(self.marker_id)
        self.typist = token_for(add_user(self.factory, "typist1", role="typist"))
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        for checkpoint_id in (self.cp1, self.cp2):
            assign(self.factory, self.marker_id, checkpoint_id)
        self.barcode = add_map(self.factory)

    def _scan(self, checkpoint_id: int) -> dict:
        response = self.client.post(
            f"{API}/scans",
            json={"barcode": self.barcode, "checkpoint_id": checkpoint_id},
            headers=self.marker,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _query_one(self, model, *conditions):
        async def fetch():
            async with self.factory() as session:
                result = await session.execute(select(model).where(*conditions))
                return result.scalars().all()

        rows = asyncio.run(fetch())
        self.assertEqual(len(rows), 1, f"ожидалась одна строка {model.__name__}")
        return rows[0]

    def test_merge_transfers_passes_map_and_history(self) -> None:
        self._scan(self.cp1)
        self._scan(self.cp2)  # заглушка финишировала

        created = self.client.post(
            f"{API}/typist/paper-form",
            json={"route_id": self.route_id, **PAPER_FORM},
            headers=self.typist,
        )
        self.assertEqual(created.status_code, 201, created.text)
        form = created.json()

        merged = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": form["form_id"]},
            headers=self.typist,
        )
        self.assertEqual(merged.status_code, 200, merged.text)
        data = merged.json()
        self.assertEqual(data["status"], "match")
        self.assertEqual(data["participant_id"], form["participant_id"])
        self.assertEqual(data["participant_name"], "Сидор")
        self.assertIn("перенесены", data["message"])

        # Заглушка удалена, карта и отметки — у реального участника.
        stubs = asyncio.run(self._fetch_all(Participant, Participant.is_stub.is_(True)))
        self.assertEqual(stubs, [])
        map_obj = self._query_one(Map, Map.barcode == self.barcode)
        self.assertEqual(map_obj.participant_id, form["participant_id"])

        participant = self._query_one(Participant, Participant.id == form["participant_id"])
        passes = asyncio.run(
            self._fetch_all(CheckpointPass, CheckpointPass.participant_id == participant.id)
        )
        self.assertEqual(len(passes), 2)
        self.assertTrue(participant.has_started)
        self.assertTrue(participant.has_finished)
        # Времена старта/финиша взяты из отметок.
        self.assertEqual(participant.started_at, min(p.passed_at for p in passes))
        self.assertEqual(participant.finished_at, max(p.passed_at for p in passes))

        # История создана с настоящей личностью.
        history = self._query_one(
            ParticipationHistory,
            ParticipationHistory.participant_id == participant.id,
        )
        self.assertEqual(history.source, "current")
        self.assertEqual(history.surname, "Сидоров")
        self.assertEqual(history.name, "Сидор")
        self.assertIsNotNone(history.finished_at)

        # Видимость через API: карта и отметки показывают реального участника.
        info = self.client.get(f"{API}/admin/maps/{self.barcode}", headers=self.admin)
        self.assertEqual(info.status_code, 200)
        card = info.json()
        self.assertTrue(card["is_linked"])
        self.assertFalse(card["is_stub"])
        self.assertEqual(card["participant_surname"], "Сидоров")

        passes_response = self.client.get(
            f"{API}/participants/{participant.id}/passes", headers=self.admin
        )
        self.assertEqual(passes_response.status_code, 200)
        self.assertEqual(len(passes_response.json()["passes"]), 2)

        # Повторное сопоставление той же карты — она уже у реального участника.
        again = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": form["form_id"]},
            headers=self.typist,
        )
        self.assertEqual(again.status_code, 400)

    async def _fetch_all(self, model, *conditions):
        async with self.factory() as session:
            result = await session.execute(select(model).where(*conditions))
            return result.scalars().all()

    def test_merge_preserves_registrar_start(self) -> None:
        # Регистратор отметил старт (issue-card) без отметки на КП;
        # заглушка при этом появилась только на финишном КП.
        participant_id, form_id = add_participant(
            self.factory,
            self.route_id,
            surname="Петров",
            name="Пётр",
            payment_status="paid",
            has_started=True,
            started_at=datetime(2026, 5, 1, 9, 0, 0),
        )
        self._scan(self.cp2)

        merged = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(merged.status_code, 200, merged.text)

        participant = self._query_one(Participant, Participant.id == participant_id)
        # Аддитивный пересчёт: старт регистратора не потерян, финиш добавлен.
        self.assertTrue(participant.has_started)
        self.assertEqual(participant.started_at, datetime(2026, 5, 1, 9, 0, 0))
        self.assertTrue(participant.has_finished)
        self.assertIsNotNone(participant.finished_at)

    def test_merge_validates_form_and_existing_map(self) -> None:
        self._scan(self.cp1)  # карта привязана к заглушке

        # Неизвестная анкета.
        unknown_form = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": "P2026-unknown"},
            headers=self.typist,
        )
        self.assertEqual(unknown_form.status_code, 404)

        # У участника анкеты уже есть другая карта.
        participant_id, form_id = add_participant(
            self.factory, self.route_id, payment_status="paid"
        )
        add_map(self.factory, participant_id=participant_id)
        conflict = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(conflict.status_code, 409)

        # Карта, привязанная к обычному участнику (не заглушке), по-прежнему
        # не перепривязывается.
        other_id, other_form = add_participant(
            self.factory, self.route_id, surname="Орлов", name="Олег"
        )
        other_barcode = add_map(self.factory, participant_id=other_id)
        linked_to_real = self.client.post(
            f"{API}/typist/match",
            json={"barcode": other_barcode, "form_id": other_form},
            headers=self.typist,
        )
        self.assertEqual(linked_to_real.status_code, 400)

        # Заглушка осталась на месте: ничего не слилось.
        stubs = asyncio.run(self._fetch_all(Participant, Participant.is_stub.is_(True)))
        self.assertEqual(len(stubs), 1)

    def test_merge_transfers_start_evidence_without_start_scan(self) -> None:
        # Заглушка замечена на промежуточном КП (стартовый не сканировался);
        # участник анкеты создан сидом с has_started=False — единственный
        # источник старта это перенос с заглушки (независимость от бага №1).
        route_id = add_route(self.factory, name="Три километра", distance=3.0)
        add_checkpoint(self.factory, route_id, 1, name="Старт")
        cp_mid = add_checkpoint(self.factory, route_id, 2, name="Родник")
        add_checkpoint(self.factory, route_id, 3, name="Финиш")
        assign(self.factory, self.marker_id, cp_mid)
        barcode = add_map(self.factory)

        batch = self.client.post(
            f"{API}/scans/batch",
            json={
                "checkpoint_id": cp_mid,
                "scans": [{"barcode": barcode, "timestamp": "2026-05-01T11:30:00"}],
            },
            headers=self.marker,
        )
        self.assertEqual(batch.json()["processed"], 1)

        participant_id, form_id = add_participant(
            self.factory,
            route_id,
            surname="Петров",
            name="Пётр",
            payment_status="paid",
        )

        merged = self.client.post(
            f"{API}/typist/match",
            json={"barcode": barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(merged.status_code, 200, merged.text)

        participant = self._query_one(Participant, Participant.id == participant_id)
        # Старт перенесён с заглушки: стартовый КП не сканировался ни разу.
        self.assertTrue(participant.has_started)
        self.assertEqual(participant.started_at, datetime(2026, 5, 1, 11, 30, 0))
        # Финиша не было — не появился из ниоткуда.
        self.assertFalse(participant.has_finished)
        self.assertIsNone(participant.finished_at)

        # Заглушка удалена.
        stubs = asyncio.run(self._fetch_all(Participant, Participant.is_stub.is_(True)))
        self.assertEqual(stubs, [])

    def test_unknown_barcode_still_not_found(self) -> None:
        response = self.client.post(
            f"{API}/scans",
            json={"barcode": "MP2026-nonexistent", "checkpoint_id": self.cp1},
            headers=self.marker,
        )
        self.assertEqual(response.status_code, 404)


class StubFillTests(unittest.TestCase):
    """Заполнение заглушки анкетой: POST /typist/paper-form с barcode.

    Штатный путь для участника, чья карта отсканирована до ввода анкеты:
    данные вносятся прямо в заглушку (участник тот же, отметки и карта
    на месте), вместо создания второго участника и слияния через match.
    """

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Десять километров", distance=10.0)
        self.cp1 = add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        self.cp2 = add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.marker = token_for(self.marker_id)
        self.typist = token_for(add_user(self.factory, "typist1", role="typist"))
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        for checkpoint_id in (self.cp1, self.cp2):
            assign(self.factory, self.marker_id, checkpoint_id)
        self.barcode = add_map(self.factory)

    def _scan(self, barcode: str, checkpoint_id: int, timestamp: str | None = None) -> None:
        item = {"barcode": barcode}
        if timestamp is not None:
            item["timestamp"] = timestamp
        batch = self.client.post(
            f"{API}/scans/batch",
            json={"checkpoint_id": checkpoint_id, "scans": [item]},
            headers=self.marker,
        )
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual(batch.json()["processed"], 1)

    def _fill(self, **extra) -> object:
        return self.client.post(
            f"{API}/typist/paper-form",
            json={"route_id": self.route_id, "barcode": self.barcode, **PAPER_FORM, **extra},
            headers=self.typist,
        )

    async def _fetch_all(self, model, *conditions):
        async with self.factory() as session:
            result = await session.execute(select(model).where(*conditions))
            return result.scalars().all()

    def _query_one(self, model, *conditions):
        rows = asyncio.run(self._fetch_all(model, *conditions))
        self.assertEqual(len(rows), 1, f"ожидалась одна строка {model.__name__}")
        return rows[0]

    def test_fill_stub_directly_by_barcode(self) -> None:
        self._scan(self.barcode, self.cp1, timestamp="2026-05-01T10:00:00")

        created = self._fill()
        self.assertEqual(created.status_code, 201, created.text)
        data = created.json()
        self.assertEqual(data["payment_status"], "paid")
        # Placeholder-номер S-анкеты заменён обычным анкетным.
        self.assertTrue(data["form_id"].startswith("P2026-"))

        participant = self._query_one(
            Participant, Participant.id == data["participant_id"]
        )
        self.assertFalse(participant.is_stub)
        self.assertEqual(participant.surname, "Сидоров")
        self.assertEqual(participant.name, "Сидор")
        self.assertEqual(participant.phone_number, "+70000000002")
        # Старт заглушки сохранён: она заводилась фактическим сканом.
        self.assertTrue(participant.has_started)
        self.assertEqual(participant.started_at, datetime(2026, 5, 1, 10, 0, 0))
        self.assertFalse(participant.has_finished)

        # Отметки и карта остались на месте, нового участника не появилось.
        passes = asyncio.run(
            self._fetch_all(CheckpointPass, CheckpointPass.participant_id == participant.id)
        )
        self.assertEqual(len(passes), 1)
        map_obj = self._query_one(Map, Map.barcode == self.barcode)
        self.assertEqual(map_obj.participant_id, participant.id)
        total = self.client.get(
            f"{API}/organizer/participants", headers=self.organizer
        ).json()
        self.assertEqual(total["total"], 1)

        # Видимость: это больше не заглушка.
        stubs_only = self.client.get(
            f"{API}/organizer/participants",
            params={"is_stub": "true"},
            headers=self.organizer,
        ).json()
        self.assertEqual(stubs_only["total"], 0)
        info = self.client.get(f"{API}/admin/maps/{self.barcode}", headers=self.admin)
        self.assertEqual(info.status_code, 200)
        self.assertFalse(info.json()["is_stub"])
        self.assertEqual(info.json()["participant_surname"], "Сидоров")

        # Сопоставление уже не нужно: карта у участника с анкетой.
        rematch = self.client.post(
            f"{API}/typist/match",
            json={"barcode": self.barcode, "form_id": data["form_id"]},
            headers=self.typist,
        )
        self.assertEqual(rematch.status_code, 400)

    def test_fill_after_finish_writes_history(self) -> None:
        self._scan(self.barcode, self.cp1, timestamp="2026-05-01T10:00:00")
        self._scan(self.barcode, self.cp2)  # финиш до ввода анкеты

        # У заглушки записи истории нет — личности ещё нет.
        self.assertEqual(asyncio.run(self._fetch_all(ParticipationHistory)), [])

        data = self._fill().json()

        participant = self._query_one(
            Participant, Participant.id == data["participant_id"]
        )
        self.assertTrue(participant.has_finished)
        self.assertIsNotNone(participant.finished_at)

        # После заполнения история появилась с настоящей личностью.
        history = self._query_one(
            ParticipationHistory,
            ParticipationHistory.participant_id == participant.id,
        )
        self.assertEqual(history.source, "current")
        self.assertEqual(history.surname, "Сидоров")
        self.assertIsNotNone(history.finished_at)

    def test_fill_rejects_invalid_barcode_states(self) -> None:
        # Несуществующая карта.
        unknown = self._fill(barcode="MP2026-nope")
        self.assertEqual(unknown.status_code, 404)

        # Карта ещё ни к кому не привязана — заполнять нечего.
        fresh_barcode = add_map(self.factory)
        fresh = self._fill(barcode=fresh_barcode)
        self.assertEqual(fresh.status_code, 400)

        # Карта у обычного участника (не заглушки).
        participant_id, _ = add_participant(
            self.factory, self.route_id, payment_status="paid"
        )
        linked_barcode = add_map(self.factory, participant_id=participant_id)
        linked = self._fill(barcode=linked_barcode)
        self.assertEqual(linked.status_code, 400)

        # Маршрут анкеты не совпадает с маршрутом заглушки.
        self._scan(self.barcode, self.cp1)
        other_route = add_route(self.factory, name="Другой маршрут", distance=5.0)
        mismatch = self._fill(route_id=other_route)
        self.assertEqual(mismatch.status_code, 400)

        # Ничего не слилось: заглушка на месте, без данных.
        stubs = asyncio.run(self._fetch_all(Participant, Participant.is_stub.is_(True)))
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0].surname, "")
