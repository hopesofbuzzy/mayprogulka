"""Тесты на известные дефекты бэкенда (пока не исправлены).

Каждый тест проверяет ПРАВИЛЬНОЕ ожидаемое поведение и помечен
``@unittest.expectedFailure``:

* пока дефект не исправлен, тест падает «ожидаемо» — набор остаётся
  зелёным, но в выводе прогона видны «expected failures=N»;
* когда дефект исправят, тест пройдёт и попадёт в «unexpected
  successes» — весь прогон станет FAILED (проверено на Python 3.14:
  ``wasSuccessful()`` учитывает unexpected successes). Это сигнал
  снять декоратор и перевернуть тест в обычный.

Отслеживаемые дефекты (отчёт по e2e-аудиту от 2026-12-23):

1. Бумажная анкета создаётся с ``has_started=True``, поэтому правка
   ``PUT /typist/paper-form/{id}`` всегда 409 — а сценарий «правка
   анкеты до старта» (wiki, п. 4) описывает её как доступную.
2. ``POST /registrar/issue-card`` в ветке ``issued`` возвращает
   ``barcode=None``, даже если карта уже привязана к участнику
   (в ветке ``already_started`` barcode возвращается).
3. ``POST /participants/register`` не проверяет ``route.is_active`` —
   можно зарегистрироваться на архивный маршрут.
4. ``ilike``-поиск не находит кириллицу в другом регистре (``LOWER()``
   в SQLite ASCII-only): запрос «иванов» не находит «Иванов».
5. ``POST /auth/login`` не проверяет ``is_active``: заблокированный
   аккаунт успешно получает токен (дальнейшие запросы дают 401).

NOTE: при исправлении дефекта 1 также обновить тесты
``PaperFormAndMatchTests.test_paper_form_created_paid`` и
``PaperFormAndMatchTests.test_paper_form_update_is_blocked_after_start``
— в них текущее поведение закреплено с пометкой NOTE.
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
    """Дефекты зафиксированы как ожидаемые провалы; см. докстринг модуля."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)

    # --- Дефект 1: правка бумажной анкеты до старта -------------------

    @unittest.expectedFailure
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

    # --- Дефект 2: barcode в ответе issue-card ------------------------

    @unittest.expectedFailure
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

    # --- Дефект 3: регистрация на неактивный маршрут ------------------

    @unittest.expectedFailure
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
        # Архивный маршрут недоступен для регистрации; точный код (404 или
        # 409) остаётся за решением при исправлении.
        self.assertGreaterEqual(response.status_code, 400)
        self.assertLess(response.status_code, 500)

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

    # --- Дефект 5: вход заблокированного аккаунта ---------------------

    @unittest.expectedFailure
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
