# Backend

API del sistema de soporte técnico, desarrollada con Python y FastAPI. Por ahora incluye:

- **Acceso:** inicio de sesión, sesiones por dispositivo, contraseñas y permisos por rol.
- **Organizaciones y cuentas:** proveedoras, clientes, RUC, direcciones y usuarios.
- **Soporte:** conversaciones, incidencias, bandeja de atención, derivaciones, resolución con plazos y avisos.
- **Programas:** crear la primera proveedora, recuperar el acceso de su administrador y aplicar los plazos vencidos.

Todavía no incluye la inteligencia artificial, los archivos adjuntos ni las aplicaciones web y móvil.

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
| `requirements.txt` | Lo necesario para ejecutar la API: FastAPI, Uvicorn, pydantic-settings, SQLAlchemy, Alembic, psycopg, argon2-cffi y PyJWT |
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

En `.env` falta además `JWT_SECRET`, la clave con la que la API firma los tokens de sesión. Genera una y pégala entre comillas simples:

```
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

- Quien la conozca puede hacerse pasar por cualquier usuario con una sesión abierta. No la compartas, no la pegues en un chat y usa una distinta en cada entorno.
- Si la cambias, todas las sesiones dejan de ser válidas y habrá que volver a iniciar sesión.
- No la escribas en `.env.test`: las pruebas usan una ficticia y rechazan ese archivo si contiene una.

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
| `JWT_SECRET` | Obligatoria para la API | Firma de los tokens; mínimo 32 caracteres. Alembic y los scripts no la necesitan |
| `WEB_ORIGINS` | Vacía | Páginas web que pueden iniciar sesión, separadas por comas y sin barra final. Vacía, no funciona ninguna |

- La API usa `.env`. Una variable de entorno del sistema tiene prioridad sobre ese archivo.
- Las pruebas usan solo `.env.test` e ignoran las variables del sistema.
- Un valor inválido, una variable obligatoria ausente o un nombre desconocido dentro de `.env` impiden que la API arranque.
- `.env` y `.env.test` no se suben a Git.

Comprueba la configuración. La contraseña y la clave deben aparecer como `**********`:

```
python -c "from app.core.config import ApiSettings; print(ApiSettings())"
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

### Probar el inicio de sesión

Hace falta una cuenta (apartado 6) y que `WEB_ORIGINS` incluya la dirección exacta de Swagger, como en `.env.example`. `localhost` y `127.0.0.1` cuentan como direcciones distintas. Usa `localhost`: la cookie es `Secure` y los navegadores la admiten ahí sin HTTPS.

1. En **POST /auth/login**, escribe `1` en `X-Soporte-Web` y `PC` en `tipo_dispositivo`.
2. Copia el `access_token` de la respuesta, pulsa **Authorize** y pégalo. El token de renovación no aparece: está en una cookie que JavaScript no puede leer.
3. Prueba **GET /auth/me**. Con una contraseña temporal, cámbiala en **POST /auth/password** y vuelve a iniciar sesión.

