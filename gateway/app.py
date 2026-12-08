"""OCR-сервис: один рабочий эндпоинт для фронта + health + демо-стенд под флагом.

Фронт сервис не раздаёт: статику отдаёт dev-прокси репозитория фронта
(node dev-server.mjs) или reverse proxy в проде. Авторизация fail-closed:
без подтверждённой роли наборщика через бэкенд распознавание не выполняется.
"""

import asyncio
import io
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

import httpx
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ocr_system.pipeline import FormOCRPipeline
from .demo import DEMO_HTML, mock_image_bgr, mock_image_png, real_sample_path
from .schemas import HealthOut, RecognizeOut

ROOT = Path(__file__).resolve().parents[1]
HOST = os.environ.get('HOST', '127.0.0.1')
PORT = int(os.environ.get('PORT', '8080'))
BACKEND = os.environ.get('BACKEND_URL', 'http://127.0.0.1:8000')
DEV_UI = os.environ.get('MP_DEV_UI') == '1'
MAX_FILE = 10 * 1024 * 1024
MAX_UPLOAD = MAX_FILE + 16 * 1024
MAX_PIXELS = 24_000_000
# Совпадает с порогом APPROVD-статуса движка: ниже — поле не подставляется само.
MIN_CONFIDENCE = 0.70
PIPELINE = None
MODEL_FAILED = False
INFERENCE = Lock()

REJECT_STATUSES = {'REJECTED_EMPTY', 'REJECTED_NOT_A_FORM', 'EMPTY_FORM'}


def _load_model():
    global PIPELINE, MODEL_FAILED
    if PIPELINE is not None or MODEL_FAILED:
        return
    try:
        PIPELINE = FormOCRPipeline()
    except Exception:
        MODEL_FAILED = True


@asynccontextmanager
async def lifespan(app):
    async with httpx.AsyncClient(base_url=BACKEND, timeout=10, trust_env=False, follow_redirects=False) as client:
        app.state.backend = client
        # Грузим модель при старте: сервис без модели честно сообщает об этом в /ocr/health
        # и на первом запросе, но продолжает отвечать (503), а не падает.
        await asyncio.get_running_loop().run_in_executor(None, _load_model)
        yield


app = FastAPI(lifespan=lifespan, redirect_slashes=False)


async def backend_request(request, method, path, **kwargs):
    try:
        return await request.app.state.backend.request(method, path, **kwargs)
    except httpx.TimeoutException:
        raise HTTPException(504, 'Бэкенд не ответил вовремя.') from None
    except httpx.RequestError:
        raise HTTPException(503, 'Бэкенд недоступен.') from None


async def require_typist(request):
    """Fail-closed: распознавание только у наборщика или администратора.

    is_active отдельно не проверяем: бэкенд делает это в get_current_user на
    каждом запросе (неактивный аккаунт получит 401 от /auth/me, который мы
    пробрасываем как есть). Проверять поле, которого в ответе нет, — значит
    отсекать всех валидных наборщиков.
    """
    auth = request.headers.get('authorization', '')
    if not re.fullmatch(r'Bearer [A-Za-z0-9_.-]+', auth, re.IGNORECASE):
        raise HTTPException(401, 'Войдите как наборщик или администратор.')
    me = await backend_request(request, 'GET', '/api/v1/auth/me', headers={'Authorization': auth})
    if me.status_code in (401, 403):
        raise HTTPException(me.status_code, 'Доступ к распознаванию отклонён.')
    try:
        user = me.json() if me.status_code == 200 else None
    except ValueError:
        user = None
    if not isinstance(user, dict):
        raise HTTPException(503, 'Не удалось проверить доступ через бэкенд.')
    if user.get('role') not in ('typist', 'admin'):
        raise HTTPException(403, 'Распознавание доступно наборщику или администратору.')
    return user


async def limited_stream(request, limit):
    length = request.headers.get('content-length')
    if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 12 or int(length) > limit):
        raise HTTPException(413, 'Превышен допустимый размер запроса.')
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            # MultiPartParser закрывает частично разобранные файлы для этого исключения.
            raise MultiPartException('request too large')
        yield chunk


class MemoryMultipart(MultiPartParser):
    spool_max_size = MAX_UPLOAD


async def read_upload(request):
    if not request.headers.get('content-type', '').lower().startswith('multipart/form-data;'):
        raise HTTPException(415, 'Загрузите JPEG или PNG.')
    parser = MemoryMultipart(request.headers, limited_stream(request, MAX_UPLOAD), max_files=1, max_fields=0)
    try:
        form = await parser.parse()
    except MultiPartException as error:
        if error.message == 'request too large':
            raise HTTPException(413, 'Файл превышает 10 МБ.') from None
        raise HTTPException(400, 'Ожидается один файл JPEG или PNG.') from None
    try:
        file = form.get('file')
        if not isinstance(file, UploadFile) or file.content_type not in {'image/jpeg', 'image/png'}:
            raise HTTPException(415, 'Загрузите JPEG или PNG.')
        if file.size is None or file.size > MAX_FILE:
            raise HTTPException(413, 'Файл превышает 10 МБ.')
        return await file.read()
    finally:
        await form.close()


