"""E2E-тесты бэкенда по критериям User Story.

Сценарии повторяют трассировку use case (wiki «Реализация User story»):
регистрация/вход, семейная анкета, оплата, бумажные анкеты и
сопоставление карт, выдача карт регистратором, сканирования на КП
(одиночное, пакетное, файл, самоотметка), финиш и история участия,
статистика организатора, управление пользователями.

Тесты не трогают реальную базу: см. tests/e2e_utils.py.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime
from uuid import uuid4

from mayprogulka.database.models import CheckpointPass
from tests.e2e_utils import (
    API,
    TEST_PASSWORD,
    add_checkpoint,
    add_map,
    add_participant,
    add_route,
    add_user,
    assign,
    make_client,
    token_for,
)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# US1: личный кабинет — вход и регистрация
# ---------------------------------------------------------------------------


class AuthUserStoryTests(unittest.TestCase):
    """Пункт 1 сценария: вход/регистрация, JWT, /auth/me."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)

    def test_register_login_and_me(self) -> None:
        response = self.client.post(
            f"{API}/auth/register",
            json={
                "username": "vasya",
                "email": "vasya@example.com",
                "password": "secret123",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(data["token_type"], "bearer")
        self.assertEqual(data["role"], "user")
        user_id = data["user_id"]
        self.assertIsInstance(user_id, int)
        self.assertTrue(data["access_token"])

        # Повторный вход по логину и паролю.
        login = self.client.post(
            f"{API}/auth/login",
            json={"username": "vasya", "password": "secret123"},
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()["user_id"], user_id)

        # /auth/me возвращает профиль и is_active.
        me = self.client.get(f"{API}/auth/me", headers=bearer(data["access_token"]))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(
            me.json(),
            {
                "user_id": user_id,
                "username": "vasya",
                "email": "vasya@example.com",
                "role": "user",
                "is_active": True,
            },
        )

    def test_register_validates_password_length(self) -> None:
        response = self.client.post(
            f"{API}/auth/register",
            json={"username": "shorty", "email": "s@example.com", "password": "12345"},
        )
        self.assertEqual(response.status_code, 422)

    def test_register_rejects_duplicates(self) -> None:
        first = self.client.post(
            f"{API}/auth/register",
            json={"username": "dup", "email": "dup@example.com", "password": "secret123"},
        )
        self.assertEqual(first.status_code, 201)

        same_email = self.client.post(
            f"{API}/auth/register",
            json={"username": "other", "email": "dup@example.com", "password": "secret123"},
        )
        self.assertEqual(same_email.status_code, 400)

        same_username = self.client.post(
            f"{API}/auth/register",
            json={"username": "dup", "email": "new@example.com", "password": "secret123"},
        )
        self.assertEqual(same_username.status_code, 400)

    def test_login_rejects_bad_credentials(self) -> None:
        add_user(self.factory, "known")
        wrong_password = self.client.post(
            f"{API}/auth/login",
            json={"username": "known", "password": "nope-nope"},
        )
        self.assertEqual(wrong_password.status_code, 401)

        unknown = self.client.post(
            f"{API}/auth/login",
            json={"username": "ghost", "password": TEST_PASSWORD},
        )
        self.assertEqual(unknown.status_code, 401)

    def test_me_requires_valid_token(self) -> None:
        # Заголовка нет — HTTPBearer отвечает 401 "Not authenticated".
        missing = self.client.get(f"{API}/auth/me")
        self.assertEqual(missing.status_code, 401)
        # Токен мусорный — ошибка декодирования JWT даёт 401.
        garbage = self.client.get(f"{API}/auth/me", headers=bearer("garbage.token.here"))
        self.assertEqual(garbage.status_code, 401)


# ---------------------------------------------------------------------------
# US2 и US3: семейная анкета, карточки участников, оплата
# ---------------------------------------------------------------------------


class FamilyRegistrationTests(unittest.TestCase):
    """Пункты 2-3 сценария: кабинет ведёт несколько участников, оплата."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Десять километров", distance=10.0)
        self.owner_id = add_user(self.factory, "owner")
        self.owner = token_for(self.owner_id)

    def _family_payload(self, route_id: int) -> dict:
        return {
            "participants": [
                {
                    "surname": "Иванов",
                    "name": "Иван",
                    "route_id": route_id,
                    "date_of_birth": "1990-01-01",
                    "gender": "male",
                    "email": "ivanov@example.com",
                    "phone_number": "+70000000001",
                },
                {
                    "surname": "Иванова",
                    "name": "Мария",
                    "route_id": route_id,
                    "date_of_birth": "1992-05-10",
                    "gender": "female",
                    "email": "ivanov@example.com",
                    "phone_number": "+70000000001",
                },
                {
                    "surname": "Иванов",
                    "name": "Саша",
                    "route_id": route_id,
                    "date_of_birth": "2012-09-20",
                    "gender": "female",
                    "email": "ivanov@example.com",
                    "phone_number": "+70000000001",
                },
            ]
        }

    def test_register_family_in_one_request(self) -> None:
        response = self.client.post(
            f"{API}/participants/register",
            json=self._family_payload(self.route_id),
            headers=self.owner,
        )
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(len(data["participants"]), 3)
        self.assertEqual(data["registration_id"], data["participants"][0]["id"])
        form_ids = {item["form_id"] for item in data["participants"]}
        self.assertEqual(len(form_ids), 3)
        self.assertTrue(all(fid.startswith("P2026-") for fid in form_ids))
        self.assertTrue(all(item["payment_status"] == "unpaid" for item in data["participants"]))

        # Список своих участников с названием маршрута.
        my = self.client.get(f"{API}/participants/my", headers=self.owner)
        self.assertEqual(my.status_code, 200)
        listing = my.json()
        self.assertEqual(listing["total"], 3)
        self.assertEqual(
            {item["surname"] for item in listing["participants"]},
            {"Иванов", "Иванова"},
        )
        self.assertTrue(all(item["route_name"] == "Десять километров" for item in listing["participants"]))
        self.assertTrue(all(item["map_barcode"] is None for item in listing["participants"]))

    def test_register_rejects_invalid_gender_and_unknown_route(self) -> None:
        payload = self._family_payload(self.route_id)
        payload["participants"] = payload["participants"][:1]

        bad_gender = dict(payload["participants"][0], gender="other")
        response = self.client.post(
            f"{API}/participants/register",
            json={"participants": [bad_gender]},
            headers=self.owner,
        )
        self.assertEqual(response.status_code, 422)

        unknown_route = dict(payload["participants"][0], route_id=999999)
        response = self.client.post(
            f"{API}/participants/register",
            json={"participants": [unknown_route]},
            headers=self.owner,
        )
        self.assertEqual(response.status_code, 404)

    def test_participant_card_visibility(self) -> None:
        created = self.client.post(
            f"{API}/participants/register",
            json=self._family_payload(self.route_id),
            headers=self.owner,
        ).json()
        participant_id = created["participants"][0]["id"]

        other = token_for(add_user(self.factory, "stranger"))
        typist = token_for(add_user(self.factory, "typ", role="typist"))
        organizer = token_for(add_user(self.factory, "org", role="organizer"))
        admin = token_for(add_user(self.factory, "adm", role="admin"))

        own = self.client.get(f"{API}/participants/{participant_id}", headers=self.owner)
        self.assertEqual(own.status_code, 200)
        detail = own.json()
        self.assertEqual(detail["user_id"], self.owner_id)
        self.assertIsNone(detail["form_pdf_url"])  # ещё не оплачен

        # Чужой пользователь и персонал без прав — 403.
        self.assertEqual(
            self.client.get(f"{API}/participants/{participant_id}", headers=other).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"{API}/participants/{participant_id}", headers=typist).status_code,
            403,
        )
        # Организатор и администратор видят любую карточку.
        self.assertEqual(
            self.client.get(f"{API}/participants/{participant_id}", headers=organizer).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(f"{API}/participants/{participant_id}", headers=admin).status_code,
            200,
        )

        # Отметки: чужая запись маскируется 404, администратор видит пустой список.
        self.assertEqual(
            self.client.get(f"{API}/participants/{participant_id}/passes", headers=other).status_code,
            404,
        )
        admin_passes = self.client.get(
            f"{API}/participants/{participant_id}/passes", headers=admin
        )
        self.assertEqual(admin_passes.status_code, 200)
        self.assertEqual(admin_passes.json()["passes"], [])

    def test_pay_flow(self) -> None:
        created = self.client.post(
            f"{API}/participants/register",
            json=self._family_payload(self.route_id),
            headers=self.owner,
        ).json()
        participant_id = created["participants"][0]["id"]
        form_id = created["participants"][0]["form_id"]

        pay = self.client.post(
            f"{API}/participants/{participant_id}/pay",
            json={"payment_method": "card"},
            headers=self.owner,
        )
        self.assertEqual(pay.status_code, 200, pay.text)
        payment = pay.json()
        self.assertEqual(payment["status"], "success")
        self.assertTrue(payment["payment_id"].startswith("pay_"))
        # PDF-ссылка строится из form_id (генерация PDF — заглушка, см. wiki).
        self.assertEqual(payment["form_pdf_url"], f"https://mayprogulka.ru/forms/{form_id}.pdf")

        detail = self.client.get(f"{API}/participants/{participant_id}", headers=self.owner)
        self.assertEqual(detail.json()["payment_status"], "paid")
        self.assertIsNotNone(detail.json()["form_pdf_url"])

        # Повторная оплата отклоняется.
        again = self.client.post(
            f"{API}/participants/{participant_id}/pay",
            json={},
            headers=self.owner,
        )
        self.assertEqual(again.status_code, 400)

    def test_pay_and_update_are_owner_or_admin_only(self) -> None:
        created = self.client.post(
            f"{API}/participants/register",
            json=self._family_payload(self.route_id),
            headers=self.owner,
        ).json()
        participant_id = created["participants"][0]["id"]

        other = token_for(add_user(self.factory, "stranger"))
        admin = token_for(add_user(self.factory, "adm", role="admin"))

        self.assertEqual(
            self.client.post(
                f"{API}/participants/{participant_id}/pay", json={}, headers=other
            ).status_code,
            404,  # чужая запись для обычного пользователя не существует
        )
        self.assertEqual(
            self.client.post(
                f"{API}/participants/{participant_id}/pay", json={}, headers=admin
            ).status_code,
            200,  # администратор может оплатить любую запись
        )

        # Правка анкеты до старта.
        update = self.client.put(
            f"{API}/participants/{participant_id}",
            json={"phone_number": "+79995556677"},
            headers=self.owner,
        )
        self.assertEqual(update.status_code, 200)
        self.assertEqual(update.json()["phone_number"], "+79995556677")

        bad_gender = self.client.put(
            f"{API}/participants/{participant_id}",
            json={"gender": "unknown"},
            headers=self.owner,
        )
        self.assertEqual(bad_gender.status_code, 422)

    def test_update_after_start_returns_conflict(self) -> None:
        participant_id, _ = add_participant(
            self.factory,
            self.route_id,
            user_id=self.owner_id,
            payment_status="paid",
            has_started=True,
        )
        response = self.client.put(
            f"{API}/participants/{participant_id}",
            json={"phone_number": "+79995556677"},
            headers=self.owner,
        )
        self.assertEqual(response.status_code, 409)


# ---------------------------------------------------------------------------
# US4 и US6: бумажные анкеты, выпуск карт, сопоставление анкета ↔ карта
# ---------------------------------------------------------------------------


class PaperFormAndMatchTests(unittest.TestCase):
    """Пункты 4-7 сценария и блок 6: станция наборщика."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Семь километров", distance=7.0)
        self.typist = token_for(add_user(self.factory, "typist1", role="typist"))
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))

    def test_paper_form_created_paid(self) -> None:
        response = self.client.post(
            f"{API}/typist/paper-form",
            json={
                "route_id": self.route_id,
                "surname": "Сидоров",
                "name": "Сидор",
                "date_of_birth": "1985-03-15",
                "gender": "male",
                "phone_number": "+70000000002",
                "email": "sidorov@example.com",
            },
            headers=self.typist,
        )
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual(data["payment_status"], "paid")
        self.assertTrue(data["form_id"].startswith("P2026-"))

        # Ввод анкеты не считается стартом: has_started остаётся False
        # до выдачи карты регистратором или первого скана на КП.
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        form = self.client.get(
            f"{API}/registrar/forms/{data['form_id']}", headers=registrar
        )
        self.assertEqual(form.status_code, 200)
        self.assertFalse(form.json()["has_started"])

    def test_paper_form_update_before_start_and_frozen_after(self) -> None:
        created = self.client.post(
            f"{API}/typist/paper-form",
            json={
                "route_id": self.route_id,
                "surname": "Сидоров",
                "name": "Сидор",
                "date_of_birth": "1985-03-15",
                "gender": "male",
                "phone_number": "+70000000002",
                "email": "sidorov@example.com",
            },
            headers=self.typist,
        ).json()

        # Ввод анкеты не считается стартом: правка до старта доступна
        # (wiki, пункт 4).
        response = self.client.put(
            f"{API}/typist/paper-form/{created['participant_id']}",
            json={"surname": "Петров"},
            headers=self.typist,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["form_id"], created["form_id"])

        # Выдача карты регистратором стартует участника — анкета
        # замораживается.
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        issued = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": created["form_id"]},
            headers=registrar,
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        self.assertEqual(issued.json()["status"], "issued")

        frozen = self.client.put(
            f"{API}/typist/paper-form/{created['participant_id']}",
            json={"surname": "Орлов"},
            headers=self.typist,
        )
        self.assertEqual(frozen.status_code, 409)

        unknown = self.client.put(
            f"{API}/typist/paper-form/999999",
            json={"surname": "Петров"},
            headers=self.typist,
        )
        self.assertEqual(unknown.status_code, 404)

        # Право наборщика: обычный пользователь не допускается.
        user = token_for(add_user(self.factory, "plain1"))
        self.assertEqual(
            self.client.post(
                f"{API}/typist/paper-form",
                json={
                    "route_id": self.route_id,
                    "surname": "Х",
                    "name": "Ю",
                    "date_of_birth": "2000-01-01",
                    "gender": "male",
                    "phone_number": "+70000000003",
                    "email": "xy@example.com",
                },
                headers=user,
            ).status_code,
            403,
        )

    def test_match_map_to_form(self) -> None:
        # Администратор выпускает две карты без привязки.
        batch = self.client.post(
            f"{API}/admin/maps/batch", json={"amount": 2}, headers=self.admin
        )
        self.assertEqual(batch.status_code, 201)
        self.assertEqual(batch.json()["created_count"], 2)

        unlinked = self.client.get(f"{API}/typist/unlinked", headers=self.typist)
        self.assertEqual(unlinked.status_code, 200)
        maps = unlinked.json()["maps"]
        self.assertEqual(unlinked.json()["total"], 2)
        self.assertTrue(all(m["participant_id"] is None for m in maps))

        participant_id, form_id = add_participant(
            self.factory, self.route_id, payment_status="paid"
        )
        barcode = maps[0]["barcode"]

        matched = self.client.post(
            f"{API}/typist/match",
            json={"barcode": barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(matched.status_code, 200, matched.text)
        self.assertEqual(matched.json()["status"], "match")
        self.assertEqual(matched.json()["participant_id"], participant_id)

        # Осталась одна непривязанная карта.
        after = self.client.get(f"{API}/typist/unlinked", headers=self.typist).json()
        self.assertEqual(after["total"], 1)

        # Поиск карты по barcode показывает, на кого она привязана.
        info = self.client.get(f"{API}/admin/maps/{barcode}", headers=self.admin)
        self.assertEqual(info.status_code, 200)
        card = info.json()
        self.assertTrue(card["is_linked"])
        self.assertEqual(card["participant_surname"], "Иванов")
        self.assertEqual(card["route_name"], "Семь километров")

        # Ошибки сопоставления.
        again = self.client.post(
            f"{API}/typist/match",
            json={"barcode": barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(again.status_code, 400)  # карта уже привязана

        second_barcode = maps[1]["barcode"]
        participant_has_map = self.client.post(
            f"{API}/typist/match",
            json={"barcode": second_barcode, "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(participant_has_map.status_code, 409)  # у участника есть карта

        unknown_map = self.client.post(
            f"{API}/typist/match",
            json={"barcode": "MP2026-does-not-exist", "form_id": form_id},
            headers=self.typist,
        )
        self.assertEqual(unknown_map.status_code, 404)

        unknown_form = self.client.post(
            f"{API}/typist/match",
            json={"barcode": second_barcode, "form_id": "P2026-unknown"},
            headers=self.typist,
        )
        self.assertEqual(unknown_form.status_code, 404)

    def test_admin_maps_create_rules(self) -> None:
        created = self.client.post(f"{API}/admin/maps", json={}, headers=self.admin)
        self.assertEqual(created.status_code, 201)
        card = created.json()
        self.assertIsNone(card["participant_id"])
        self.assertFalse(card["is_linked"])
        self.assertTrue(card["barcode"].startswith("MP2026-"))

        participant_id, _ = add_participant(self.factory, self.route_id)

        unknown_participant = self.client.post(
            f"{API}/admin/maps", json={"participant_id": 999999}, headers=self.admin
        )
        self.assertEqual(unknown_participant.status_code, 404)

        linked = self.client.post(
            f"{API}/admin/maps", json={"participant_id": participant_id}, headers=self.admin
        )
        self.assertEqual(linked.status_code, 201)
        self.assertTrue(linked.json()["is_linked"])

        # У участника может быть только одна карта.
        second = self.client.post(
            f"{API}/admin/maps", json={"participant_id": participant_id}, headers=self.admin
        )
        self.assertEqual(second.status_code, 409)

        missing = self.client.get(f"{API}/admin/maps/MP2026-nope", headers=self.admin)
        self.assertEqual(missing.status_code, 404)

        # Роли: организатор не создаёт карты, регистратор может искать.
        organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        self.assertEqual(
            self.client.post(f"{API}/admin/maps", json={}, headers=organizer).status_code,
            403,
        )
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        lookup = self.client.get(f"{API}/admin/maps/{card['barcode']}", headers=registrar)
        self.assertEqual(lookup.status_code, 200)
        self.assertFalse(lookup.json()["is_linked"])


# ---------------------------------------------------------------------------
# US5: регистратор — поиск анкет и выдача карт
# ---------------------------------------------------------------------------


class RegistrarTests(unittest.TestCase):
    """Пункт 5 сценария: сдача анкет и выдача карт на старте."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Пять километров")
        self.registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        self.paid_id, self.paid_form = add_participant(
            self.factory,
            self.route_id,
            surname="Иванов",
            name="Иван",
            payment_status="paid",
        )
        self.unpaid_id, self.unpaid_form = add_participant(
            self.factory,
            self.route_id,
            surname="Петров",
            name="Пётр",
            payment_status="unpaid",
        )

    def test_search_by_fields(self) -> None:
        by_surname = self.client.get(
            f"{API}/registrar/search", params={"query": "Иванов"}, headers=self.registrar
        )
        self.assertEqual(by_surname.status_code, 200)
        self.assertEqual(by_surname.json()["total"], 1)
        form = by_surname.json()["forms"][0]
        self.assertEqual(form["form_id"], self.paid_form)
        self.assertEqual(form["route_name"], "Пять километров")
        self.assertEqual(form["route_year"], 2026)

        by_form = self.client.get(
            f"{API}/registrar/search", params={"query": self.unpaid_form[:10]}, headers=self.registrar
        )
        self.assertEqual(by_form.json()["total"], 1)
        self.assertEqual(by_form.json()["forms"][0]["surname"], "Петров")

        empty = self.client.get(
            f"{API}/registrar/search", params={"query": "Несуществующий"}, headers=self.registrar
        )
        self.assertEqual(empty.json()["total"], 0)

    def test_get_form_by_form_id(self) -> None:
        form = self.client.get(
            f"{API}/registrar/forms/{self.paid_form}", headers=self.registrar
        )
        self.assertEqual(form.status_code, 200)
        self.assertEqual(form.json()["participant_id"], self.paid_id)
        self.assertFalse(form.json()["has_started"])

        missing = self.client.get(f"{API}/registrar/forms/P2026-ghost", headers=self.registrar)
        self.assertEqual(missing.status_code, 404)

    def test_issue_card_flow(self) -> None:
        # Неоплаченного участника выпустить нельзя.
        unpaid = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": self.unpaid_form},
            headers=self.registrar,
        )
        self.assertEqual(unpaid.status_code, 409)

        # Выдача карты оплаченному: участник стартует.
        issued = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": self.paid_form},
            headers=self.registrar,
        )
        self.assertEqual(issued.status_code, 200, issued.text)
        self.assertEqual(issued.json()["status"], "issued")
        self.assertIsNotNone(issued.json()["started_at"])

        detail = self.client.get(
            f"{API}/registrar/forms/{self.paid_form}", headers=self.registrar
        )
        self.assertTrue(detail.json()["has_started"])

        # Повторный вызов идемпотентен.
        repeat = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": self.paid_form},
            headers=self.registrar,
        )
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(repeat.json()["status"], "already_started")
        self.assertEqual(repeat.json()["participant_id"], self.paid_id)

        unknown = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": "P2026-ghost"},
            headers=self.registrar,
        )
        self.assertEqual(unknown.status_code, 404)

    def test_registrar_endpoints_are_role_guarded(self) -> None:
        typist = token_for(add_user(self.factory, "typ1", role="typist"))
        marker = token_for(add_user(self.factory, "mark1", role="marker"))
        self.assertEqual(
            self.client.get(f"{API}/registrar/search", headers=typist).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                f"{API}/registrar/forms/{self.paid_form}", headers=marker
            ).status_code,
            403,
        )


# ---------------------------------------------------------------------------
# US8 и блок 7: сканирования на КП (одиночное, пакет, файл, назначения)
# ---------------------------------------------------------------------------


class MarkerScanTests(unittest.TestCase):
    """Пункт 8 сценария: считывание штрих-кодов на контрольных пунктах."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Десять километров", distance=10.0)
        self.other_route_id = add_route(self.factory, name="Пять километров", distance=5.0)
        self.cp1 = add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        self.cp2 = add_checkpoint(self.factory, self.route_id, 2, name="Родник")
        self.cp3 = add_checkpoint(self.factory, self.route_id, 3, name="Финиш")
        self.cp_other = add_checkpoint(self.factory, self.other_route_id, 1, name="Чужой КП")

        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.marker = token_for(self.marker_id)
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))

        self.p1_id, _ = add_participant(
            self.factory, self.route_id, surname="Иванов", name="Иван", payment_status="paid"
        )
        self.b1 = add_map(self.factory, participant_id=self.p1_id)
        self.p2_id, _ = add_participant(
            self.factory, self.route_id, surname="Петров", name="Пётр", payment_status="paid"
        )
        self.b2 = add_map(self.factory, participant_id=self.p2_id)
        p3_id, _ = add_participant(
            self.factory,
            self.other_route_id,
            surname="Сидоров",
            name="Сидор",
            payment_status="paid",
        )
        self.b3 = add_map(self.factory, participant_id=p3_id)  # участник другого маршрута

    def test_assign_checkpoint_to_marker(self) -> None:
        assigned = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp2}/assign",
            json={"user_id": self.marker_id},
            headers=self.organizer,
        )
        self.assertEqual(assigned.status_code, 201)
        self.assertEqual(assigned.json()["checkpoint_id"], self.cp2)

        duplicate = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp2}/assign",
            json={"user_id": self.marker_id},
            headers=self.organizer,
        )
        self.assertEqual(duplicate.status_code, 409)

        plain_id = add_user(self.factory, "plain1")
        not_marker = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp2}/assign",
            json={"user_id": plain_id},
            headers=self.organizer,
        )
        self.assertEqual(not_marker.status_code, 422)

        unknown_cp = self.client.post(
            f"{API}/organizer/checkpoints/999999/assign",
            json={"user_id": self.marker_id},
            headers=self.organizer,
        )
        self.assertEqual(unknown_cp.status_code, 404)

        unknown_user = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp2}/assign",
            json={"user_id": 999999},
            headers=self.organizer,
        )
        self.assertEqual(unknown_user.status_code, 404)

        # Маркер видит только назначенный КП.
        assignments = self.client.get(f"{API}/marker/checkpoints", headers=self.marker)
        self.assertEqual(assignments.status_code, 200)
        names = [cp["name"] for cp in assignments.json()["checkpoints"]]
        self.assertEqual(names, ["Родник"])

        # Организатор видит все КП.
        all_checkpoints = self.client.get(
            f"{API}/marker/checkpoints", headers=self.organizer
        )
        self.assertEqual(len(all_checkpoints.json()["checkpoints"]), 4)

    def test_single_scan_flow(self) -> None:
        self.client.post(
            f"{API}/organizer/checkpoints/{self.cp2}/assign",
            json={"user_id": self.marker_id},
            headers=self.organizer,
        )

        scan = self.client.post(
            f"{API}/scans",
            json={"barcode": self.b1, "checkpoint_id": self.cp2},
            headers=self.marker,
        )
        self.assertEqual(scan.status_code, 200, scan.text)
        result = scan.json()
        self.assertEqual(result["status"], "success")
        # participant_name в формате "Имя Фамилия".
        self.assertEqual(result["participant_name"], "Иван Иванов")
        self.assertEqual(result["checkpoint_name"], "Родник")
        self.assertIsNotNone(result["passed_at"])

        repeat = self.client.post(
            f"{API}/scans",
            json={"barcode": self.b1, "checkpoint_id": self.cp2},
            headers=self.marker,
        )
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(repeat.json()["status"], "already_passed")

        # Не назначенный маркеру КП.
        forbidden = self.client.post(
            f"{API}/scans",
            json={"barcode": self.b1, "checkpoint_id": self.cp1},
            headers=self.marker,
        )
        self.assertEqual(forbidden.status_code, 403)

        # Несуществующие сущности.
        unknown_cp = self.client.post(
            f"{API}/scans",
            json={"barcode": self.b1, "checkpoint_id": 999999},
            headers=self.marker,
        )
        self.assertEqual(unknown_cp.status_code, 404)

        unknown_barcode = self.client.post(
            f"{API}/scans",
            json={"barcode": "MP2026-ghost", "checkpoint_id": self.cp2},
            headers=self.marker,
        )
        self.assertEqual(unknown_barcode.status_code, 404)

        # КП другого маршрута, но назначенный маркеру: участник route_id не совпадает.
        self.client.post(
            f"{API}/organizer/checkpoints/{self.cp_other}/assign",
            json={"user_id": self.marker_id},
            headers=self.organizer,
        )
        wrong_route = self.client.post(
            f"{API}/scans",
            json={"barcode": self.b1, "checkpoint_id": self.cp_other},
            headers=self.marker,
        )
        self.assertEqual(wrong_route.status_code, 400)

        # Обычный пользователь не сканирует.
        user = token_for(add_user(self.factory, "plain1"))
        self.assertEqual(
            self.client.post(
                f"{API}/scans",
                json={"barcode": self.b1, "checkpoint_id": self.cp2},
                headers=user,
            ).status_code,
            403,
        )

    def test_batch_scan(self) -> None:
        # Организатор сканирует на любом КП без назначения.
        batch = self.client.post(
            f"{API}/scans/batch",
            json={
                "checkpoint_id": self.cp1,
                "scans": [
                    {"barcode": self.b1, "timestamp": "2026-05-01T10:00:00"},
                    {"barcode": self.b1, "timestamp": "2026-05-01T10:01:00"},
                    {"barcode": "MP2026-ghost"},
                    {"barcode": self.b3},  # участник другого маршрута
                ],
            },
            headers=self.organizer,
        )
        self.assertEqual(batch.status_code, 200, batch.text)
        result = batch.json()
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["already_passed"], 1)
        self.assertEqual(len(result["errors"]), 2)
        error_barcodes = {error["barcode"] for error in result["errors"]}
        self.assertEqual(error_barcodes, {"MP2026-ghost", self.b3})

        # Время устройства сохраняется в отметке (passes видят user/admin).
        passes = self.client.get(
            f"{API}/participants/{self.p1_id}/passes", headers=self.admin
        ).json()["passes"]
        self.assertEqual(len(passes), 1)
        self.assertTrue(passes[0]["passed_at"].startswith("2026-05-01T10:00:00"))
        self.assertEqual(passes[0]["position"], 1)

        # Маркер на чужом КП: пачка целиком отклоняется 403.
        self.assertEqual(
            self.client.post(
                f"{API}/scans/batch",
                json={"checkpoint_id": self.cp1, "scans": [{"barcode": self.b2}]},
                headers=self.marker,
            ).status_code,
            403,
        )

    def test_upload_file(self) -> None:
        # Блок 7: текстовый файл, один штрих-код на строку.
        response = self.client.post(
            f"{API}/scans/upload-file",
            params={"checkpoint_id": self.cp1},
            files={"file": ("scans.txt", f"{self.b1}\n\n{self.b3}\n".encode(), "text/plain")},
            headers=self.organizer,
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["processed"], 1)  # b1
        self.assertEqual(result["already_passed"], 0)
        self.assertEqual(len(result["errors"]), 1)  # b3 с другого маршрута

        # Повторная загрузка: b1 уже отмечен.
        repeat = self.client.post(
            f"{API}/scans/upload-file",
            params={"checkpoint_id": self.cp1},
            files={"file": ("scans.txt", f"{self.b1}\n".encode(), "text/plain")},
            headers=self.organizer,
        )
        self.assertEqual(repeat.json()["processed"], 0)
        self.assertEqual(repeat.json()["already_passed"], 1)

        empty = self.client.post(
            f"{API}/scans/upload-file",
            params={"checkpoint_id": self.cp1},
            files={"file": ("empty.txt", b"   \n", "text/plain")},
            headers=self.organizer,
        )
        self.assertEqual(empty.status_code, 400)

        wrong_type = self.client.post(
            f"{API}/scans/upload-file",
            params={"checkpoint_id": self.cp1},
            files={"file": ("map.png", b"\x89PNG", "image/png")},
            headers=self.organizer,
        )
        self.assertEqual(wrong_type.status_code, 400)


