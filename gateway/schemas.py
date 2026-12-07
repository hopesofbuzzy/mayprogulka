"""Pydantic-модели ответов OCR-сервиса — источник схем в Swagger (/docs).

Описывают уже существующий ответ адаптера to_front_contract (gateway/app.py).
FastAPI валидирует каждый ответ по этим моделям, поэтому расхождение кода
с задокументированным контрактом ломает запрос сразу, а не молча.
"""

from typing import Literal

from pydantic import BaseModel, Field


class FieldOut(BaseModel):
    """Одно поле анкеты.

    Фронт подставляет value в форму только при пустом reason;
    иначе показывает raw рядом с фото и ждёт ручного ввода.
    """

    raw: str = Field(description='Распознанный текст как есть (после нормализации движка).')
    confidence: float | None = Field(
        default=None,
        description='Уверенность модели, 0..1. None у OMR-полей (gender, prev_participations, card_number, distance) — чекбоксы читаются без оценки.',
    )
    value: str | None = Field(
        default=None,
        description='Готовое значение для подстановки в форму. None — поле заполняется вручную.',
    )
    reason: str | None = Field(
        default=None,
        description='Почему value не подставляется: низкая уверенность, не прошла валидацию, пустая запись. None — можно подставлять.',
    )


class RecognizeFields(BaseModel):
    """Поля анкеты с именами фронтовой формы. В скобках — исходные имена движка."""

    surname: FieldOut = Field(description='Фамилия.')
    name: FieldOut = Field(description='Имя.')
    middle_name: FieldOut = Field(description='Отчество (движок: patronymic).')
    date_of_birth: FieldOut = Field(description='Дата рождения, ISO YYYY-MM-DD (движок: birth_date, DD.MM.YYYY).')
    phone_number: FieldOut = Field(description='Телефон +7XXXXXXXXXX (движок: phone).')
    email: FieldOut = Field(description='E-mail; слабейшее поле движка — чаще всех требует ручной сверки.')
    gender: FieldOut = Field(description='Пол из OMR чекбоксов; текущий фронт игнорирует.')
    city: FieldOut = Field(description='Город (проверяется по словарю городов).')
    prev_participations: FieldOut = Field(description='Сколько раз уже участвовал (OMR); текущий фронт игнорирует.')
    card_number: FieldOut = Field(description='Номер карточки (OMR, 6 цифр); текущий фронт игнорирует.')
    distance: FieldOut = Field(description='Дистанция из OMR, например «50 км (Классика)»; текущий фронт игнорирует.')


class RecognizeOut(BaseModel):
    """Успешный ответ: анкета распознана и ждёт сверки наборщиком."""

    status: Literal['review_required'] = Field(
        description='Всегда review_required: распознанное сверяется с фото человеком.',
    )
    form_status: Literal['APPROVED', 'REQUIRES_REVIEW'] = Field(
        description='Вердикт движка: APPROVED — средняя уверенность ≥ 0.70 и дата/телефон валидны.',
    )
    overall_confidence: float = Field(
        ge=0, le=100,
        description='Средняя уверенность по текстовым полям, 0..100.',
    )
    fields: RecognizeFields


class HealthOut(BaseModel):
    """Ответ GET /ocr/health."""

    status: Literal['ok'] = Field(description='Сервис отвечает.')
    model: Literal['loaded', 'not_loaded', 'failed'] = Field(
        description='Состояние весов: loaded — готов к распознаванию; not_loaded — ещё грузится; failed — загрузить не удалось (распознавание вернёт 503).',
    )
    dev_ui: bool = Field(description='Включена ли станция разработчика (/dev).')
