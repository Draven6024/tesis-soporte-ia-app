# Backend

API del sistema de soporte técnico, desarrollada con Python y FastAPI. Por ahora incluye la estructura base, la configuración y el endpoint `/health`.

## Requisitos

- Python 3.14. Compruébalo con `python --version` (en Linux o macOS, `python3.14 --version`).
- Conexión a internet para instalar las dependencias y para cargar Swagger.

Todos los comandos se ejecutan **desde la carpeta `backend/`**.

## 1. Instalar

Crea un entorno virtual, que mantiene las librerías de este proyecto separadas de las demás, y actívalo.

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

Si PowerShell indica que la ejecución de scripts está deshabilitada, ejecuta este comando y repite la activación. Solo afecta a la terminal abierta:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
```

**Linux o macOS:**

```bash
python3.14 -m venv .venv
source .venv/bin/activate
```

Con el entorno activado, la terminal muestra `(.venv)` al inicio de la línea. Instala las dependencias y comprueba que no haya conflictos:

```
python -m pip install -r requirements-dev.txt
python -m pip check
```

El segundo comando debe responder `No broken requirements found.`

Hay que activar el entorno cada vez que se abre una terminal nueva. Para salir de él, usa `deactivate`.

### Dependencias

| Archivo | Contenido |
|---|---|
| `requirements.txt` | Lo necesario para ejecutar la API: FastAPI, Uvicorn y pydantic-settings |
| `requirements-dev.txt` | Lo anterior más las herramientas de prueba: pytest y HTTPX |

## 2. Configurar

Si todavía no tienes un archivo `.env`, créalo a partir de la plantilla. Estos comandos no modifican un `.env` existente:

```powershell
# Windows (PowerShell)
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

```bash
# Linux o macOS
[ -e .env ] || cp .env.example .env
```

| Variable | Valor por defecto | Función |
|---|---|---|
| `APP_NAME` | `API de Soporte Técnico` | Título que muestra la documentación |
| `DOCS_ENABLED` | `false` | Activa `/docs`, `/redoc` y `/openapi.json` |

- La plantilla activa la documentación para el desarrollo local. Sin `.env`, queda desactivada.
- Una variable de entorno del sistema tiene prioridad sobre el archivo `.env`.
- Un valor inválido, o un nombre desconocido dentro de `.env`, impide que la API arranque.
- El archivo `.env` no se sube a Git. No escribas secretos en `.env.example`.

## 3. Ejecutar

```
python -m uvicorn app.main:app --reload
```

`--reload` reinicia la API al cambiar el código y solo debe usarse en desarrollo. Después de cambiar `.env`, reiníciala manualmente. Para detenerla, pulsa `Ctrl + C`.

| Dirección | Resultado |
|---|---|
| <http://127.0.0.1:8000/health> | `{"status":"ok"}` |
| <http://127.0.0.1:8000/docs> | Swagger |
| <http://127.0.0.1:8000/redoc> | Documentación en formato de lectura |

Si el puerto 8000 está ocupado, añade `--port 8001` al comando y usa ese número en las direcciones.

### Probar un endpoint con Swagger

1. Abre `/docs` y despliega **GET /health**.
2. Pulsa **Try it out** y después **Execute**.
3. La respuesta debe tener el código `200` y el contenido `{"status":"ok"}`.

Si `/docs` responde `404`, comprueba que exista `.env` y que `DOCS_ENABLED` sea `true`; después, reinicia la API.

## 4. Ejecutar las pruebas

```
python -m pytest
```

Las pruebas no necesitan que la API esté en ejecución y no leen el archivo `.env`.

## Estructura

```text
backend/
├── app/
│   ├── main.py            # Crea la aplicación FastAPI
│   ├── core/config.py     # Lee y valida las variables de entorno
│   └── api/health.py      # Endpoint /health
├── tests/                 # Pruebas automatizadas
├── .env.example           # Plantilla de configuración
├── pytest.ini             # Configuración de pytest
├── requirements.txt
└── requirements-dev.txt
```
