"""Документация сервиса: /openapi.json описывает контракт, /docs и /redoc открываются.

TestClient без контекст-менеджера не запускает lifespan — веса моделей
не загружаются, тесты быстрые и не зависят от ONNX.
"""

import httpx
from fastapi.testclient import TestClient

from gateway.app import app

client = TestClient(app)


class FakeBackend:
    """Подменяет httpx-клиент бэкенда: отвечает заданным JSON на /auth/me."""

    def __init__(self, status=200, payload=None):
        self.status = status
        self.payload = payload if payload is not None else {}

    async def request(self, method, path, **kwargs):
        assert path == '/api/v1/auth/me'
        return httpx.Response(self.status, json=self.payload)


def _set_backend(monkeypatch, backend):
    monkeypatch.setattr(app.state, 'backend', backend, raising=False)


def test_docs_and_redoc_served():
    assert client.get('/docs').status_code == 200
    assert client.get('/redoc').status_code == 200


def test_openapi_describes_contract():
    schema = client.get('/openapi.json').json()
    components = schema['components']['schemas']
    for name in ('RecognizeOut', 'RecognizeFields', 'FieldOut', 'HealthOut'):
        assert name in components, f'в схеме нет модели {name}'

    operation = schema['paths']['/ocr/recognize']['post']
    documented = set(operation.get('responses', {}))
    for code in ('400', '401', '403', '413', '415', '422', '429', '503', '504'):
        assert code in documented, f'в Swagger не описан код {code}'


def test_health_without_models(monkeypatch):
    """health отвечает и без загруженных весов: honest not_loaded, а не падение.

    DEV_UI подменяется явно: тест не должен зависеть от локального .env
    разработчика (файл не контролируется git'ом).
    """
    monkeypatch.setattr('gateway.app.DEV_UI', False)
    data = client.get('/ocr/health').json()
    assert data['status'] == 'ok'
    assert data['model'] == 'not_loaded'
    assert data['dev_ui'] is False


def test_recognize_without_token_is_401():
    """Без токена до бэкенда и движка дело не доходит: fail-closed 401."""
    response = client.post(
        '/ocr/recognize',
        files={'file': ('blank.png', b'not really png', 'image/png')},
    )
    assert response.status_code == 401


def _post_recognize():
    """POST с Bearer-токеном и битым файлом: авторизация пройдёт, файл нет."""
    return client.post(
        '/ocr/recognize',
        files={'file': ('blank.png', b'not really png', 'image/png')},
        headers={'Authorization': 'Bearer testtoken'},
    )


def test_real_backend_shape_passes_auth(monkeypatch):
    """Ответ /auth/me без is_active (текущая форма бэкенда) должен проходить.

    Раньше OCR требовал is_active=True в ответе — поля там нет, и все валидные
    наборщики получали 403. Активность аккаунта проверяет сам бэкенд
    (get_current_user на каждом запросе), дублировать её в OCR не нужно.
    """
    _set_backend(monkeypatch, FakeBackend(200, {'user_id': 1, 'username': 'typist1', 'role': 'typist'}))
    # авторизация пройдена: дальше ошибка содержимого файла (415), а не 401/403
    assert _post_recognize().status_code == 415


def test_participant_role_is_403(monkeypatch):
    """Роль — политика OCR: участник распознавать не может."""
    _set_backend(monkeypatch, FakeBackend(200, {'user_id': 2, 'username': 'user1', 'role': 'participant'}))
    assert _post_recognize().status_code == 403


def test_deactivated_user_401_forwarded_from_backend(monkeypatch):
    """Заблокированный аккаунт отсекает бэкенд (401 от /auth/me), OCR пробрасывает."""
    _set_backend(monkeypatch, FakeBackend(401, {'detail': 'Пользователь не найден или неактивен'}))
    assert _post_recognize().status_code == 401
