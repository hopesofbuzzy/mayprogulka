"""E2E-тесты каталога организатора/администратора: маршруты, КП, карты,
маркеры, CSV-импорт и загрузка медиа.

Дополнение к test_e2e_user_story.py: проверяет административный контур
(control_panel) поверх HTTP. Реальная база не используется
(см. tests/e2e_utils.py).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from uuid import uuid4

from mayprogulka.database.models import CheckpointPass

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


class RoutesCatalogTests(unittest.TestCase):
    """Маршруты: публичный список, admin CRUD, GeoJSON."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))

    def test_public_list_does_not_require_auth(self) -> None:
        add_route(self.factory, name="Десять километров", distance=10.0)
        add_route(self.factory, name="Пять километров", distance=5.0, year=2025)

        response = self.client.get(f"{API}/routes")
        self.assertEqual(response.status_code, 200)
        names = [route["name"] for route in response.json()["routes"]]
        self.assertEqual(names, ["Десять километров", "Пять километров"])  # год по убыванию

    def test_admin_route_crud(self) -> None:
        created = self.client.post(
            f"{API}/admin/routes",
            json={
                "year": 2026,
                "name": "Семь километров",
                "distance": 7.5,
                "description": "Парк",
                "code": "may-2026-7km",
            },
            headers=self.admin,
        )
        self.assertEqual(created.status_code, 201, created.text)
        route = created.json()
        self.assertTrue(route["is_active"])
        self.assertEqual(route["code"], "may-2026-7km")
        route_id = route["id"]

        # Организатор не создаёт и не удаляет маршруты.
        self.assertEqual(
            self.client.post(
                f"{API}/admin/routes",
                json={"year": 2026, "name": "X", "distance": 1.0},
                headers=self.organizer,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"{API}/admin/routes/{route_id}", headers=self.organizer).status_code,
            403,
        )

        # Частичное обновление.
        updated = self.client.put(
            f"{API}/admin/routes/{route_id}",
            json={"description": "Новый парк", "is_active": False},
            headers=self.admin,
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["description"], "Новый парк")
        self.assertFalse(updated.json()["is_active"])
        self.assertEqual(updated.json()["name"], "Семь километров")  # не тронуто

        unknown = self.client.put(
            f"{API}/admin/routes/999999", json={"name": "X"}, headers=self.admin
        )
        self.assertEqual(unknown.status_code, 404)

        # Удаление свободного маршрута.
        deleted = self.client.delete(f"{API}/admin/routes/{route_id}", headers=self.admin)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(
            self.client.get(f"{API}/routes/999999/geojson", headers=self.admin).status_code,
            404,
        )

    def test_delete_route_with_participants_returns_conflict(self) -> None:
        route_id = add_route(self.factory, name="Занятый маршрут")
        add_participant(self.factory, route_id)

        response = self.client.delete(f"{API}/admin/routes/{route_id}", headers=self.admin)
        self.assertEqual(response.status_code, 409)

    def test_geojson_export(self) -> None:
        route_id = add_route(
            self.factory, name="Десять километров", distance=10.0, code="may-2026-10km"
        )
        add_checkpoint(
            self.factory, route_id, 1, name="Старт",
            coordinates="55.75,37.61", barcode="C2026-start",
        )
        add_checkpoint(
            self.factory, route_id, 2, name="Финиш",
            coordinates="55.77,37.65", barcode="C2026-finish",
        )

        geojson = self.client.get(f"{API}/routes/{route_id}/geojson")
        self.assertEqual(geojson.status_code, 200)
        data = geojson.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(data["properties"]["route_id"], route_id)
        self.assertEqual(data["properties"]["code"], "may-2026-10km")

        # Первая фича — линия маршрута (когда точек не меньше двух).
        self.assertEqual(data["features"][0]["geometry"]["type"], "LineString")
        points = [f for f in data["features"] if f["geometry"]["type"] == "Point"]
        self.assertEqual(len(points), 2)
        # GeoJSON хранит координаты как [lon, lat].
        self.assertEqual(points[0]["geometry"]["coordinates"], [37.61, 55.75])
        self.assertEqual(points[0]["properties"]["barcode"], "C2026-start")
        self.assertEqual(points[1]["geometry"]["coordinates"], [37.65, 55.77])

        # КП с некорректными координатами молча пропускается.
        broken_route = add_route(self.factory, name="Сломанные координаты")
        add_checkpoint(self.factory, broken_route, 1, coordinates="не координаты")
        broken = self.client.get(f"{API}/routes/{broken_route}/geojson").json()
        self.assertEqual(broken["features"], [])


