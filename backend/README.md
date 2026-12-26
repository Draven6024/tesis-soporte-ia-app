# Backend

API del sistema de soporte técnico, desarrollada con Python y FastAPI. Por ahora incluye la estructura base, la configuración, el endpoint `/health`, la conexión a PostgreSQL y la configuración de Alembic. Todavía no hay tablas.

## Requisitos

- Python 3.14. Compruébalo con `python --version` (en Linux o macOS, `python3.14 --version`).
- PostgreSQL 18 con sus herramientas de línea de comandos (`psql`).
- Conexión a internet para instalar las dependencias y para cargar Swagger.

Todos los comandos se ejecutan **desde la carpeta `backend/`**. Los pasos se han comprobado en Windows; las indicaciones para Linux y macOS no se han probado.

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
| `requirements.txt` | Lo necesario para ejecutar la API: FastAPI, Uvicorn, pydantic-settings, SQLAlchemy, Alembic y psycopg |
| `requirements-dev.txt` | Lo anterior más las herramientas de prueba: pytest y HTTPX |

## 2. Preparar PostgreSQL

Se usan dos bases separadas. Cada usuario solo puede entrar en la suya:

| Uso | Base de datos | Usuario | Archivo de configuración |
|---|---|---|---|
| Desarrollo | `soporte_dev` | `soporte_app` | `.env` |
| Pruebas | `soporte_test` | `soporte_test_app` | `.env.test` |

Si ya existen, pasa al apartado 3.

