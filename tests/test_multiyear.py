# -*- coding: utf-8 -*-
"""Автотест мульти-сезонности: конвейер должен одинаково работать на бланках
разных лет проведения (2026–2030).

Проверяется:
- распознавание полей не деградирует при смене года мероприятия;
- возраст участника считается на год мероприятия (дата 20 мая, день
  рождения 10.08 — значит возраст = год мероприятия - 1991).

Шум генератора бланков зафиксирован через random.seed(), поэтому набор
детерминирован: при падении теста причина в коде конвейера/валидатора,
а не в новом шуме.

Запуск: uv run pytest
"""
import random

import pytest

from ocr_system.mock_filler import create_filled_sample
from ocr_system.pipeline import FormOCRPipeline

TEST_YEARS = [2026, 2027, 2028, 2030]

# Родился 10.08.1990, мероприятие 20 мая — день рождения ещё не наступил.
EXPECTED_AGE = {2026: 35, 2027: 36, 2028: 37, 2030: 39}

DISTANCES = [
    {"label": "50 км (Классика)"},
    {"label": "35 км (Юбилейный)"},
    {"label": "20 км (Озерный)"},
    {"label": "10 км (Семейный)"},
]


@pytest.fixture(scope="module")
def pipeline() -> FormOCRPipeline:
    return FormOCRPipeline()


@pytest.mark.parametrize("year", TEST_YEARS)
def test_multiyear(pipeline: FormOCRPipeline, year: int):
    config = {
        "event_name": "МАЙСКАЯ ПРОГУЛКА",
        "year": year,
        "event_date": f"{year}-05-16",
        "event_date_display": f"16 мая {year} г.",
        "distances": DISTANCES,
    }
    pipeline.config = config
    pipeline.current_year = year
    pipeline.validator.event_year = year

    random.seed(42)  # детерминированный шум заполнения бланка
    img = create_filled_sample(
        "ВОЛКОВ", "ИГОРЬ", "АНАТОЛЬЕВИЧ",
        "10", "08", "1990", "M", "9123456789", "ЕКАТЕРИНБУРГ",
        "05", 1, "001122", add_noise=True,
    )
    result = pipeline.process_image(img, override_year=year)
    data = result["data"]

    assert data["surname"] == "ВОЛКОВ", (
        f"Год {year}: фамилия распознана как «{data['surname']}»"
    )
    assert data["birth_date"] == "10.08.1990", (
        f"Год {year}: дата рождения распознана как «{data['birth_date']}»"
    )
    assert data["calculated_age"] == EXPECTED_AGE[year], (
        f"Год {year}: возраст {data['calculated_age']}, "
        f"ожидался {EXPECTED_AGE[year]}"
    )