def run_inference(data):
    """Декодирует фото и запускает движок. Освобождает INFERENCE в любом исходе."""
    global PIPELINE, MODEL_FAILED
    try:
        try:
            with Image.open(io.BytesIO(data), formats=['JPEG', 'PNG']) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise HTTPException(413, 'Слишком большое разрешение изображения.')
                if getattr(image, 'n_frames', 1) != 1:
                    raise HTTPException(415, 'Нужен JPEG или PNG с одним кадром.')
                pixels = np.asarray(ImageOps.exif_transpose(image).convert('RGB'))[:, :, ::-1].copy()
        except Image.DecompressionBombError:
            raise HTTPException(413, 'Слишком большое разрешение изображения.') from None
        except (OSError, ValueError, SyntaxError):
            raise HTTPException(415, 'Нужен читаемый JPEG или PNG.') from None

        _load_model()
        if PIPELINE is None:
            raise HTTPException(503, 'OCR не запущен. Проверьте веса моделей и зависимости.')
        try:
            return PIPELINE.process_image(pixels)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, 'Ошибка модели OCR. Доступен ручной ввод.') from None
    finally:
        INFERENCE.release()


async def recognize_raw(request):
    """Общий путь распознавания: возвращает сырой результат движка."""
    data = await read_upload(request)
    if not INFERENCE.acquire(blocking=False):
        raise HTTPException(429, 'Сервис уже распознаёт другое фото. Попробуйте позже.')
    try:
        task = asyncio.get_running_loop().run_in_executor(None, run_inference, data)
    except BaseException:
        INFERENCE.release()
        raise
    return await asyncio.shield(task)


# --- Адаптер контракта: движок -> typist_ocr.js ---------------------------------


def rejected_detail(result):
    """Причина отклонения бланка либо None, если бланк распознан."""
    if not isinstance(result, dict):
        return 'Некорректный ответ модели OCR.'
    if result.get('success') is not True or result.get('status') in REJECT_STATUSES:
        return str(result.get('error') or 'Бланк не распознан.')
    return None


def _iso_date(value):
    """'14.06.1992' -> '1992-06-14'; иначе None."""
    match = re.fullmatch(r'(\d{2})\.(\d{2})\.(\d{4})', str(value or '').strip())
    if not match:
        return None
    day, month, year = match.groups()
    return f'{year}-{month}-{day}'


def _field(detail, value, reason=None):
    """Приводит поле к контракту фронта: {raw, confidence, value, reason}."""
    detail = detail if isinstance(detail, dict) else {}
    raw = str(detail.get('value') or detail.get('raw') or '').strip()
    conf = detail.get('confidence')
    conf = round(float(conf), 4) if isinstance(conf, (int, float)) and conf > 0 else None
    if not raw:
        return {'raw': '', 'confidence': conf, 'value': None, 'reason': 'нет читаемой записи'}
    if reason is None and conf is not None and conf < MIN_CONFIDENCE:
        reason = 'низкая уверенность модели'
    return {'raw': raw, 'confidence': conf, 'value': None if reason else value, 'reason': reason}


def _engine_value(details, key):
    detail = details.get(key)
    return detail.get('value') if isinstance(detail, dict) else None


def to_front_contract(result):
    """Сырой результат движка -> ответ для typist_ocr.js.

    Богатые поля движка (gender/city/prev_participations/card_number/distance)
    включаются в том же формате: текущий фронт их игнорирует, будущий — подставит.
    """
    details = result.get('field_details') or {}
    validations = result.get('validations') or {}
    data = result.get('data') or {}

    date_valid = validations.get('date_valid') is True
    phone_valid = validations.get('phone_valid') is True

    phone_detail = details.get('phone') or {}
    phone_digits = re.sub(r'\D', '', str(phone_detail.get('value') or phone_detail.get('raw') or ''))
    if len(phone_digits) == 11 and phone_digits.startswith(('7', '8')):
        phone_digits = phone_digits[1:]
    phone_value = '+7' + phone_digits if phone_valid and len(phone_digits) == 10 else None

    email_value = str(_engine_value(details, 'email') or '').strip().lower()
    email_reason = None if re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email_value) else 'адрес распознан неполностью'

    def extra(key):
        value = data.get(key)
        return {'raw': str(value or ''), 'confidence': None, 'value': value or None, 'reason': None}

    return {
        'status': 'review_required',
        'form_status': result.get('status'),
        'overall_confidence': result.get('overall_confidence'),
        'fields': {
            'surname': _field(details.get('surname'), _engine_value(details, 'surname')),
            'name': _field(details.get('name'), _engine_value(details, 'name')),
            'middle_name': _field(details.get('patronymic'), _engine_value(details, 'patronymic')),
            'date_of_birth': _field(
                details.get('birth_date'),
                _iso_date(_engine_value(details, 'birth_date')) if date_valid else None,
                None if date_valid else 'дата не прошла валидацию',
            ),
            'phone_number': _field(
                phone_detail, phone_value,
                None if phone_valid else 'телефон не прошёл валидацию',
            ),
            'email': _field(details.get('email'), email_value, email_reason),
            'gender': extra('gender'),
            'city': _field(details.get('city'), _engine_value(details, 'city')),
            'prev_participations': extra('prev_participations'),
            'card_number': extra('card_number'),
            'distance': extra('distance'),
        },
    }