| Endpoint | Función |
|---|---|
| `POST /auth/login` | Iniciar sesión con correo o nombre de usuario |
| `POST /auth/refresh` | Renovar los tokens; no cuenta como actividad |
| `POST /auth/logout` | Cerrar la sesión actual |
| `POST /auth/activity` | «Continuar conectado» |
| `GET /auth/me` | Datos de quien ha iniciado sesión |
| `POST /auth/password` | Cambiar la contraseña, cerrar todas las sesiones y revocar el enlace pendiente |
| `POST /auth/username` | Cambiar el nombre de usuario propio (técnico y trabajador) |
| `POST /auth/recovery` | Fijar una contraseña con un enlace; no requiere sesión |
| `GET /auth/sessions` | Ver los dispositivos con la sesión abierta |
| `POST /auth/sessions/{id}/close` | Cerrar la sesión de otro dispositivo |
| `POST /auth/sessions/close-others` | Cerrar todas las sesiones menos la actual |
| `GET /permissions` | Ver los permisos de cada rol (solo el administrador) |
| `PATCH /permissions` | Habilitar o deshabilitar un permiso (solo el administrador) |
| `GET /clients`, `GET /clients/{id}` | Consultar los clientes; el jefe, solo su empresa |
| `POST /clients` | Registrar un cliente con su primer RUC y su dirección |
| `PATCH /clients/{id}` | Cambiar nombre, correo o teléfono |
| `GET`, `POST /clients/{id}/rucs` | Ver los RUC de un cliente o añadir uno con su dirección |
| `PATCH /rucs/{id}` | Cambiar la razón social o corregir el número |
| `GET`, `POST /rucs/{id}/addresses` | Ver las direcciones de un RUC o añadir una |
| `PATCH /addresses/{id}` | Corregir el texto de una dirección |
| `GET`, `POST /technicians` | Ver o registrar técnicos (solo el administrador) |
| `GET`, `POST /clients/{id}/managers` | Ver o registrar jefes de un cliente |
| `GET`, `POST /clients/{id}/workers` | Ver o registrar trabajadores; el jefe, solo los suyos |
| `GET`, `PATCH /users/{id}` | Consultar una cuenta o cambiar nombres, apellidos y teléfono |
| `POST /users/{id}/email-correction` | Corregir un correo mal escrito |
| `GET`, `PUT /users/{id}/addresses` | Ver o sustituir las direcciones asignadas |
| `POST /users/{id}/recovery-link` | Generar un enlace de recuperación (solo el administrador) |
| `POST /users/{id}/recovery-link/revoke` | Revocar el enlace pendiente (solo el administrador) |
| `POST /{grupo}/{id}/deactivate` y `/reactivate` | Desactivar o reactivar. `{grupo}` es `clients`, `rucs`, `addresses` o `users` |

- **Web (`PC`):** debe enviar siempre `X-Soporte-Web: 1` al iniciar sesión y al renovar, e incluir las cookies. Solo funciona desde los orígenes de `WEB_ORIGINS`.
- **Móvil (`MOVIL`):** recibe el token de renovación en el JSON y lo envía en `refresh_token`. Se rechaza si la petición procede de un navegador, así que no se puede probar desde Swagger.
- Las aplicaciones deben enviar una sola renovación a la vez: repetir un token ya usado cierra la sesión.

Las listas largas se piden por páginas, con `pagina` y `por_pagina` (20 por defecto y 100 como máximo). La respuesta contiene `elementos` y `total`. Las de clientes, RUC, direcciones y cuentas admiten `activo=true` o `activo=false`.

En los cambios (`PATCH`), los campos que no se envían no cambian. Un cliente, un RUC o una dirección inactivos son de solo lectura, incluido lo que contienen, salvo para reactivarlos.

Corregir un número de RUC exige `"confirma_correccion": true`. Quien lo envía declara que el anterior tenía un error y que el RUC sigue siendo de la misma entidad. La declaración queda en la auditoría, con los dos números; el sistema no puede comprobar que sea cierta. Corregir un correo exige `"confirma_identidad": true`, con la misma finalidad, y cierra todas las sesiones de esa persona. Si el RUC ya tiene incidencias, un técnico necesita además el permiso `RUC_CORREGIR_CON_INCIDENCIAS`, que está deshabilitado mientras el administrador no lo active.

### Cuentas, desactivación y recuperación

- **Registrar una cuenta** devuelve una contraseña temporal **una sola vez**. Si se pierde, el administrador genera un enlace de recuperación.
- **Los datos de una cuenta inactiva** se pueden corregir si su organización está activa. La cuenta sigue inactiva y sus sesiones, cerradas.
- **Desactivar un cliente o una cuenta** cierra las sesiones afectadas y revoca sus enlaces. Reactivar no las recupera.
- **Una desactivación puede rechazarse** con `409`:

| `codigo` | Motivo |
|---|---|
| `USUARIOS_AFECTADOS` | Es la dirección principal de usuarios activos. La respuesta los enumera: cámbiales antes la dirección |
| `ULTIMA_DIRECCION` | Es la última dirección activa del RUC |
| `ULTIMO_RUC_SIN_CONFIRMAR` | Es el último RUC activo del cliente. Se admite con `"confirma_ultimo_ruc": true` |

- **Un enlace de recuperación** sirve una vez y durante 24 horas. La respuesta contiene su `token`, que no se puede volver a consultar. Quien lo tenga puede fijar la contraseña: entrégalo únicamente a su dueño, después de verificar su identidad.
- Un enlace nuevo revoca el anterior, y cambiar la contraseña revoca el pendiente. Cada cuenta admite 3 cada 15 minutos. Usarlo cierra todas las sesiones, pero no levanta un bloqueo por intentos fallidos.