1. Instala PostgreSQL 18 con el [instalador para Windows](https://www.postgresql.org/download/windows/). Marca **PostgreSQL Server**, **pgAdmin 4** y **Command Line Tools**, y conserva el puerto 5432.
2. Entra como administrador. Te pedirá la contraseña que elegiste al instalar:

   ```powershell
   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -U postgres
   ```

3. Crea los usuarios. `\password` pide cada contraseña sin mostrarla; usa una distinta para cada uno:

   ```sql
   CREATE ROLE soporte_app LOGIN;
   CREATE ROLE soporte_test_app LOGIN;
   \password soporte_app
   \password soporte_test_app
   ```

4. Crea las bases, impide el acceso cruzado y limita el servidor a este equipo:

   ```sql
   CREATE DATABASE soporte_dev OWNER soporte_app TEMPLATE template0 ENCODING 'UTF8';
   CREATE DATABASE soporte_test OWNER soporte_test_app TEMPLATE template0 ENCODING 'UTF8';
   REVOKE ALL ON DATABASE soporte_dev, soporte_test, postgres, template1 FROM PUBLIC;
   ALTER SYSTEM SET listen_addresses = 'localhost';
   \q
   ```

   `PUBLIC` significa «todos los usuarios»: por defecto, cualquiera podría conectarse a cualquier base.

5. Reinicia el servicio desde una terminal de PowerShell abierta **como administrador**:

   ```powershell
   Restart-Service postgresql-x64-18
   ```

## 3. Configurar

Crea los dos archivos de configuración a partir de sus plantillas. Estos comandos no modifican los que ya existan:

```powershell
# Windows (PowerShell)
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
if (-not (Test-Path .env.test)) { Copy-Item .env.test.example .env.test }
```

```bash
# Linux o macOS
[ -e .env ] || cp .env.example .env
[ -e .env.test ] || cp .env.test.example .env.test
```

Abre `.env` y `.env.test`, y escribe en `DB_PASSWORD` la contraseña del usuario correspondiente, entre comillas simples:

```text
DB_PASSWORD='tu-contraseña'
```

> **No escribas contraseñas en los archivos terminados en `.example`**: esos sí se suben a Git.

Las comillas simples admiten símbolos como `#`, `@` o `%`. Si la contraseña contiene `'` o `\`, escribe delante una `\`. Evita la combinación `${`.

| Variable | Valor por defecto | Función |
|---|---|---|
| `APP_NAME` | `API de Soporte Técnico` | Título que muestra la documentación |
| `DOCS_ENABLED` | `false` | Activa `/docs`, `/redoc` y `/openapi.json` |
| `DB_HOST` | Obligatoria | Servidor de PostgreSQL |
| `DB_PORT` | Obligatoria | Puerto, normalmente `5432` |
| `DB_NAME` | Obligatoria | Base de datos |
| `DB_USER` | Obligatoria | Usuario |
| `DB_PASSWORD` | Obligatoria | Contraseña del usuario |

- La API usa `.env`. Una variable de entorno del sistema tiene prioridad sobre ese archivo.
- Las pruebas usan solo `.env.test` e ignoran las variables del sistema.
- Un valor inválido, una variable obligatoria ausente o un nombre desconocido dentro de `.env` impiden que la API arranque.
- `.env` y `.env.test` no se suben a Git.

Comprueba la configuración. La contraseña debe aparecer como `**********`:

```
python -c "from app.core.config import Settings; print(Settings())"
```

## 4. Ejecutar

```
python -m uvicorn app.main:app --reload
```

`--reload` reinicia la API al cambiar el código y solo debe usarse en desarrollo. Después de cambiar `.env`, reiníciala manualmente. Para detenerla, pulsa `Ctrl + C`.

| Dirección | Resultado |
|---|---|
| <http://127.0.0.1:8000/health> | `{"status":"ok"}`. No comprueba la base de datos |
| <http://127.0.0.1:8000/docs> | Swagger |
| <http://127.0.0.1:8000/redoc> | Documentación en formato de lectura |

Si el puerto 8000 está ocupado, añade `--port 8001` al comando y usa ese número en las direcciones.

### Probar un endpoint con Swagger

1. Abre `/docs` y despliega **GET /health**.
2. Pulsa **Try it out** y después **Execute**.
3. La respuesta debe tener el código `200` y el contenido `{"status":"ok"}`.

Si `/docs` responde `404`, comprueba que exista `.env` y que `DOCS_ENABLED` sea `true`; después, reinicia la API.

## 5. Comprobar la conexión y las migraciones

Alembic registra los cambios de estructura de la base de datos. Este comando se conecta a la base indicada en `.env` y muestra la última migración aplicada, sin modificar nada:

```
python -m alembic current
```

Todavía no hay migraciones, así que solo aparecen dos líneas informativas (`INFO`). Si hay un problema de conexión, muestra un error.

No crees ni cambies tablas desde pgAdmin: ambas bases deben tener la misma estructura, y para eso se usarán las migraciones.

## 6. Ejecutar las pruebas

```
python -m pytest
```

Es la verificación completa. PostgreSQL debe estar en ejecución; la API, no. Si falta `.env.test` o no es válido, la ejecución se detiene con un error que indica qué revisar.

Las pruebas solo pueden conectarse a `soporte_test` con el usuario `soporte_test_app`.

Para ejecutar únicamente las pruebas que no necesitan PostgreSQL ni `.env.test`:

```
python -m pytest -m "not integration"
```

La última parte del resultado indica qué se comprobó:

| Mensaje | Significado |
|---|---|
| `SUITE COMPLETA` | Se ejecutaron todas las pruebas y todas pasaron |
| `EJECUCIÓN PARCIAL` | Se eligieron algunas, hubo omitidas o se interrumpió. No vale como verificación completa |

Para que un fallo no muestre la contraseña de `.env.test`, las pruebas desactivan las opciones de pytest que imprimen variables: `--showlocals`, `--full-trace` y `--tb=long`.

## Errores frecuentes

| Mensaje | Causa y solución |
|---|---|
| `Field required` | Falta una variable `DB_*` en `.env`. Compárala con `.env.example` y guarda el archivo |
| `Value should have at least 1 item` en `db_password` | `DB_PASSWORD` está vacía |
| `Extra inputs are not permitted` | Hay un nombre mal escrito en `.env` |
| `Falta backend/.env.test o su configuración no es válida` | Crea `.env.test` o corrige las variables que indica el mensaje. Debe apuntar a `soporte_test` con `soporte_test_app` |
| `password authentication failed` o «la autentificación password falló» | La contraseña no corresponde al usuario. Comprueba que no estén intercambiadas |
| `permission denied for database` o «permiso denegado a la base de datos» | El usuario no corresponde a esa base |
| `Connection refused` | PostgreSQL está detenido. Compruébalo con `Get-Service postgresql-x64-18` e inícialo, como administrador, con `Start-Service postgresql-x64-18` |
| `connection timeout expired` | `DB_HOST` o `DB_PORT` no son correctos |
| `No module named ...` | El entorno virtual no está activado o faltan dependencias |

Los mensajes de PostgreSQL pueden aparecer en español y con algún carácter extraño. No afecta al funcionamiento.

## Estructura

```text
backend/
├── app/
│   ├── main.py            # Crea la aplicación FastAPI
│   ├── core/config.py     # Lee y valida las variables de entorno
│   ├── db/base.py         # Clase base de los futuros modelos
│   ├── db/session.py      # Motor y sesiones de SQLAlchemy
│   └── api/health.py      # Endpoint /health
├── migrations/            # Alembic; versions/ guardará las migraciones
├── tests/                 # Pruebas automatizadas
├── .env.example           # Plantilla para desarrollo
├── .env.test.example      # Plantilla para pruebas
├── alembic.ini            # Configuración de Alembic, sin credenciales
├── pytest.ini             # Configuración de pytest
├── requirements.txt
└── requirements-dev.txt
```
