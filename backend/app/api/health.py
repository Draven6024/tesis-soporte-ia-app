"""Endpoint para comprobar que la API está en funcionamiento."""

from fastapi import APIRouter

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    """Confirma que la API responde. No comprueba otros servicios."""
    return {"status": "ok"}