# ---------------------------------------------------------------------------
# US9 и блок 1: финиш, отметки участника, история участия
# ---------------------------------------------------------------------------


class FinishAndHistoryTests(unittest.TestCase):
    """Пункт 9 сценария и блок 1: финиш на последнем КП, история участия."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_id = add_route(self.factory, name="Десять километров", distance=10.0)
        self.cp1_barcode = f"C2026-{uuid4().hex[:8]}"
        self.cp2_barcode = f"C2026-{uuid4().hex[:8]}"
        self.cp3_barcode = f"C2026-{uuid4().hex[:8]}"
        self.cp1 = add_checkpoint(
            self.factory, self.route_id, 1, name="Старт", barcode=self.cp1_barcode
        )
        self.cp2 = add_checkpoint(
            self.factory, self.route_id, 2, name="Середина", barcode=self.cp2_barcode
        )
        self.cp3 = add_checkpoint(
            self.factory, self.route_id, 3, name="Финиш", barcode=self.cp3_barcode
        )

        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.marker = token_for(self.marker_id)
        for checkpoint_id in (self.cp1, self.cp2, self.cp3):
            assign(self.factory, self.marker_id, checkpoint_id)

        self.owner_id = add_user(self.factory, "owner")
        self.owner = token_for(self.owner_id)
        self.p1_id, self.p1_form = add_participant(
            self.factory,
            self.route_id,
            surname="Иванов",
            name="Иван",
            user_id=self.owner_id,
            payment_status="paid",
        )
        self.b1 = add_map(self.factory, participant_id=self.p1_id)

    def _scan(self, checkpoint_id: int, barcode: str | None = None) -> dict:
        response = self.client.post(
            f"{API}/scans",
            json={"barcode": barcode or self.b1, "checkpoint_id": checkpoint_id},
            headers=self.marker,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_finish_creates_history_record(self) -> None:
        self.assertEqual(self._scan(self.cp1)["status"], "success")

        detail = self.client.get(f"{API}/participants/{self.p1_id}", headers=self.owner)
        self.assertTrue(detail.json()["has_started"])
        self.assertFalse(detail.json()["has_finished"])
        self.assertIsNotNone(detail.json()["started_at"])

        self.assertEqual(self._scan(self.cp2)["status"], "success")
        finish = self._scan(self.cp3)
        self.assertEqual(finish["status"], "success")

        # Финиш на последнем КП маршрута.
        detail = self.client.get(f"{API}/participants/{self.p1_id}", headers=self.owner)
        self.assertTrue(detail.json()["has_finished"])
        self.assertIsNotNone(detail.json()["finished_at"])

        # Отметки участника: все три КП с позициями.
        passes = self.client.get(
            f"{API}/participants/{self.p1_id}/passes", headers=self.owner
        )
        self.assertEqual(passes.status_code, 200)
        items = passes.json()["passes"]
        self.assertEqual(len(items), 3)
        self.assertEqual({item["position"] for item in items}, {1, 2, 3})
        self.assertEqual(
            {item["checkpoint_name"] for item in items}, {"Старт", "Середина", "Финиш"}
        )

        # Блок 1: история участия — запись person-centric по финишированию.
        history = self.client.get(f"{API}/participants/history", headers=self.owner)
        self.assertEqual(history.status_code, 200)
        data = history.json()
        self.assertEqual(data["total"], 1)
        record = data["history"][0]
        self.assertEqual(record["source"], "current")
        self.assertEqual(record["year"], 2026)
        self.assertEqual(record["route_name"], "Десять километров")
        self.assertEqual(record["distance"], 10.0)
        self.assertEqual(record["surname"], "Иванов")
        self.assertEqual(record["name"], "Иван")
        self.assertEqual(record["participant_id"], self.p1_id)
        self.assertEqual(record["form_id"], self.p1_form)
        self.assertIsNotNone(record["finished_at"])

        # Фильтр по году.
        old = self.client.get(
            f"{API}/participants/history", params={"year": 2025}, headers=self.owner
        )
        self.assertEqual(old.json()["total"], 0)

    def test_self_scan_flow(self) -> None:
        # Участник стартовал через сканирование маркером.
        self._scan(self.cp1)

        scan = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp2_barcode, "participant_id": self.p1_id},
            headers=self.owner,
        )
        self.assertEqual(scan.status_code, 200, scan.text)
        self.assertEqual(scan.json()["status"], "success")
        self.assertEqual(scan.json()["checkpoint_name"], "Середина")

        repeat = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp2_barcode, "participant_id": self.p1_id},
            headers=self.owner,
        )
        self.assertEqual(repeat.json()["status"], "already_passed")

        # Чужая запись участника.
        stranger_id = add_user(self.factory, "stranger")
        foreign = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp3_barcode, "participant_id": self.p1_id},
            headers=token_for(stranger_id),
        )
        self.assertEqual(foreign.status_code, 403)

        # До старта отметка запрещена.
        _, _ = add_participant(
            self.factory, self.route_id, surname="Новичков", name="Никита",
            user_id=self.owner_id, payment_status="paid",
        )
        # Найдём id второй записи через /participants/my.
        listing = self.client.get(f"{API}/participants/my", headers=self.owner).json()
        not_started_id = next(
            item["id"] for item in listing["participants"] if item["surname"] == "Новичков"
        )
        before_start = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp1_barcode, "participant_id": not_started_id},
            headers=self.owner,
        )
        self.assertEqual(before_start.status_code, 409)

        unknown_cp = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": "C2026-ghost", "participant_id": self.p1_id},
            headers=self.owner,
        )
        self.assertEqual(unknown_cp.status_code, 404)

        unknown_participant = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp1_barcode, "participant_id": 999999},
            headers=self.owner,
        )
        self.assertEqual(unknown_participant.status_code, 404)

    def test_admin_can_scan_foreign_participant_via_self(self) -> None:
        admin = token_for(add_user(self.factory, "adm", role="admin"))
        self._scan(self.cp1)
        scan = self.client.post(
            f"{API}/scans/self",
            json={"checkpoint_barcode": self.cp2_barcode, "participant_id": self.p1_id},
            headers=admin,
        )
        self.assertEqual(scan.status_code, 200)


# ---------------------------------------------------------------------------
# US10 и блок 2: непрерывная статистика организатора
# ---------------------------------------------------------------------------


class OrganizerStatsTests(unittest.TestCase):
    """Пункт 10 сценария: зарегистрированы / оплатили / стартовали /
    финишировали / на маршруте, плюс списки участников организатора."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.route_a = add_route(self.factory, name="Десять километров", distance=10.0)
        self.route_b = add_route(
            self.factory, name="Пять километров 2025", distance=5.0, year=2025
        )
        self.cp_a1 = add_checkpoint(self.factory, self.route_a, 1, name="Старт A")
        self.cp_a2 = add_checkpoint(self.factory, self.route_a, 2, name="Финиш A")
        self.cp_b1 = add_checkpoint(self.factory, self.route_b, 1, name="Старт B")

        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))

        # a1: оплатил, стартовал, финишировал.
        self.a1, _ = add_participant(
            self.factory, self.route_a, surname="Финишов", name="Фёдор",
            payment_status="paid", has_started=True, has_finished=True,
            started_at=datetime(2026, 5, 1, 10, 0, 0),
            finished_at=datetime(2026, 5, 1, 12, 0, 0),
        )
        # a2: оплатил, стартовал, ещё идёт.
        self.a2, _ = add_participant(
            self.factory, self.route_a, surname="Путников", name="Пётр",
            payment_status="paid", has_started=True,
            started_at=datetime(2026, 5, 1, 10, 30, 0),
        )
        # a3: зарегистрирован, не оплатил.
        self.a3, _ = add_participant(
            self.factory, self.route_a, surname="Ожиданов", name="Олег",
        )
        # b1: прошлогодняя запись.
        self.b1, _ = add_participant(
            self.factory, self.route_b, surname="Архивов", name="Артём",
        )

        # a1 прошёл оба КП, a2 — только стартовый.
        async def seed_passes() -> None:
            async with self.factory() as session:
                session.add(
                    CheckpointPass(
                        checkpoint_id=self.cp_a1, participant_id=self.a1,
                        passed_at=datetime(2026, 5, 1, 10, 0, 0),
                    )
                )
                session.add(
                    CheckpointPass(
                        checkpoint_id=self.cp_a2, participant_id=self.a1,
                        passed_at=datetime(2026, 5, 1, 12, 0, 0),
                    )
                )
                session.add(
                    CheckpointPass(
                        checkpoint_id=self.cp_a1, participant_id=self.a2,
                        passed_at=datetime(2026, 5, 1, 10, 30, 0),
                    )
                )
                await session.commit()

        asyncio.run(seed_passes())

    def test_stats_totals_and_breakdown(self) -> None:
        stats = self.client.get(f"{API}/organizer/stats", headers=self.organizer)
        self.assertEqual(stats.status_code, 200, stats.text)
        data = stats.json()

        self.assertEqual(
            data["totals"],
            {
                "registered": 4,
                "paid": 2,
                "started": 2,
                "finished": 1,
                "on_route": 1,
            },
        )

        by_name = {route["route_name"]: route for route in data["routes"]}
        self.assertEqual(by_name["Десять километров"]["registered"], 3)
        self.assertEqual(by_name["Десять километров"]["finished"], 1)
        self.assertEqual(by_name["Пять километров 2025"]["registered"], 1)

        checkpoint_passes = {cp["name"]: cp["passed"] for cp in data["checkpoints"]}
        self.assertEqual(checkpoint_passes["Старт A"], 2)
        self.assertEqual(checkpoint_passes["Финиш A"], 1)
        self.assertEqual(checkpoint_passes["Старт B"], 0)

    def test_stats_filters(self) -> None:
        year_2025 = self.client.get(
            f"{API}/organizer/stats", params={"year": 2025}, headers=self.organizer
        ).json()
        self.assertEqual(year_2025["totals"]["registered"], 1)
        route_names = {route["route_name"] for route in year_2025["routes"]}
        self.assertEqual(route_names, {"Пять километров 2025"})

        route_a = self.client.get(
            f"{API}/organizer/stats", params={"route_id": self.route_a},
            headers=self.organizer,
        ).json()
        self.assertEqual(route_a["totals"]["registered"], 3)
        self.assertEqual(route_a["totals"]["on_route"], 1)

        missing = self.client.get(
            f"{API}/organizer/stats", params={"route_id": 999999}, headers=self.organizer
        )
        self.assertEqual(missing.status_code, 404)

    def test_stats_requires_organizer_role(self) -> None:
        marker = token_for(add_user(self.factory, "marker1", role="marker"))
        self.assertEqual(
            self.client.get(f"{API}/organizer/stats", headers=marker).status_code,
            403,
        )
        user = token_for(add_user(self.factory, "plain1"))
        self.assertEqual(
            self.client.get(f"{API}/organizer/participants", headers=user).status_code,
            403,
        )

    def test_participants_list_filters(self) -> None:
        paid = self.client.get(
            f"{API}/organizer/participants",
            params={"payment_status": "paid"},
            headers=self.organizer,
        ).json()
        self.assertEqual(paid["total"], 2)
        self.assertEqual({item["surname"] for item in paid["participants"]}, {"Финишов", "Путников"})

        started = self.client.get(
            f"{API}/organizer/participants",
            params={"has_started": "true"},
            headers=self.organizer,
        ).json()
        self.assertEqual(started["total"], 2)

        not_started = self.client.get(
            f"{API}/organizer/participants",
            params={"has_started": "false"},
            headers=self.organizer,
        ).json()
        self.assertEqual(not_started["total"], 2)

        by_route = self.client.get(
            f"{API}/organizer/participants",
            params={"route_id": self.route_b},
            headers=self.organizer,
        ).json()
        self.assertEqual(by_route["total"], 1)
        self.assertEqual(by_route["participants"][0]["surname"], "Архивов")

        search = self.client.get(
            f"{API}/organizer/participants",
            params={"search": "Финиш"},
            headers=self.organizer,
        ).json()
        self.assertEqual(search["total"], 1)
        self.assertEqual(search["participants"][0]["name"], "Фёдор")

        page = self.client.get(
            f"{API}/organizer/participants",
            params={"limit": 2, "offset": 2},
            headers=self.organizer,
        ).json()
        self.assertEqual(page["total"], 4)
        self.assertEqual(len(page["participants"]), 2)