# --- Роуты ----------------------------------------------------------------------


@app.post(
    '/ocr/recognize',
    response_model=RecognizeOut,
    summary='Распознать фото бланка анкеты',
    responses={
        400: {'description': 'Некорректный multipart-запрос (ожидается одно поле file).'},
        401: {'description': 'Нет заголовка Authorization: Bearer или токен не в нужном формате.'},
        403: {'description': 'Роль не typist/admin (проверено через бэкенд); неактивный аккаунт отсекает сам бэкенд — придёт его 401.'},
        413: {'description': 'Файл больше 10 МБ или разрешение больше 24 Мп.'},
        415: {'description': 'Не JPEG/PNG (в том числе файл с несколькими кадрами).'},
        422: {'description': 'Изображение не является бланком анкеты или бланк пуст; detail — причина.'},
        429: {'description': 'Сервис уже распознаёт другое фото — инференс выполняется по одному за раз.'},
        503: {'description': 'Бэкенд недоступен для проверки доступа (fail-closed) или модель OCR не загружена.'},
        504: {'description': 'Бэкенд не ответил вовремя при проверке доступа.'},
    },
)
async def recognize(request: Request):
    """Принимает фото заполненного бланка и возвращает поля для сверки наборщиком.

    Порядок обработки: проверка роли через BACKEND_URL/api/v1/auth/me
    (fail-closed) → лимиты (10 МБ, JPEG/PNG, 24 Мп) → инференс движка
    (по одному фото одновременно) → адаптер контракта фронта.
    """
    await require_typist(request)
    result = await recognize_raw(request)
    detail = rejected_detail(result)
    if detail:
        raise HTTPException(422, detail)
    # Словарь, а не JSONResponse: FastAPI валидирует его по RecognizeOut
    # (прямые Response проходят без проверки) и сериализует по схеме.
    return to_front_contract(result)


@app.get('/ocr/health', response_model=HealthOut, summary='Состояние сервиса')
async def health():
    """Статус модели для reverse proxy и проверок живости. Авторизация не нужна."""
    return {
        'status': 'ok',
        'model': 'loaded' if PIPELINE is not None else ('failed' if MODEL_FAILED else 'not_loaded'),
        'dev_ui': DEV_UI,
    }


def _dev_enabled():
    if not DEV_UI:
        raise HTTPException(404)


@app.get('/dev')
async def dev_index():
    _dev_enabled()
    return HTMLResponse(content=DEMO_HTML)


@app.get('/dev/real-image')
async def dev_real_image(n: int = Query(0)):
    _dev_enabled()
    path = real_sample_path(n)
    if path is None:
        raise HTTPException(404, 'В test_data нет jpg-образцов.')
    return FileResponse(path, media_type='image/jpeg')


@app.get('/dev/mock-image')
async def dev_mock_image(case: int = Query(0)):
    _dev_enabled()
    return Response(content=mock_image_png(case), media_type='image/png')


@app.get('/dev/recognize-sample')
def dev_recognize_sample(type: str = Query('real')):
    """Демо-распознавание пресета без загрузки файла. Только под MP_DEV_UI=1, без авторизации."""
    _dev_enabled()
    _load_model()
    if PIPELINE is None:
        raise HTTPException(503, 'OCR не запущен. Проверьте веса моделей и зависимости.')
    if type in ('real', 'real0'):
        path = real_sample_path(0)
        if path is None:
            return JSONResponse(content={'success': False, 'error': 'В test_data нет jpg-образцов.'})
        import cv2
        image = cv2.imread(str(path))
        return JSONResponse(content=PIPELINE.process_image(image))
    if type == 'real1':
        path = real_sample_path(1)
        if path is None:
            return JSONResponse(content={'success': False, 'error': 'В test_data только один jpg-образец.'})
        import cv2
        image = cv2.imread(str(path))
        return JSONResponse(content=PIPELINE.process_image(image))
    if type in ('mock0', 'mock1'):
        import cv2
        case = 0 if type == 'mock0' else 1
        return JSONResponse(content=PIPELINE.process_image(mock_image_bgr(case)))
    return JSONResponse(content={'success': False, 'error': f'Неизвестный тип: {type}'})


@app.post('/dev/recognize-upload')
async def dev_recognize_upload(request: Request):
    """Демо-загрузка файла без авторизации. Только под MP_DEV_UI=1, для стенда."""
    _dev_enabled()
    return JSONResponse(content=await recognize_raw(request))


if __name__ == '__main__':
    uvicorn.run(app, host=HOST, port=PORT, access_log=False, proxy_headers=False)