### Conversaciones, incidencias y atención

Cada persona del cliente tiene una conversación. Al reportar un problema se crea en ella una incidencia, que espera en una bandeja común hasta que un técnico la acepta.

| Endpoint | Función |
|---|---|
| `GET /conversations` | La propia. Un jefe ve también las de sus trabajadores y un administrador, las de sus clientes. Los técnicos no tienen acceso |
| `GET`, `POST /conversations/{id}/messages` | Leer toda la conversación o, solo su dueño, escribir fuera de una incidencia. Los técnicos no ven esos mensajes |
| `GET /incidents/rucs` | RUC que se pueden elegir al reportar |
| `POST /incidents` | Reportar un problema y pedir un técnico |
| `GET /incidents`, `GET /incidents/{id}` | Consultar las que corresponden a cada persona |
| `PATCH /incidents/{id}` | Corregir el título (técnico responsable o administrador) |
| `GET`, `POST /incidents/{id}/messages` | Leer los mensajes de una incidencia o escribir en ella |
| `POST /incidents/{id}/attention-request` | «Hablar con un técnico» |
| `GET /attention/tray` | La bandeja: solo el número de cada incidencia y desde cuándo espera |
| `POST /incidents/{id}/accept` | Aceptarla. Gana la primera persona |
| `GET /attention/pending` | Reservas y derivaciones que esperan mi respuesta |
| `GET /attention/technicians` | Técnicos a los que se puede asignar o derivar |
| `POST /incidents/{id}/assignment`, `/assignment/cancel` y `/assignment/reject` | El administrador la reserva para un técnico o cancela la reserva; el técnico puede rechazarla |
| `POST /incidents/{id}/transfer`, `/transfer/accept`, `/transfer/reject` y `/transfer/cancel` | Proponerla a otro técnico, que acepta o rechaza |
| `POST /incidents/{id}/interventions` | Anotar un trabajo hecho fuera del chat |
| `PUT /incidents/{id}/priority` | Fijar la prioridad, con su motivo |
| `GET /incidents/{id}/affected-person`, `/assignments` y `/events` | Datos de la persona, quién la atendió y el historial interno (solo personal de soporte) |
| `POST /incidents/{id}/resolve` | Darla por resuelta |
| `POST /incidents/{id}/confirm` y `/continue` | El cliente confirma, con 1 a 5 estrellas, o indica que el problema continúa |
| `POST /incidents/{id}/reopen` | Reabrirla si se cerró por falta de confirmación |
| `GET /notifications` y `/notifications/unread` | Avisos propios y cuántos quedan sin leer |
| `POST /notifications/read` y `/notifications/{id}/read` | Marcar todos como leídos, o uno |

El cliente ve otros nombres de estado, y nunca la prioridad, el responsable ni el historial interno:

| Personal de soporte | Cliente | Significado |
|---|---|---|
| `ABIERTA` | `PENDIENTE` | Espera a un técnico |
| `EN_ATENCION` | `ATENDIDO` | Tiene un responsable |
| `RESUELTA` | `POR_CONFIRMAR` | El cliente tiene 48 horas para responder. Después se cierra por falta de confirmación |
| `CERRADA` | `CERRADA` | Solo se puede reabrir si nadie la confirmó. Su técnico tiene entonces 2 horas para responder o vuelve a la bandeja |

**Suspensión.** Al desactivar un RUC o un cliente, sus incidencias sin cerrar quedan suspendidas: se pueden leer, pero no cambiar. Lo que se rechaza por ese motivo responde `409` `INCIDENCIA_SUSPENDIDA` o, si lo inactivo es el cliente, `REGISTRO_INACTIVO`; `/accept` responde `INCIDENCIA_NO_DISPONIBLE`. Otros rechazos pueden ir antes, como `YA_NO_PENDIENTE`, si la reserva o la derivación indicada ya terminó, o `TECNICO_NO_DISPONIBLE`, si el técnico elegido no existe o no está activo. Al reactivarlo recuperan su estado, con los plazos completos. Al desactivar a un técnico, lo que atendía vuelve a la bandeja.

Las aplicaciones deben tener en cuenta que:

- **Repetir un envío no lo duplica** si lleva el mismo `identificador_envio`, un UUID que genera la aplicación para cada mensaje, reporte o solución. Hay que repetirlo si no llega respuesta o si llega un `500` o un `503`.
- **`409` `POSIBLES_DUPLICADOS`** al reportar enumera otras incidencias sin cerrar de esa persona con ese RUC. Si es un problema distinto, se envía otra vez con `"confirma_nueva": true`.
- **Al responder se indica a qué**, con el dato tal como se recibió: `fecha_resolucion` al confirmar o continuar, `fecha_cierre` al reabrir, y `oferta_id` al rechazar o cancelar una reserva y al aceptar, rechazar o cancelar una derivación. Así, una respuesta atrasada no vale para algo posterior. `/accept` no lleva ese dato: acepta la incidencia si está en la bandeja o si la reserva vigente es para quien la pide.
- **`503` `CUENTA_OCUPADA`** significa que otra operación usa lo mismo. No se guardó nada de lo pedido y se puede repetir.
- **`X-Segundo-Plano: 1`** debe acompañar a las consultas automáticas, como buscar mensajes nuevos: no cuentan como actividad y no alargan la sesión.
- **Los mensajes** se piden por tramos con `antes_de`, `despues_de` y `limite` (50 por defecto y 100 como máximo). `hay_mas` indica si quedan más.

Los errores incluyen un `codigo` fijo, como `CREDENCIALES_INVALIDAS`, `SESION_INVALIDA` o `CONTRASENA_TEMPORAL`, y nunca repiten los datos enviados. Con `DATOS_INVALIDOS`, `errores` indica cada campo y, si es un texto, qué regla no cumple. Un registro de otra empresa y uno inexistente reciben la misma respuesta: `SIN_AUTORIZACION`.

Si `/docs` responde `404`, comprueba que exista `.env` y que `DOCS_ENABLED` sea `true`; después, reinicia la API.

### Aplicar los plazos vencidos

```
python -m scripts.procesar_plazos
```

Cierra las incidencias que nadie confirmó y devuelve a la bandeja las reabiertas sin respuesta. Debe ejecutarse cada poco tiempo, por ejemplo cada minuto, en la base indicada en la configuración. Se puede repetir sin problema y no admite argumentos. Los plazos se cumplen a su hora aunque se retrase, porque la API también los aplica al consultar; el programa hace que los avisos lleguen aunque nadie la esté usando.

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

### Auditoría: solo insertar y consultar

La migración `6986b7ea07e2` retira al usuario de la aplicación los permisos para modificar, borrar o vaciar `registro_actividad`. Consecuencias:

- PostgreSQL tampoco permite borrar proveedoras ni usuarios, porque para hacerlo necesitaría esos permisos. En esta aplicación se desactivan; no se borran.
- No es una protección absoluta: ese usuario es el propietario de la tabla y podría devolverse los permisos o eliminarla. Impedirlo exige usar un usuario para las migraciones y otro para la aplicación, algo que se debe decidir antes de desplegar.

La migración `5d910ffb14e5` hace lo mismo con los mensajes, el historial de las incidencias y las evaluaciones. Las conversaciones, las incidencias, sus solicitudes, asignaciones y derivaciones cambian de estado, pero tampoco se pueden borrar.

### Permisos por rol

`app/services/permissions.py` contiene la lista de permisos y las operaciones: crear los de una proveedora nueva, consultarlos, comprobar uno y cambiarlo.

- Se leen de PostgreSQL en cada operación, así que un cambio afecta a la siguiente.
- Cada cambio se anota en `registro_actividad` dentro de la misma transacción.
- Ninguna de estas funciones confirma los cambios: quien las llame debe ejecutar `session.commit()`.

Para añadir un permiso hacen falta dos cosas: incluirlo en la lista y crear una migración que añada su valor a las proveedoras existentes. Mientras falte la fila, el permiso está denegado.

### Requisito del servidor: `pg_c_utf8`

Una proveedora no puede tener dos clientes cuyo nombre solo se diferencie en las mayúsculas, como «Bodega Ñandú» y «BODEGA ÑANDÚ». Las tildes y la ñ sí distinguen: «Peña» y «Pena» son nombres diferentes. Para comparar igual en cualquier servidor, el índice usa la colación `pg_c_utf8` (también los de correos y nombres de usuario), incluida en PostgreSQL desde la versión 17. Solo funciona en bases con codificación `UTF8`.

La comparación está pensada para nombres en español. No garantiza la equivalencia completa en todos los alfabetos ni entre todas las representaciones Unicode:

- Algunas letras no se emparejan con su mayúscula. Por ejemplo, «ΟΣ» y «ος», en griego, se admiten como nombres distintos.
- Un mismo carácter puede escribirse de varias formas. «Ñ» puede ser un solo carácter o una «N» seguida de una tilde: se ven igual, pero PostgreSQL las distingue. La aplicación las unifica antes de guardar; quien escriba directamente en la base podría crear duplicados.

**Todavía no se ha comprobado en Cloud SQL.** Antes de desplegar, ejecuta allí esta consulta en la base que se vaya a usar. Debe devolver `UTF8` y `bodega ñandú`; si da un error, la migración no podrá aplicarse:

```sql
SELECT current_setting('server_encoding'), lower('BODEGA ÑANDÚ' COLLATE "pg_c_utf8");
```

## 6. Crear la primera proveedora

Este script crea la primera empresa proveedora, sus permisos y su administrador. Se ejecuta una sola vez en cada base, después de aplicar las migraciones:

```
python -m scripts.inicializar
```

> **Escribe en la base indicada en la configuración.** Las variables de entorno `DB_*` tienen prioridad sobre `.env` (apartado 3), así que podría no ser la que esperas. El script muestra a cuál está conectado de verdad: compruébalo antes de escribir su nombre para continuar.

> **Antes de guardar datos reales, cambia las contraseñas locales de PostgreSQL que se hayan compartido,** por ejemplo en un chat, un correo o una captura de pantalla. También las que sean cortas o fáciles de adivinar. Hasta entonces, usa solo datos ficticios.

1. Pide los datos. Todos son obligatorios, salvo los teléfonos.
2. Muestra una contraseña temporal **una sola vez** y pide confirmar que la guardaste. El administrador deberá cambiarla en su primer inicio de sesión.
3. Crea todo junto. Si cancelas con `Ctrl + C` o algo falla antes de guardar, no se crea nada.

- Si ya existe una proveedora, se detiene sin modificarla. Si encuentra datos incompletos, indica qué falta y no intenta repararlos.
- No admite argumentos. No escribas contraseñas en el comando: quedarían en el historial de la terminal.
- Solo funciona directamente en una terminal: rechaza guardar o enviar su salida a otro lugar, porque incluiría la contraseña. No lo ejecutes mientras grabas la terminal, por ejemplo con `Start-Transcript`, y ciérrala al terminar.
- Si la terminal de Git Bash lo rechaza, usa PowerShell.

**Si falla justo al guardar,** por ejemplo porque se corta la conexión, el script busca al administrador que intentó crear y comprueba que sea exactamente el mismo, incluido el hash de su contraseña. No repite la operación y tarda como máximo 20 segundos. Si se agota ese tiempo o pulsas `Ctrl + C` mientras comprueba, el resultado es incierto. Puede responder:

| Resultado | Qué hacer |
|---|---|
| Sí se guardaron | La contraseña mostrada es la correcta |
| No se ha creado nada | Descarta la contraseña y vuelve a ejecutar el script |
| Resultado incierto | Conserva la contraseña, sin darla por válida, y anota la base y el servidor que indica el mensaje |

Tras un resultado incierto, vuelve a ejecutar el script cuando la base funcione. **Comprueba que muestra la misma base y el mismo servidor:** lo que ocurra en otra base no demuestra nada sobre el primer intento.

- **Si termina de crear la proveedora en esa misma base,** el primer intento no se guardó. Descarta la contraseña anterior y usa la nueva.
- **Si dice que ya existe una proveedora,** pudo guardarse el primer intento o crearla otra persona. Conserva la primera contraseña hasta comprobarla al iniciar sesión.
- **Que vuelva a pedir los datos no demuestra nada:** el primer intento todavía podría guardarse.

Si el guardado se queda esperando sin responder, pulsa `Ctrl + C`: el script dejará de esperar, en unos 10 segundos como máximo, y hará la comprobación.

### Si el administrador olvida su contraseña

Nadie dentro del sistema puede generarle un enlace. Lo hace este script, en la base indicada en la configuración:

```
python -m scripts.enlace_administrador
```

1. Muestra la base a la que está conectado y pide escribir su nombre.
2. Pide el correo del administrador y confirmar que se verificó su identidad.
3. Muestra el token **una sola vez**. El administrador lo usa en **POST /auth/recovery** con su contraseña nueva.