class CheckpointsCatalogTests(unittest.TestCase):
    """Контрольные пункты: публичный список, admin CRUD, позиции."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        self.route_id = add_route(self.factory, name="Десять километров")
        self.other_route_id = add_route(self.factory, name="Пять километров")

    def test_public_list_requires_route_id(self) -> None:
        missing = self.client.get(f"{API}/checkpoints")
        self.assertEqual(missing.status_code, 422)

        add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        response = self.client.get(f"{API}/checkpoints", params={"route_id": self.route_id})
        self.assertEqual(response.status_code, 200)
        items = response.json()["checkpoints"]
        self.assertEqual([item["position"] for item in items], [1, 2])
        self.assertTrue(all(item["barcode"].startswith("C2026-") for item in items))

        # Несуществующий маршрут: пустой список (существование не проверяется).
        empty = self.client.get(f"{API}/checkpoints", params={"route_id": 999999})
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["checkpoints"], [])

    def test_admin_create_assigns_next_position(self) -> None:
        first = self.client.post(
            f"{API}/admin/checkpoints",
            json={
                "route_id": self.route_id,
                "name": "Старт",
                "address": "Площадь",
                "coordinates": "55.75,37.61",
                "code": "start",
            },
            headers=self.admin,
        )
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["position"], 1)
        self.assertEqual(first.json()["code"], "start")

        second = self.client.post(
            f"{API}/admin/checkpoints",
            json={
                "route_id": self.route_id,
                "name": "Финиш",
                "address": "Площадь",
                "coordinates": "55.77,37.65",
            },
            headers=self.admin,
        )
        self.assertEqual(second.json()["position"], 2)

    def test_admin_batch_creates_in_order(self) -> None:
        add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        response = self.client.post(
            f"{API}/admin/checkpoints/batch",
            json={
                "route_id": self.route_id,
                "checkpoints": [
                    {"name": "Родник", "address": "Лес", "coordinates": "55.76,37.62"},
                    {"name": "Поляна", "address": "Лес", "coordinates": "55.76,37.63"},
                    {"name": "Финиш", "address": "Площадь", "coordinates": "55.77,37.65"},
                ],
            },
            headers=self.admin,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["created_count"], 3)
        self.assertEqual(response.json()["errors"], [])

        positions = [
            item["position"]
            for item in self.client.get(
                f"{API}/checkpoints", params={"route_id": self.route_id}
            ).json()["checkpoints"]
        ]
        self.assertEqual(positions, [1, 2, 3, 4])

    def test_admin_update_move_and_conflict(self) -> None:
        target = self.client.post(
            f"{API}/admin/checkpoints",
            json={"route_id": self.route_id, "name": "КП", "address": "А", "coordinates": "55.75,37.61"},
            headers=self.admin,
        ).json()
        add_checkpoint(self.factory, self.other_route_id, 1, name="Занято")

        # Перенос на свободную позицию.
        moved = self.client.put(
            f"{API}/admin/checkpoints/{target['id']}",
            json={"route_id": self.other_route_id, "position": 2},
            headers=self.admin,
        )
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()["route_id"], self.other_route_id)
        self.assertEqual(moved.json()["position"], 2)

        # Позиция занята другим КП.
        conflict = self.client.put(
            f"{API}/admin/checkpoints/{target['id']}",
            json={"position": 1},
            headers=self.admin,
        )
        self.assertEqual(conflict.status_code, 409)

        unknown_route = self.client.put(
            f"{API}/admin/checkpoints/{target['id']}",
            json={"route_id": 999999},
            headers=self.admin,
        )
        self.assertEqual(unknown_route.status_code, 404)

        # Явный null не затирает текстовые поля (exclude_unset + не-None).
        keep = self.client.put(
            f"{API}/admin/checkpoints/{target['id']}",
            json={"name": None},
            headers=self.admin,
        )
        self.assertEqual(keep.json()["name"], "КП")

        missing = self.client.put(
            f"{API}/admin/checkpoints/999999", json={"name": "X"}, headers=self.admin
        )
        self.assertEqual(missing.status_code, 404)

    def test_delete_guards(self) -> None:
        checkpoint_id = add_checkpoint(self.factory, self.route_id, 1, name="Старт")

        missing = self.client.delete(f"{API}/admin/checkpoints/999999", headers=self.admin)
        self.assertEqual(missing.status_code, 404)

        # КП с отметками не удаляется.
        participant_id, _ = add_participant(self.factory, self.route_id)

        async def seed_pass() -> None:
            async with self.factory() as session:
                session.add(
                    CheckpointPass(
                        checkpoint_id=checkpoint_id,
                        participant_id=participant_id,
                        passed_at=datetime(2026, 5, 1, 10, 0, 0),
                    )
                )
                await session.commit()

        asyncio.run(seed_pass())

        guarded = self.client.delete(
            f"{API}/admin/checkpoints/{checkpoint_id}", headers=self.admin
        )
        self.assertEqual(guarded.status_code, 403)

        # Чистый КП удаляется.
        clean = add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        deleted = self.client.delete(f"{API}/admin/checkpoints/{clean}", headers=self.admin)
        self.assertEqual(deleted.status_code, 204)


class OrganizerMarkersTests(unittest.TestCase):
    """Маркёры: списки, назначения КП, права организатора."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        self.route_id = add_route(self.factory, name="Десять километров")
        self.cp1 = add_checkpoint(self.factory, self.route_id, 1, name="Старт")
        self.cp2 = add_checkpoint(self.factory, self.route_id, 2, name="Финиш")
        self.marker_id = add_user(self.factory, "marker1", role="marker")
        self.plain_id = add_user(self.factory, "plain1")

    def test_markers_list_with_counts(self) -> None:
        assign(self.factory, self.marker_id, self.cp1)
        assign(self.factory, self.marker_id, self.cp2)

        response = self.client.get(f"{API}/organizer/markers", headers=self.organizer)
        self.assertEqual(response.status_code, 200)
        markers = response.json()["markers"]
        self.assertEqual(len(markers), 1)
        self.assertEqual(markers[0]["username"], "marker1")
        self.assertEqual(markers[0]["checkpoints_count"], 2)
        self.assertTrue(markers[0]["is_active"])

    def test_assignments_replace_and_errors(self) -> None:
        assign(self.factory, self.marker_id, self.cp1)

        # Полная замена набора.
        replaced = self.client.put(
            f"{API}/organizer/markers/{self.marker_id}/assignments",
            json={"checkpoint_ids": [self.cp2]},
            headers=self.organizer,
        )
        self.assertEqual(replaced.status_code, 200)
        ids = [cp["checkpoint_id"] for cp in replaced.json()["checkpoints"]]
        self.assertEqual(ids, [self.cp2])

        # Неизвестные КП — 404 со списком.
        unknown = self.client.put(
            f"{API}/organizer/markers/{self.marker_id}/assignments",
            json={"checkpoint_ids": [self.cp1, 999999]},
            headers=self.organizer,
        )
        self.assertEqual(unknown.status_code, 404)
        self.assertIn("999999", unknown.json()["detail"])

        # Не маркер — 400.
        not_marker = self.client.put(
            f"{API}/organizer/markers/{self.plain_id}/assignments",
            json={"checkpoint_ids": [self.cp1]},
            headers=self.organizer,
        )
        self.assertEqual(not_marker.status_code, 400)

        # Неизвестный маркер — 404.
        missing_user = self.client.put(
            f"{API}/organizer/markers/999999/assignments",
            json={"checkpoint_ids": []},
            headers=self.organizer,
        )
        self.assertEqual(missing_user.status_code, 404)

        # Пустой список валиден: снимает все назначения.
        cleared = self.client.put(
            f"{API}/organizer/markers/{self.marker_id}/assignments",
            json={"checkpoint_ids": []},
            headers=self.organizer,
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["checkpoints"], [])

    def test_single_assign_endpoints(self) -> None:
        created = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp1}/assign",
            json={"user_id": self.marker_id},
            headers=self.admin,
        )
        self.assertEqual(created.status_code, 201)
        assignment_id = created.json()["id"]

        duplicate = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp1}/assign",
            json={"user_id": self.marker_id},
            headers=self.admin,
        )
        self.assertEqual(duplicate.status_code, 409)

        not_marker = self.client.post(
            f"{API}/organizer/checkpoints/{self.cp1}/assign",
            json={"user_id": self.plain_id},
            headers=self.admin,
        )
        self.assertEqual(not_marker.status_code, 422)

        removed = self.client.delete(
            f"{API}/organizer/checkpoints/{self.cp1}/assign/{self.marker_id}",
            headers=self.admin,
        )
        self.assertEqual(removed.status_code, 204)

        again = self.client.delete(
            f"{API}/organizer/checkpoints/{self.cp1}/assign/{self.marker_id}",
            headers=self.admin,
        )
        self.assertEqual(again.status_code, 404)

        # Обычный пользователь не управляет маркерами.
        self.assertEqual(
            self.client.get(f"{API}/organizer/markers", headers=token_for(self.plain_id)).status_code,
            403,
        )
        self.assertTrue(assignment_id > 0)