# ---------------------------------------------------------------------------
# Блок 3: админка — пользователи, роли, блокировка
# ---------------------------------------------------------------------------


class AdminUserManagementTests(unittest.TestCase):
    """Блок 3: список пользователей, смена ролей, блокировка аккаунтов."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.admin1_id = add_user(self.factory, "admin1", role="admin")
        self.admin2_id = add_user(self.factory, "admin2", role="admin")
        self.organizer_id = add_user(self.factory, "org1", role="organizer")
        self.plain_id = add_user(self.factory, "plain1")
        self.marker_id = add_user(self.factory, "marker1", role="marker")

        self.admin1 = token_for(self.admin1_id)
        self.admin2 = token_for(self.admin2_id)
        self.organizer = token_for(self.organizer_id)
        self.plain = token_for(self.plain_id)

    def test_users_list_visibility(self) -> None:
        as_organizer = self.client.get(f"{API}/admin/users", headers=self.organizer)
        self.assertEqual(as_organizer.status_code, 200)
        usernames = {item["username"] for item in as_organizer.json()["users"]}
        self.assertEqual(usernames, {"org1", "plain1", "marker1"})  # без админов

        as_admin = self.client.get(f"{API}/admin/users", headers=self.admin1)
        self.assertEqual(
            {item["username"] for item in as_admin.json()["users"]},
            {"admin1", "admin2", "org1", "plain1", "marker1"},
        )

        search = self.client.get(
            f"{API}/admin/users", params={"search": "marker"}, headers=self.admin1
        ).json()
        self.assertEqual(search["total"], 1)

    def test_roles_catalog(self) -> None:
        organizer_roles = self.client.get(f"{API}/admin/users/roles", headers=self.organizer)
        self.assertEqual(organizer_roles.status_code, 200)
        values = {item["value"] for item in organizer_roles.json()["roles"]}
        self.assertEqual(values, {"user", "typist", "registrar", "marker", "organizer"})
        self.assertNotIn("admin", values)

        admin_values = {
            item["value"]
            for item in self.client.get(f"{API}/admin/users/roles", headers=self.admin1).json()["roles"]
        }
        self.assertEqual(admin_values, {"user", "typist", "registrar", "marker", "organizer", "admin"})

    def test_role_change_rules(self) -> None:
        # Организатор повышает обычного пользователя до маркера.
        promote = self.client.patch(
            f"{API}/admin/users/{self.plain_id}/role",
            json={"role": "marker"},
            headers=self.organizer,
        )
        self.assertEqual(promote.status_code, 200)
        self.assertEqual(promote.json()["role"], "marker")

        # Организатор не трогает администраторов и не назначает админов.
        touch_admin = self.client.patch(
            f"{API}/admin/users/{self.admin1_id}/role",
            json={"role": "user"},
            headers=self.organizer,
        )
        self.assertEqual(touch_admin.status_code, 403)

        grant_admin = self.client.patch(
            f"{API}/admin/users/{self.plain_id}/role",
            json={"role": "admin"},
            headers=self.organizer,
        )
        self.assertEqual(grant_admin.status_code, 403)

        # Смена собственной роли запрещена.
        self_change = self.client.patch(
            f"{API}/admin/users/{self.admin1_id}/role",
            json={"role": "organizer"},
            headers=self.admin1,
        )
        self.assertEqual(self_change.status_code, 409)

        # Неизвестный пользователь.
        missing = self.client.patch(
            f"{API}/admin/users/999999/role",
            json={"role": "user"},
            headers=self.admin1,
        )
        self.assertEqual(missing.status_code, 404)

        # Обычный пользователь не меняет роли.
        self.assertEqual(
            self.client.patch(
                f"{API}/admin/users/{self.plain_id}/role",
                json={"role": "user"},
                headers=self.plain,
            ).status_code,
            403,
        )

    def test_block_and_unblock_account(self) -> None:
        block = self.client.patch(
            f"{API}/admin/users/{self.plain_id}/status",
            json={"is_active": False},
            headers=self.admin1,
        )
        self.assertEqual(block.status_code, 200)
        self.assertFalse(block.json()["is_active"])

        # Заблокированный аккаунт отбивается на каждом запросе (401).
        me = self.client.get(f"{API}/auth/me", headers=self.plain)
        self.assertEqual(me.status_code, 401)

        # Организатор не управляет активностью.
        forbidden = self.client.patch(
            f"{API}/admin/users/{self.plain_id}/status",
            json={"is_active": True},
            headers=self.organizer,
        )
        self.assertEqual(forbidden.status_code, 403)

        unblock = self.client.patch(
            f"{API}/admin/users/{self.plain_id}/status",
            json={"is_active": True},
            headers=self.admin1,
        )
        self.assertEqual(unblock.status_code, 200)
        self.assertTrue(unblock.json()["is_active"])

        me_again = self.client.get(f"{API}/auth/me", headers=self.plain)
        self.assertEqual(me_again.status_code, 200)

    def test_last_admin_protection(self) -> None:
        # Остаются два активных администратора: одного заблокировать можно.
        block_admin1 = self.client.patch(
            f"{API}/admin/users/{self.admin1_id}/status",
            json={"is_active": False},
            headers=self.admin2,
        )
        self.assertEqual(block_admin1.status_code, 200)

        # Блокировка последнего активного администратора запрещена.
        last = self.client.patch(
            f"{API}/admin/users/{self.admin2_id}/status",
            json={"is_active": False},
            headers=self.admin2,
        )
        self.assertEqual(last.status_code, 409)

        missing = self.client.patch(
            f"{API}/admin/users/999999/status",
            json={"is_active": False},
            headers=self.admin2,
        )
        self.assertEqual(missing.status_code, 404)
