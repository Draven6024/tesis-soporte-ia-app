"""Pruebas de la API: endpoint /health y rutas de documentación."""

import pytest

pytestmark = pytest.mark.anyio

DOCS_PATHS = ["/docs", "/redoc", "/openapi.json"]


async def test_health_returns_ok(make_client):
    async with make_client() as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("path", DOCS_PATHS)
async def test_docs_are_disabled_by_default(make_client, path):
    async with make_client() as client:
        response = await client.get(path)

    assert response.status_code == 404


@pytest.mark.parametrize("path", DOCS_PATHS)
async def test_docs_can_be_enabled(make_client, path):
    async with make_client(docs_enabled=True) as client:
        response = await client.get(path)

    assert response.status_code == 200


async def test_app_name_is_the_api_title(make_client):
    async with make_client(app_name="Otra API", docs_enabled=True) as client:
        response = await client.get("/openapi.json")

    assert response.json()["info"]["title"] == "Otra API"