Tiene los mismos límites que los demás enlaces y las mismas precauciones que el script anterior: sin argumentos, solo en una terminal y sin grabarla. Si falla o se interrumpe al guardar, no muestra ningún token: vuelve a ejecutarlo. El enlace pudo llegar a crearse y, en ese caso, cuenta para el límite de 3 cada 15 minutos.

## 7. Ejecutar las pruebas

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

### Permisos y aislamiento entre empresas

| Archivo de `tests/` | Contenido |
|---|---|
| `access_matrix.py` | Tabla con lo que puede hacer cada rol en cada endpoint, y un escenario con dos proveedoras ficticias |
| `test_isolation_api.py` | Nadie ve, cuenta ni cambia lo que está fuera de su alcance |
| `test_role_access_api.py` | Cada permiso por separado, los límites de cada rol y las cuentas suspendidas |
| `test_full_journey.py` | Una incidencia de principio a fin, en dos proveedoras a la vez y con los cuatro roles |
| `test_many_at_once.py` | Varias personas y el programa de los plazos trabajando a la vez sobre las mismas incidencias |

**Al añadir un endpoint con datos de una proveedora**, una prueba falla hasta que figure en la tabla `ACCESS`. Escribe allí quién puede usarlo según los requisitos aprobados, no según lo que haga el código: si se copiara de él, un error parecería correcto. Si recibe datos, añade también una petición de ejemplo en `World.request`.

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
| `Field required` | Falta una variable `DB_*` o `JWT_SECRET` en `.env`. Compárala con `.env.example` y guarda el archivo |
| `Value should have at least 1 item` en `db_password` | `DB_PASSWORD` está vacía |
| `ORIGEN_NO_AUTORIZADO` al iniciar sesión | La dirección de la web no está en `WEB_ORIGINS`, falta `X-Soporte-Web: 1` o un navegador declaró `MOVIL` |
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
│   ├── core/passwords.py  # Política, hash Argon2id y contraseñas temporales
│   ├── core/tokens.py     # Tokens firmados de acceso y de renovación
│   ├── db/base.py         # Clase base de los modelos y nombres de las restricciones
│   ├── db/session.py      # Motor y sesiones de SQLAlchemy, en UTC
│   ├── models/            # Tablas: organizaciones, usuarios, acceso, permisos, auditoría e incidencias
│   ├── services/          # Operaciones: autenticación, recuperación, sesiones, organizaciones, cuentas, incidencias, atención, avisos, permisos, auditoría e inicialización
│   ├── services/fields.py # Limpieza y validación de los textos
│   ├── services/deadlines.py # Plazos de 48 y 2 horas
│   ├── services/suspension.py # Incidencias suspendidas y técnicos desactivados
│   ├── services/changes.py # Cambios con permiso, reserva y auditoría
│   ├── services/reservations.py # Turnos para operaciones simultáneas
│   ├── api/auth.py        # Endpoints de autenticación
│   ├── api/sessions.py    # Endpoints de las sesiones propias
│   ├── api/permissions.py # Endpoints de los permisos por rol
│   ├── api/organizations.py # Endpoints de clientes, RUC y direcciones
│   ├── api/users.py       # Endpoints de cuentas y direcciones asignadas
│   ├── api/incidents.py   # Endpoints de conversaciones, incidencias y mensajes
│   ├── api/attention.py   # Endpoints de la bandeja, reservas, derivaciones e intervenciones
│   ├── api/resolution.py  # Endpoints para resolver, confirmar y reabrir
│   ├── api/notifications.py # Endpoints de los avisos
│   ├── api/hashing.py     # Hilos propios para calcular contraseñas
│   ├── api/pages.py       # Identificadores y listas por páginas
│   ├── api/security.py    # Identificación, origen de la petición y cookie
│   ├── api/errors.py      # Respuestas de error sin datos sensibles
│   └── api/health.py      # Endpoint /health
├── migrations/            # Alembic; las migraciones están en versions/
├── scripts/               # Crear la primera proveedora, recuperar a su administrador y aplicar los plazos
├── tests/                 # Pruebas automatizadas
├── .env.example           # Plantilla para desarrollo
├── .env.test.example      # Plantilla para pruebas
├── alembic.ini            # Configuración de Alembic, sin credenciales
├── pytest.ini             # Configuración de pytest
├── requirements.txt
└── requirements-dev.txt
```
