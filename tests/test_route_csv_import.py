"""Проверки CSV-импорта маршрутов и контрольных пунктов."""

from __future__ import annotations

import unittest

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from mayprogulka.database.database import Base
from mayprogulka.database.models import (
    Checkpoint,
    CheckpointPositions,
    Route,
)
from mayprogulka.routes.v1.checkpoints.service import CheckpointService
from mayprogulka.routes.v1.organizer.csv_service import (
    CHECKPOINT_CSV_TEMPLATE,
    ROUTE_CSV_TEMPLATE,
    CheckpointCsvImportService,
    RouteCsvImportService,
)
from mayprogulka.routes.v1.routes.service import RouteService


class RouteCsvImportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.session_factory = async_sessionmaker(
            self.engine, expire_on_commit=False
        )
        self.db = self.session_factory()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def test_route_template_import_and_idempotency(self) -> None:
        content = ROUTE_CSV_TEMPLATE.encode("utf-8")
        result = await RouteCsvImportService.import_csv(self.db, content)
        self.assertEqual(result.created, 2)
        self.assertEqual(result.errors, [])

        routes = (await self.db.execute(select(Route))).scalars().all()
        self.assertEqual(len(routes), 2)
        codes = {route.code for route in routes}
        self.assertEqual(codes, {"may-2026-10km", "may-2026-5km"})

        again = await RouteCsvImportService.import_csv(self.db, content)
        self.assertEqual(again.created, 0)
        self.assertEqual(again.skipped, 2)

    async def test_route_csv_validation_errors_are_reported(self) -> None:
        content = (
            "code,year,name,distance,description,is_active\n"
            "bad-route,2026,Плохой маршрут,abc,,\n"
            "good-route,2026,Хороший маршрут,7.5,Описание,true\n"
        ).encode("utf-8")
        result = await RouteCsvImportService.import_csv(self.db, content)
        self.assertEqual(result.created, 1)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].row, 2)

    async def test_checkpoint_template_links_many_to_many(self) -> None:
        await RouteCsvImportService.import_csv(
            self.db, ROUTE_CSV_TEMPLATE.encode("utf-8")
        )
        result = await CheckpointCsvImportService.import_csv(
            self.db, CHECKPOINT_CSV_TEMPLATE.encode("utf-8")
        )
        self.assertEqual(result.created, 2)
        self.assertEqual(result.linked, 4)
        self.assertEqual(result.errors, [])

        checkpoints = (await self.db.execute(select(Checkpoint))).scalars().all()
        self.assertEqual(len(checkpoints), 2)
        self.assertEqual({cp.code for cp in checkpoints}, {"start", "finish"})

        links_count = (
            await self.db.execute(select(func.count(CheckpointPositions.id)))
        ).scalar_one()
        self.assertEqual(links_count, 4)

        routes = (await self.db.execute(select(Route))).scalars().all()
        for route in routes:
            route_checkpoints = await CheckpointService.get_by_route(
                self.db, route.id
            )
            self.assertEqual(len(route_checkpoints), 2)
            self.assertEqual(
                [cp.code for cp in route_checkpoints], ["start", "finish"]
            )
            self.assertTrue(
                all(cp.route_id == route.id for cp in route_checkpoints)
            )

        again = await CheckpointCsvImportService.import_csv(
            self.db, CHECKPOINT_CSV_TEMPLATE.encode("utf-8")
        )
        self.assertEqual(again.created, 0)
        self.assertEqual(again.linked, 0)
        self.assertEqual(again.skipped, 4)

    async def test_checkpoint_csv_requires_existing_unambiguous_route(self) -> None:
        await RouteCsvImportService.import_csv(
            self.db, ROUTE_CSV_TEMPLATE.encode("utf-8")
        )
        content = (
            "route_code,route_year,route_name,position,checkpoint_code,"
            "name,address,coordinates\n"
            "unknown,2026,Неизвестный,1,cp1,КП 1,Адрес,55.75,37.61\n"
            "may-2026-10km,2026,Майская прогулка — 10 км,1,cp2,КП 2,Адрес,55.75,37.61\n"
        ).encode("utf-8")
        result = await CheckpointCsvImportService.import_csv(self.db, content)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.linked, 1)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0]["row"], 2)

    async def test_geojson_export_contains_route_and_checkpoints(self) -> None:
        await RouteCsvImportService.import_csv(
            self.db, ROUTE_CSV_TEMPLATE.encode("utf-8")
        )
        await CheckpointCsvImportService.import_csv(
            self.db, CHECKPOINT_CSV_TEMPLATE.encode("utf-8")
        )
        route = (
            await self.db.execute(
                select(Route).where(Route.code == "may-2026-10km")
            )
        ).scalar_one()
        geojson = await RouteService.build_geojson(self.db, route.id)
        self.assertEqual(geojson["type"], "FeatureCollection")
        types = [feature["geometry"]["type"] for feature in geojson["features"]]
        self.assertIn("LineString", types)
        self.assertEqual(types.count("Point"), 2)


if __name__ == "__main__":
    unittest.main()
