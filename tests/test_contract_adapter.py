"""Контракт адаптера gateway: сырой результат движка -> ответ для typist_ocr.js.

Тесты чистые (без загрузки моделей): подают словари в to_front_contract
и rejected_detail, проверяют маппинг имён полей, форматы даты/телефона,
порог уверенности и причины отказа в подстановке.
"""

import pytest

from gateway.app import MIN_CONFIDENCE, rejected_detail, to_front_contract


def engine_result(**overrides):
    """Успешный ответ движка вида process_image() (после добавления field_details)."""
    result = {
        "success": True,
        "strictly_aligned": True,
        "align_type": "aruco",
        "overall_confidence": 88.4,
        "status": "APPROVED",
        "event_year": 2026,
        "data": {
            "event_year": 2026,
            "distance": "50 км (Классика)",
            "gender": "M",
            "surname": "СМИРНОВ",
            "name": "АЛЕКСАНДР",
            "patronymic": "СЕРГЕЕВИЧ",
            "birth_date": "14.06.1992",
            "calculated_age": 33,
            "phone": "+7 (912) 648-21-90",
            "email": "smirnov@mail.ru",
            "city": "ЕКАТЕРИНБУРГ",
            "prev_participations": "3",
            "card_number": "042189",
        },
        "validations": {"date_valid": True, "phone_valid": True, "city_matched": "ЕКАТЕРИНБУРГ"},
        "field_details": {
            "surname": {"raw": "СМИРНОВ", "value": "СМИРНОВ", "confidence": 0.97},
            "name": {"raw": "АЛЕКСАНДР", "value": "АЛЕКСАНДР", "confidence": 0.95},
            "patronymic": {"raw": "СЕРГЕЕВИЧ", "value": "СЕРГЕЕВИЧ", "confidence": 0.93},
            "birth_date": {"raw": "14061992", "value": "14.06.1992", "confidence": 0.9},
            "phone": {"raw": "9126482190", "value": "+7 (912) 648-21-90", "confidence": 0.88},
            "email": {"raw": "SMIRNOVMAILRU", "value": "smirnov@mail.ru", "confidence": 0.76},
            "city": {"raw": "ЕКАТЕРИНБУРГ", "value": "ЕКАТЕРИНБУРГ", "confidence": 0.9},
        },
    }
    result.update(overrides)
    return result


def test_rejected_statuses():
    assert "не является регистрационной анкетой" in rejected_detail({"success": False, "error": "Загруженное изображение не является регистрационной анкетой «Майской прогулки» (не найдены реперные метки бланка и заголовок регистрации).", "status": "REJECTED_NOT_A_FORM"})
    assert rejected_detail({"success": False, "error": "Бланк анкеты пуст", "status": "EMPTY_FORM"})
    assert rejected_detail({"success": False, "error": "Пустое изображение", "status": "REJECTED_EMPTY"})
    assert rejected_detail(None)
    assert rejected_detail({"success": False, "status": "REJECTED_NOT_A_FORM"})  # без error — запасной текст
    assert rejected_detail(engine_result()) is None
    assert rejected_detail(engine_result(status="REQUIRES_REVIEW")) is None


def test_top_level_contract():
    contract = to_front_contract(engine_result())
    assert contract["status"] == "review_required"
    assert contract["form_status"] == "APPROVED"
    assert contract["overall_confidence"] == 88.4
    assert set(contract["fields"]) >= {
        "surname", "name", "middle_name", "date_of_birth", "phone_number", "email"
    }


def test_field_name_mapping():
    fields = to_front_contract(engine_result())["fields"]
    assert fields["middle_name"]["value"] == "СЕРГЕЕВИЧ"
    assert fields["surname"]["value"] == "СМИРНОВ"
    assert "patronymic" not in fields


def test_date_formats():
    fields = to_front_contract(engine_result())["fields"]
    assert fields["date_of_birth"]["value"] == "1992-06-14"

    invalid = engine_result(validations={"date_valid": False, "phone_valid": True, "city_matched": ""})
    invalid_field = to_front_contract(invalid)["fields"]["date_of_birth"]
    assert invalid_field["value"] is None
    assert invalid_field["reason"] == "дата не прошла валидацию"
    # сырой текст при этом показывается рядом с фото
    assert invalid_field["raw"]


def test_phone_formats():
    fields = to_front_contract(engine_result())["fields"]
    assert fields["phone_number"]["value"] == "+79126482190"

    formatted_eleven = engine_result(
        data={"phone": "+7 (912) 648-21-90"},
        field_details={"phone": {"raw": "89126482190", "value": "+7 (912) 648-21-90", "confidence": 0.9}},
        validations={"date_valid": True, "phone_valid": True, "city_matched": ""},
    )
    assert to_front_contract(formatted_eleven)["fields"]["phone_number"]["value"] == "+79126482190"

    invalid = engine_result(validations={"date_valid": True, "phone_valid": False, "city_matched": ""})
    invalid_field = to_front_contract(invalid)["fields"]["phone_number"]
    assert invalid_field["value"] is None
    assert invalid_field["reason"] == "телефон не прошёл валидацию"


def test_low_confidence_field_not_autofilled():
    weak = engine_result(
        field_details={"email": {"raw": "SMIRNOVMAILRU", "value": "smirnov@mail.ru", "confidence": 0.5}},
    )
    email = to_front_contract(weak)["fields"]["email"]
    assert email["value"] is None
    assert email["reason"] == "низкая уверенность модели"
    assert email["raw"] == "smirnov@mail.ru"
    assert email["confidence"] == pytest.approx(0.5)


def test_empty_field_reason():
    empty = engine_result(
        field_details={"patronymic": {"raw": "", "value": "", "confidence": 0.0}},
    )
    middle = to_front_contract(empty)["fields"]["middle_name"]
    assert middle["value"] is None
    assert middle["reason"] == "нет читаемой записи"
    assert middle["raw"] == ""


def test_email_shape_check():
    broken = engine_result(
        field_details={"email": {"raw": "SMIRNOVMAILRU", "value": "smirnovmailru", "confidence": 0.9}},
    )
    email = to_front_contract(broken)["fields"]["email"]
    assert email["value"] is None
    assert email["reason"] == "адрес распознан неполностью"


def test_extra_engine_fields_present():
    fields = to_front_contract(engine_result())["fields"]
    assert fields["gender"]["value"] == "M"
    assert fields["city"]["value"] == "ЕКАТЕРИНБУРГ"
    assert fields["prev_participations"]["value"] == "3"
    assert fields["card_number"]["value"] == "042189"
    assert fields["distance"]["value"] == "50 км (Классика)"


def test_min_confidence_matches_engine_threshold():
    assert MIN_CONFIDENCE == 0.70


def test_contract_matches_documented_schema():
    """Ответ адаптера обязан проходить валидацию моделей из Swagger (/docs).

    Синхронизирует to_front_contract и gateway/schemas.py: если контракт
    изменится, а документацию забудут — тест упадёт здесь, а не в проде.
    """
    from gateway.schemas import RecognizeOut

    model = RecognizeOut.model_validate(to_front_contract(engine_result()))
    assert model.fields.middle_name.value == 'СЕРГЕЕВИЧ'
    assert model.fields.date_of_birth.value == '1992-06-14'
    assert model.fields.phone_number.value == '+79126482190'

    weak = to_front_contract(engine_result(
        validations={'date_valid': False, 'phone_valid': False, 'city_matched': ''},
    ))
    model = RecognizeOut.model_validate(weak)
    assert model.fields.date_of_birth.value is None
    assert model.fields.phone_number.reason == 'телефон не прошёл валидацию'
