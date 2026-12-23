"""Регрессионные тесты дефектов из e2e-аудита от 2026-12-23.

История: дефекты фиксировались как ``@unittest.expectedFailure`` — тест
на ПРАВИЛЬНОЕ поведение падал «ожидаемо», пока дефект не чинили, а при
починке попадал в «unexpected successes» (прогон краснел — сигнал
снять декоратор). Исправленные дефекты переведены в обычные
регрессионные тесты; ожидаемый провал остался только у поиска.

1. [ИСПРАВЛЕН] Бумажная анкета больше не создаётся с ``has_started=True``:
   ввод анкеты не считается стартом (старт — выдача карты регистратором
   или скан), правка ``PUT /typist/paper-form/{id}`` до старта работает.
2. [ИСПРАВЛЕН] ``POST /registrar/issue-card`` в ветке ``issued``
   возвращает barcode уже привязанной карты (как и ``already_started``).
3. [ИСПРАВЛЕН] ``POST /participants/register`` отклоняет неактивный
   маршрут (400, зеркально наборщику).
4. [НЕ ИСПРАВЛЕН] ``ilike``-поиск не находит кириллицу в другом регистре
   (``LOWER()`` в SQLite ASCII-only): запрос «иванов» не находит
   «Иванов». Тест остаётся expectedFailure.
5. [ИСПРАВЛЕН] ``POST /auth/login`` отклоняет заблокированный аккаунт
   (401), свежий токен не выдаётся.
"""

from __future__ import annotations

import unittest

from tests.e2e_utils import (
    API,
    TEST_PASSWORD,
    add_map,
    add_participant,
    add_route,
    add_user,
    make_client,
    token_for,
)


class KnownBugsTests(unittest.TestCase):
    """Регрессионные тесты исправленных дефектов + один ожидаемый провал."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)

    # --- Дефект 1 (исправлен): правка бумажной анкеты до старта -------

    def test_paper_form_can_be_edited_before_start(self) -> None:
        route_id = add_route(self.factory, name="Семь километров")
        typist = token_for(add_user(self.factory, "typist1", role="typist"))
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))

        created = self.client.post(
            f"{API}/typist/paper-form",
            json={
                "route_id": route_id,
                "surname": "Сидоров",
                "name": "Сидор",
                "date_of_birth": "1985-03-15",
                "gender": "male",
                "phone_number": "+70000000002",
                "email": "sidorov@example.com",
            },
            headers=typist,
        )
        self.assertEqual(created.status_code, 201)
        participant_id = created.json()["participant_id"]
        form_id = created.json()["form_id"]

        # Правильное поведение: ввод анкеты не считается стартом.
        form = self.client.get(f"{API}/registrar/forms/{form_id}", headers=registrar)
        self.assertFalse(form.json()["has_started"])

        # Правка до старта должна работать.
        updated = self.client.put(
            f"{API}/typist/paper-form/{participant_id}",
            json={"surname": "Сидоров-Исправленный"},
            headers=typist,
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["form_id"], form_id)

    # --- Дефект 2 (исправлен): barcode в ответе issue-card ------------

    def test_issue_card_returns_bound_barcode(self) -> None:
        route_id = add_route(self.factory, name="Пять километров")
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        participant_id, form_id = add_participant(
            self.factory, route_id, payment_status="paid"
        )
        barcode = add_map(self.factory, participant_id=participant_id)

        issued = self.client.post(
            f"{API}/registrar/issue-card",
            json={"form_id": form_id},
            headers=registrar,
        )
        self.assertEqual(issued.status_code, 200)
        self.assertEqual(issued.json()["status"], "issued")
        # Регистратору нужен номер выданной карты прямо в ответе.
        self.assertEqual(issued.json()["barcode"], barcode)

    # --- Дефект 3 (исправлен): регистрация на неактивный маршрут ------

    def test_register_rejects_inactive_route(self) -> None:
        route_id = add_route(self.factory, name="Архивный маршрут", is_active=False)
        user = token_for(add_user(self.factory, "owner1"))

        response = self.client.post(
            f"{API}/participants/register",
            json={
                "participants": [
                    {
                        "surname": "Иванов",
                        "name": "Иван",
                        "route_id": route_id,
                        "date_of_birth": "1990-01-01",
                        "gender": "male",
                        "email": "ivanov@example.com",
                        "phone_number": "+70000000001",
                    }
                ]
            },
            headers=user,
        )
        # Архивный маршрут недоступен для регистрации; сервер отвечает
        # 400 (зеркально вводу анкеты наборщиком).
        self.assertEqual(response.status_code, 400)

    # --- Дефект 4: кириллица в поиске не зависит от регистра ----------

    @unittest.expectedFailure
    def test_search_finds_cyrillic_in_any_case(self) -> None:
        route_id = add_route(self.factory, name="Пять километров")
        registrar = token_for(add_user(self.factory, "reg1", role="registrar"))
        # Email намеренно ASCII: иначе совпадение найдётся по email,
        # который сид-хелпер строит из фамилии в нижнем регистре, и тест
        # не проверит регистронезависимость поиска по ФИО.
        add_participant(
            self.factory,
            route_id,
            surname="Иванов",
            name="Иван",
            email="ivan@example.com",
            payment_status="paid",
        )

        found = self.client.get(
            f"{API}/registrar/search", params={"query": "иванов"}, headers=registrar
        )
        self.assertEqual(found.status_code, 200)
        # Запрос в нижнем регистре находит «Иванов».
        self.assertEqual(found.json()["total"], 1)

        organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        organizer_search = self.client.get(
            f"{API}/organizer/participants", params={"search": "иван"}, headers=organizer
        )
        self.assertEqual(organizer_search.json()["total"], 1)

    # --- Дефект 5 (исправлен): вход заблокированного аккаунта ---------

    def test_login_rejects_blocked_account(self) -> None:
        user_id = add_user(self.factory, "blocked1")
        admin = token_for(add_user(self.factory, "admin1", role="admin"))

        blocked = self.client.patch(
            f"{API}/admin/users/{user_id}/status",
            json={"is_active": False},
            headers=admin,
        )
        self.assertEqual(blocked.status_code, 200)

        # Заблокированный не должен получать свежий токен.
        response = self.client.post(
            f"{API}/auth/login",
            json={"username": "blocked1", "password": TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, 401)