class CsvImportHttpTests(unittest.TestCase):
    """CSV-импорт маршрутов и КП поверх HTTP (шаблоны и мультипарт)."""

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))

    def _get(self, url: str) -> None:
        response = self.client.get(url, headers=self.organizer)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.headers["content-type"])
        self.assertIn("attachment", response.headers["content-disposition"])

    def test_templates_download(self) -> None:
        self._get(f"{API}/organizer/routes/csv-template")
        self._get(f"{API}/organizer/checkpoints/csv-template")

    def test_routes_import_is_idempotent(self) -> None:
        template = self.client.get(
            f"{API}/organizer/routes/csv-template", headers=self.organizer
        ).content
        response = self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("routes.csv", template, "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["errors"], [])

        repeat = self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("routes.csv", template, "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(repeat.json()["created"], 0)
        self.assertEqual(repeat.json()["skipped"], 2)

    def test_checkpoints_import_links_routes(self) -> None:
        routes_template = self.client.get(
            f"{API}/organizer/routes/csv-template", headers=self.organizer
        ).content
        self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("routes.csv", routes_template, "text/csv")},
            headers=self.organizer,
        )
        checkpoints_template = self.client.get(
            f"{API}/organizer/checkpoints/csv-template", headers=self.organizer
        ).content
        response = self.client.post(
            f"{API}/organizer/checkpoints/import-csv",
            files={"file": ("checkpoints.csv", checkpoints_template, "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["linked"], 4)

        repeat = self.client.post(
            f"{API}/organizer/checkpoints/import-csv",
            files={"file": ("checkpoints.csv", checkpoints_template, "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(repeat.json()["created"], 0)
        self.assertEqual(repeat.json()["linked"], 0)
        self.assertEqual(repeat.json()["skipped"], 4)

    def test_import_rejects_bad_files(self) -> None:
        empty = self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("empty.csv", b"", "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(empty.status_code, 400)

        wrong_encoding = self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("bad.csv", "кодировка;2026;Имя;5\n".encode("cp1251"), "text/csv")},
            headers=self.organizer,
        )
        self.assertEqual(wrong_encoding.status_code, 400)

        # Ошибочные строки не прерывают импорт валидных.
        mixed = (
            "code,year,name,distance,description,is_active\n"
            "good,2026,Хороший,5.0,,true\n"
            "bad,2026,Плохой,abc,,\n"
        ).encode("utf-8")
        response = self.client.post(
            f"{API}/organizer/routes/import-csv",
            files={"file": ("mixed.csv", mixed, "text/csv")},
            headers=self.organizer,
        )
        result = response.json()
        self.assertEqual(result["created"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["row"], 3)


class MediaUploadTests(unittest.TestCase):
    """Загрузка карты маршрута и медиа (фото/исходник) в static/.

    Тест переключает рабочую папку во временный каталог, чтобы файлы не
    попадали в репозиторий.
    """

    def setUp(self) -> None:
        self.client, self.factory = make_client(self)
        self.admin = token_for(add_user(self.factory, "admin1", role="admin"))
        self.organizer = token_for(add_user(self.factory, "org1", role="organizer"))
        self.route_id = add_route(self.factory, name="Десять километров")

        self._original_cwd = os.getcwd()
        self._tmp = tempfile.mkdtemp(prefix="e2e_static_")
        os.chdir(self._tmp)
        self.addCleanup(os.chdir, self._original_cwd)
        self.addCleanup(self._cleanup_tmp)

    def _cleanup_tmp(self) -> None:
        import shutil

        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_route_map_upload(self) -> None:
        response = self.client.post(
            f"{API}/routes/{self.route_id}/map",
            files={"file": ("map.png", b"\x89PNG-fake", "image/png")},
            headers=self.admin,
        )
        self.assertEqual(response.status_code, 200, response.text)
        map_url = response.json()["map_url"]
        self.assertTrue(map_url.startswith("/static/maps/route_"))
        self.assertTrue(os.path.isfile(os.path.join(self._tmp, map_url.lstrip("/"))))

        bad_type = self.client.post(
            f"{API}/routes/{self.route_id}/map",
            files={"file": ("virus.exe", b"MZ", "application/x-msdownload")},
            headers=self.admin,
        )
        self.assertEqual(bad_type.status_code, 400)

    def test_route_media_upload(self) -> None:
        response = self.client.post(
            f"{API}/organizer/routes/{self.route_id}/media",
            files={
                "photo": ("photo.png", b"\x89PNG-fake", "image/png"),
                "route_file": ("track.gpx", b"<gpx/>", "application/gpx+xml"),
            },
            headers=self.organizer,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["photo_url"].startswith(f"/static/routes/{self.route_id}/photo_"))
        self.assertTrue(data["route_file_url"].endswith(".gpx"))
        # photo_url дублируется в map_url для совместимости.
        self.assertEqual(data["map_url"], data["photo_url"])
        self.assertTrue(os.path.isfile(os.path.join(self._tmp, data["photo_url"].lstrip("/"))))

        # Ни одного файла — 400.
        nothing = self.client.post(
            f"{API}/organizer/routes/{self.route_id}/media",
            files={},
            headers=self.organizer,
        )
        self.assertEqual(nothing.status_code, 400)

        # Неверный MIME фото — 400.
        bad_photo = self.client.post(
            f"{API}/organizer/routes/{self.route_id}/media",
            files={"photo": ("photo.txt", b"hello", "text/plain")},
            headers=self.organizer,
        )
        self.assertEqual(bad_photo.status_code, 400)

        # Неверное расширение файла маршрута — 400.
        bad_file = self.client.post(
            f"{API}/organizer/routes/{self.route_id}/media",
            files={"route_file": ("track.docx", b"OOXML", "application/vnd.ms-word")},
            headers=self.organizer,
        )
        self.assertEqual(bad_file.status_code, 400)

        missing = self.client.post(
            f"{API}/organizer/routes/999999/media",
            files={"photo": ("photo.png", b"\x89PNG", "image/png")},
            headers=self.organizer,
        )
        self.assertEqual(missing.status_code, 404)

    def test_map_upload_requires_admin(self) -> None:
        self.assertEqual(
            self.client.post(
                f"{API}/routes/{self.route_id}/map",
                files={"file": ("map.png", b"\x89PNG", "image/png")},
                headers=self.organizer,
            ).status_code,
            403,
        )
