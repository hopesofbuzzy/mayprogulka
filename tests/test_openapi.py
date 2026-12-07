"""Документация сервиса: /openapi.json описывает контракт, /docs и /redoc открываются.

TestClient без контекст-менеджера не запускает lifespan — веса моделей
не загружаются, тесты быстрые и не зависят от ONNX.
"""

from fastapi.testclient import TestClient

from gateway.app import app

client = TestClient(app)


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
