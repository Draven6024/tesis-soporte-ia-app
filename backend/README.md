# Backend

API del sistema de soporte técnico, desarrollada con Python y FastAPI. Por ahora incluye la estructura base, la configuración, el endpoint `/health`, la conexión a PostgreSQL, los modelos de organizaciones (proveedoras, clientes, RUC y direcciones) y su migración.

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

## 5. Migraciones

Una migración describe un cambio en la estructura de la base de datos. Alembic las aplica en orden y anota la última en la tabla `alembic_version`. Este comando se conecta a la base indicada en `.env` y muestra la última migración aplicada, sin modificar nada:

```
python -m alembic current
```

Si no se ha aplicado ninguna, solo aparecen dos líneas informativas (`INFO`). Si hay un problema de conexión, muestra un error.

| Comando | Efecto en la base indicada en `.env` |
|---|---|
| `python -m alembic current` | Ninguno: solo consulta |
| `python -m alembic upgrade head` | Aplica las migraciones pendientes |
| `python -m alembic downgrade base` | **Elimina todas las tablas de la aplicación y sus datos**. Alembic conserva su tabla de control, `alembic_version`, pero vacía |
| `python -m alembic check` y `python -m alembic revision --autogenerate` | Comparan los modelos con la base. Si no hay migraciones aplicadas, crean la tabla `alembic_version` |

La base de pruebas no necesita estos comandos: las pruebas le aplican las migraciones.

No crees ni cambies tablas desde pgAdmin: ambas bases deben tener la misma estructura, y para eso están las migraciones.

### Requisito del servidor: `pg_c_utf8`

Una proveedora no puede tener dos clientes cuyo nombre solo se diferencie en las mayúsculas, como «Bodega Ñandú» y «BODEGA ÑANDÚ». Las tildes y la ñ sí distinguen: «Peña» y «Pena» son nombres diferentes. Para comparar igual en cualquier servidor, el índice usa la colación `pg_c_utf8`, incluida en PostgreSQL desde la versión 17. Solo funciona en bases con codificación `UTF8`.

La comparación está pensada para nombres en español. No garantiza la equivalencia completa en todos los alfabetos ni entre todas las representaciones Unicode:

- Algunas letras no se emparejan con su mayúscula. Por ejemplo, «ΟΣ» y «ος», en griego, se admiten como nombres distintos.
- Un mismo carácter puede guardarse de varias formas. «Ñ» puede ser un solo carácter o una «N» seguida de una tilde: se ven igual, pero cuentan como nombres distintos.

**Todavía no se ha comprobado en Cloud SQL.** Antes de desplegar, ejecuta allí esta consulta en la base que se vaya a usar. Debe devolver `UTF8` y `bodega ñandú`; si da un error, la migración no podrá aplicarse:

```sql
SELECT current_setting('server_encoding'), lower('BODEGA ÑANDÚ' COLLATE "pg_c_utf8");
```

## 6. Ejecutar las pruebas

```
python -m pytest
```

Es la verificación completa. PostgreSQL debe estar en ejecución; la API, no. Si falta `.env.test` o no es válido, la ejecución se detiene con un error que indica qué revisar.

Las pruebas solo pueden conectarse a `soporte_test` con el usuario `soporte_test_app`. Al empezar eliminan sus tablas y las vuelven a crear, así que **no guardes datos en esa base**.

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

### Bloqueo de la base de pruebas

Solo puede haber una ejecución con PostgreSQL a la vez. La primera reserva `soporte_test` con un bloqueo de PostgreSQL, que se libera al terminar, aunque falle o se interrumpa. Si inicias otra mientras tanto, se detiene enseguida sin modificar nada: espera a que termine la primera. Las pruebas que no necesitan PostgreSQL no usan el bloqueo.

El bloqueo pertenece a una conexión. Si esta se corta, por ejemplo porque se reinicia PostgreSQL, el bloqueo se pierde. Por eso se comprueba antes de cada prueba con PostgreSQL y antes de cada consulta y confirmación de cambios hechas con SQLAlchemy, incluidas las migraciones y la limpieza. Si se perdió, la ejecución se detiene sin limpiar la base y no intenta recuperarlo. Vuelve a ejecutar las pruebas: al empezar, dejan la base limpia.

La protección reduce el riesgo, pero no es absoluta:

- Queda un intervalo entre cada comprobación y la operación que la sigue, sin una duración máxima garantizada. Si el bloqueo se pierde en ese intervalo, la operación puede completarse mientras otra ejecución ya usa la base. Las dos podrían interferirse y dar resultados falsos.
- Si se pierde durante una consulta larga, no se detecta hasta la siguiente comprobación.
- Solo coordina ejecuciones de estas pruebas. No impide cambios hechos desde pgAdmin, `psql` o Alembic.

## Errores frecuentes

| Mensaje | Causa y solución |
|---|---|
| `Field required` | Falta una variable `DB_*` en `.env`. Compárala con `.env.example` y guarda el archivo |
| `Value should have at least 1 item` en `db_password` | `DB_PASSWORD` está vacía |
| `Extra inputs are not permitted` | Hay un nombre mal escrito en `.env` |
| `Falta backend/.env.test o su configuración no es válida` | Crea `.env.test` o corrige las variables que indica el mensaje. Debe apuntar a `soporte_test` con `soporte_test_app` |
| `Otra ejecución de las pruebas está usando soporte_test` | Hay otras pruebas en marcha, quizá en otra terminal o en VS Code. Espera a que terminen o detenlas |
| `Se perdió el bloqueo de soporte_test` | Se cortó la conexión que reservaba la base, quizá por un reinicio de PostgreSQL. Vuelve a ejecutar las pruebas |
| `No se pudo conectar a soporte_test` | El resto del mensaje indica la causa. Las más frecuentes están en las filas siguientes |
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
│   ├── db/base.py         # Clase base de los modelos y nombres de las restricciones
│   ├── db/session.py      # Motor y sesiones de SQLAlchemy, en UTC
│   ├── models/            # Tablas: proveedoras, clientes, RUC y direcciones
│   └── api/health.py      # Endpoint /health
├── migrations/            # Alembic; las migraciones están en versions/
├── tests/                 # Pruebas automatizadas
├── .env.example           # Plantilla para desarrollo
├── .env.test.example      # Plantilla para pruebas
├── alembic.ini            # Configuración de Alembic, sin credenciales
├── pytest.ini             # Configuración de pytest
├── requirements.txt
└── requirements-dev.txt
```
