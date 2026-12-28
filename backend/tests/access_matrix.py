"""Quién puede hacer qué, según el documento maestro, y un escenario para comprobarlo.

La tabla se escribió a partir de las reglas aprobadas y no del código de la aplicación:
si se copiara de él, un error parecería correcto. El número que acompaña a cada grupo es
la sección del documento maestro (v3.16). Todos los datos son ficticios.
"""

from dataclasses import dataclass, field
from itertools import count
from uuid import uuid4

from api_tools import MOVIL, Device
from integrity_tools import RUC_B, create_provider, insert
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import ApiSettings
from app.models import Rol
from app.services import sessions

ADMIN, TECNICO, JEFE, TRABAJADOR = Rol
MISSING = 2**63 - 1

DENIED = (403, "SIN_AUTORIZACION")
SUCCESS = (200, 201, 204)


def reason(response):
    """El código de la respuesta y, si es un rechazo, su motivo."""
    if response.status_code in SUCCESS:
        return response.status_code, None
    return response.status_code, response.json()["codigo"]


# --- La tabla ---

# Los 14 permisos del técnico y los 3 del jefe (5.5).
CONSULTAR = "CLIENTES_CONSULTAR"
WITH_HISTORY = "RUC_CORREGIR_CON_INCIDENCIAS"
PERMISSIONS = {
    TECNICO: {
        CONSULTAR,
        "CLIENTES_REGISTRAR",
        "CLIENTES_MODIFICAR",
        "CLIENTES_CAMBIAR_ESTADO",
        "RUC_REGISTRAR_MODIFICAR",
        WITH_HISTORY,
        "RUC_CAMBIAR_ESTADO",
        "DIRECCIONES_REGISTRAR_MODIFICAR",
        "DIRECCIONES_CAMBIAR_ESTADO",
        "JEFES_REGISTRAR_MODIFICAR",
        "JEFES_CAMBIAR_ESTADO",
        "TRABAJADORES_REGISTRAR_MODIFICAR",
        "TRABAJADORES_CAMBIAR_ESTADO",
        "ASIGNACIONES_GESTIONAR",
    },
    JEFE: {
        "TRABAJADORES_REGISTRAR_MODIFICAR",
        "TRABAJADORES_CAMBIAR_ESTADO",
        "ASIGNACIONES_GESTIONAR",
    },
}

# Puede hacerlo por su rol, sin un permiso que se pueda deshabilitar.
ALWAYS = "SIEMPRE"


def who(tecnico=None, jefe=None, trabajador=None, *, admin=ALWAYS):
    """Qué necesita cada rol. Quien no aparece no puede.

    El trabajador no gestiona nada (5.3): solo usa conversaciones, incidencias y avisos.
    """
    roles = {ADMIN: admin, TECNICO: tecnico, JEFE: jefe, TRABAJADOR: trabajador}
    return {rol: needed for rol, needed in roles.items() if needed}


NOBODY = {}
EVERYONE = who(ALWAYS, ALWAYS, ALWAYS)
# Los usuarios de un cliente (6.1, 6.3 y 6.5).
CLIENT = who(None, ALWAYS, ALWAYS, admin=None)


def accounts(suffix, *, seen=False):
    """Una operación sobre la cuenta de cada rol (4.5, 5.3 y 5.5).

    Ninguna regla permite gestionar administradores. A los técnicos, solo ellos.
    """
    return {
        ADMIN: NOBODY,
        TECNICO: who(),
        JEFE: who(CONSULTAR if seen else f"JEFES_{suffix}"),
        TRABAJADOR: who(
            CONSULTAR if seen else f"TRABAJADORES_{suffix}",
            ALWAYS if seen else f"TRABAJADORES_{suffix}",
        ),
    }


# Un enlace de recuperación solo lo genera el administrador; el suyo, un script (10.4).
LINKS = {ADMIN: NOBODY, TECNICO: who(), JEFE: who(), TRABAJADOR: who()}

# Corregir el correo de una cuenta que ya se ha usado: solo el administrador (10.5).
USED_EMAIL = {ADMIN: NOBODY, TECNICO: who(), JEFE: who(), TRABAJADOR: who()}

# Operación → registro afectado → rol que actúa → permiso que necesita.
#
# Tres casos concretan las reglas, porque el documento maestro no los menciona tal cual:
# - El administrador puede abrir la ficha de un técnico: el documento habla de la lista.
# - Un jefe no ve a otros jefes de su MYPE: solo se dice que ve a sus trabajadores.
# - El administrador recibe vacías las direcciones de un técnico, que no puede tener.
ACCESS = {
    # Permisos: solo el administrador (5.5).
    ("GET", "/permissions"): {None: who()},
    ("PATCH", "/permissions"): {None: who()},
    # Clientes (5.3 y 5.5). El jefe siempre ve los datos de su MYPE.
    ("GET", "/clients"): {None: who(CONSULTAR, ALWAYS)},
    ("POST", "/clients"): {None: who("CLIENTES_REGISTRAR")},
    ("GET", "/clients/{id}"): {"client": who(CONSULTAR, ALWAYS)},
    ("PATCH", "/clients/{id}"): {"client": who("CLIENTES_MODIFICAR")},
    ("POST", "/clients/{id}/deactivate"): {"client": who("CLIENTES_CAMBIAR_ESTADO")},
    ("POST", "/clients/{id}/reactivate"): {"client": who("CLIENTES_CAMBIAR_ESTADO")},
    # RUC (5.4 a 5.6).
    ("GET", "/clients/{id}/rucs"): {"client": who(CONSULTAR, ALWAYS)},
    ("POST", "/clients/{id}/rucs"): {"client": who("RUC_REGISTRAR_MODIFICAR")},
    # Con incidencias hace falta otro permiso, además del habitual (M8).
    ("PATCH", "/rucs/{id}"): {
        "ruc": who("RUC_REGISTRAR_MODIFICAR"),
        "used_ruc": who(WITH_HISTORY),
    },
    ("POST", "/rucs/{id}/deactivate"): {"ruc": who("RUC_CAMBIAR_ESTADO")},
    ("POST", "/rucs/{id}/reactivate"): {"ruc": who("RUC_CAMBIAR_ESTADO")},
    # Direcciones (5.4 a 5.6).
    ("GET", "/rucs/{id}/addresses"): {"ruc": who(CONSULTAR, ALWAYS)},
    ("POST", "/rucs/{id}/addresses"): {"ruc": who("DIRECCIONES_REGISTRAR_MODIFICAR")},
    ("PATCH", "/addresses/{id}"): {"address": who("DIRECCIONES_REGISTRAR_MODIFICAR")},
    ("POST", "/addresses/{id}/deactivate"): {
        "address": who("DIRECCIONES_CAMBIAR_ESTADO")
    },
    ("POST", "/addresses/{id}/reactivate"): {
        "address": who("DIRECCIONES_CAMBIAR_ESTADO")
    },
    # Listas y registro de cuentas (4.5 y 5.5). El jefe ve a sus trabajadores.
    ("GET", "/technicians"): {None: who()},
    ("POST", "/technicians"): {None: who()},
    ("GET", "/clients/{id}/managers"): {"client": who(CONSULTAR)},
    ("POST", "/clients/{id}/managers"): {"client": who("JEFES_REGISTRAR_MODIFICAR")},
    ("GET", "/clients/{id}/workers"): {"client": who(CONSULTAR, ALWAYS)},
    ("POST", "/clients/{id}/workers"): {
        "client": who(
            "TRABAJADORES_REGISTRAR_MODIFICAR", "TRABAJADORES_REGISTRAR_MODIFICAR"
        )
    },
    # Una cuenta: depende también de su rol.
    ("GET", "/users/{id}"): accounts("", seen=True),
    ("PATCH", "/users/{id}"): accounts("REGISTRAR_MODIFICAR"),
    # Mientras la cuenta no se haya usado. Después, USED_EMAIL (10.5).
    ("POST", "/users/{id}/email-correction"): accounts("REGISTRAR_MODIFICAR"),
    ("POST", "/users/{id}/deactivate"): accounts("CAMBIAR_ESTADO"),
    ("POST", "/users/{id}/reactivate"): accounts("CAMBIAR_ESTADO"),
    ("POST", "/users/{id}/recovery-link"): LINKS,
    ("POST", "/users/{id}/recovery-link/revoke"): LINKS,
    # Direcciones asignadas: solo las tienen los usuarios de un cliente (5.4).
    ("GET", "/users/{id}/addresses"): accounts("", seen=True),
    ("PUT", "/users/{id}/addresses"): {
        ADMIN: NOBODY,
        TECNICO: NOBODY,
        JEFE: who("ASIGNACIONES_GESTIONAR"),
        TRABAJADOR: who("ASIGNACIONES_GESTIONAR", "ASIGNACIONES_GESTIONAR"),
    },
    # Conversaciones: los técnicos no las leen (6.2) y solo escribe su dueño.
    ("GET", "/conversations"): {None: who(None, ALWAYS, ALWAYS)},
    ("GET", "/conversations/{id}/messages"): {
        "conversation": who(None, ALWAYS, ALWAYS)
    },
    ("POST", "/conversations/{id}/messages"): {"own_conversation": CLIENT},
    # Incidencias (6.2 a 6.8). Atender es una función básica, no un permiso.
    ("GET", "/incidents/rucs"): {None: CLIENT},
    ("POST", "/incidents"): {None: CLIENT},
    ("GET", "/incidents"): {None: EVERYONE},
    ("GET", "/incidents/{id}"): {"incident": EVERYONE},
    ("PATCH", "/incidents/{id}"): {"incident": who(ALWAYS)},
    ("GET", "/incidents/{id}/messages"): {"incident": EVERYONE},
    ("POST", "/incidents/{id}/messages"): {"incident": EVERYONE},
    ("GET", "/incidents/{id}/events"): {"incident": who(ALWAYS)},
    # Atención (7 y 8). Antes de aceptar, una incidencia de la proveedora solo se puede
    # aceptar o, si la reservaron o derivaron a esa persona, rechazar.
    ("GET", "/attention/tray"): {None: who(ALWAYS)},
    ("GET", "/attention/pending"): {None: who(ALWAYS)},
    ("GET", "/attention/technicians"): {None: who(ALWAYS)},
    ("POST", "/incidents/{id}/accept"): {"offered": who(ALWAYS)},
    ("POST", "/incidents/{id}/attention-request"): {"incident": CLIENT},
    ("POST", "/incidents/{id}/assignment"): {"incident": who()},
    ("POST", "/incidents/{id}/assignment/cancel"): {"incident": who()},
    # Solo se reservan y se derivan a técnicos: nunca a un administrador.
    ("POST", "/incidents/{id}/assignment/reject"): {
        "offered": who(ALWAYS, admin=None)
    },
    ("POST", "/incidents/{id}/transfer"): {"incident": who(ALWAYS)},
    ("POST", "/incidents/{id}/transfer/accept"): {"offered": who(ALWAYS, admin=None)},
    ("POST", "/incidents/{id}/transfer/reject"): {"offered": who(ALWAYS, admin=None)},
    ("POST", "/incidents/{id}/transfer/cancel"): {"incident": who(ALWAYS)},
    # Resolver: solo quien la atiende. Confirmar, continuar y reabrir: el cliente (6.7).
    ("POST", "/incidents/{id}/resolve"): {"incident": who(ALWAYS, admin=None)},
    ("POST", "/incidents/{id}/confirm"): {"incident": CLIENT},
    ("POST", "/incidents/{id}/continue"): {"incident": CLIENT},
    ("POST", "/incidents/{id}/reopen"): {"incident": CLIENT},
    ("POST", "/incidents/{id}/interventions"): {"incident": who(ALWAYS)},
    ("PUT", "/incidents/{id}/priority"): {"incident": who(ALWAYS)},
    ("GET", "/incidents/{id}/affected-person"): {"incident": who(ALWAYS)},
    ("GET", "/incidents/{id}/assignments"): {"incident": who(ALWAYS)},
    # Avisos: cada persona, los suyos (11).
    ("GET", "/notifications"): {None: EVERYONE},
    ("GET", "/notifications/unread"): {None: EVERYONE},
    ("POST", "/notifications/read"): {None: EVERYONE},
    ("POST", "/notifications/{id}/read"): {"notification": EVERYONE},
}

CASES = [(operation, target) for operation, by in ACCESS.items() for target in by]


def needs(rol, operation, target):
    """Lo que ese rol necesita, o None si no puede hacerlo nunca."""
    return ACCESS[operation][target].get(rol)


# Permisos que no bastan por sí solos.
ALSO_NEEDS = {WITH_HISTORY: "RUC_REGISTRAR_MODIFICAR"}


def permitted(rol, case, granted):
    """Si ese rol puede hacerlo teniendo solo esos permisos."""
    needed = needs(rol, *case)
    return needed in granted and ALSO_NEEDS.get(needed, needed) in granted


# --- El escenario ---


@dataclass
class Company:
    """Un cliente. Lo que se modifica no es de quien actúa, para no cerrar su sesión."""

    mark: str
    client: int
    ruc: int = None
    address: int = None
    main_ruc: int = None
    main_address: int = None
    rucs: list = field(default_factory=list)
    addresses: list = field(default_factory=list)
    actors: dict = field(default_factory=dict)
    accounts: dict = field(default_factory=dict)
    # De cada usuario del cliente: su conversación y una incidencia suya.
    conversations: dict = field(default_factory=dict)
    incidents: dict = field(default_factory=dict)


@dataclass
class Provider:
    mark: str
    id: int
    actors: dict
    accounts: dict
    companies: list
    # Un aviso de cada persona.
    notifications: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Actor:
    """Quién actúa: su rol y, si es de un cliente, cuál de los dos."""

    provider: str
    rol: Rol
    company: int | None = None

    def __str__(self):
        number = "" if self.company is None else self.company + 1
        return f"{self.rol}-{self.provider}{number}"


ACTORS = [
    actor
    for provider in "AB"
    for actor in (
        Actor(provider, ADMIN),
        Actor(provider, TECNICO),
        *(Actor(provider, rol, n) for rol in (JEFE, TRABAJADOR) for n in (0, 1)),
    )
]


class World:
    """Dos proveedoras, A y B, cada una con dos clientes completos.

    Todos los textos de un cliente llevan su marca, como «Marca-A1»: si aparece en una
    respuesta que no le corresponde, se ha filtrado un dato.
    """

    def __init__(self, app, engine, people):
        self.app, self.engine, self._numbers = app, engine, count(1)
        with Session(engine) as session, session.begin():
            other = create_provider(session, "b", RUC_B)
            self.providers = {
                "A": self._complete(session.connection(), "A", people),
                "B": self._complete(session.connection(), "B", other),
            }

    def ruc_number(self):
        return f"20{5 * 10**8 + next(self._numbers)}"

    def email(self):
        return f"persona{next(self._numbers)}@x.example"

    def _complete(self, connection, label, data):
        def user(rol, mark, **owner):
            id = insert(
                connection,
                "usuario",
                rol=rol,
                nombres=mark,
                correo=self.email(),
                debe_cambiar_contrasena=True,  # Todavía sin usar.
                **owner,
            )
            if rol in (JEFE, TRABAJADOR):
                insert(connection, "conversacion", usuario_id=id, **owner)
            return id

        def rename(table, column, id, value):
            query = f"UPDATE {table} SET {column} = :value WHERE id = :id"
            connection.execute(text(query), {"value": value, "id": id})

        mark, id = f"Marca-{label}", data["id"]
        rename("empresa_proveedora", "razon_social", id, mark)
        for rol in Rol:
            own = mark if rol in (ADMIN, TECNICO) else mark + "1"
            rename("usuario", "nombres", data[rol], own)
        rename("usuario", "nombres", data["second_admin"], mark)
        provider = Provider(
            mark,
            id,
            actors={ADMIN: data[ADMIN], TECNICO: data[TECNICO]},
            accounts={
                ADMIN: data["second_admin"],
                TECNICO: user(TECNICO, mark, empresa_proveedora_id=id),
            },
            companies=[],
        )
        for number, key in enumerate(("client", "other_client"), start=1):
            company = Company(f"{mark}{number}", data[key])
            owner = {"cliente_empresarial_id": company.client}
            rename("cliente_empresarial", "nombre", company.client, company.mark)

            def ruc(company=company):
                return insert(
                    connection,
                    "ruc",
                    empresa_proveedora_id=id,
                    cliente_empresarial_id=company.client,
                    numero_ruc=self.ruc_number(),
                    razon_social=company.mark,
                )

            def address(ruc_id, company=company):
                street = f"Jr. {company.mark}"
                return insert(
                    connection, "direccion_ruc", ruc_id=ruc_id, direccion=street
                )

            company.main_ruc, company.ruc = ruc(), ruc()
            company.main_address = address(company.main_ruc)
            company.address = address(company.main_ruc)
            company.rucs = [company.main_ruc, company.ruc]
            company.addresses = [company.main_address, company.address]
            company.addresses.append(address(company.ruc))
            for rol in (JEFE, TRABAJADOR):
                company.accounts[rol] = user(rol, company.mark, **owner)
                company.actors[rol] = (
                    data[rol] if number == 1 else user(rol, company.mark, **owner)
                )
            for user_id in (company.actors[TRABAJADOR], company.accounts[TRABAJADOR]):
                insert(
                    connection,
                    "usuario_direccion",
                    usuario_id=user_id,
                    ruc_id=company.main_ruc,
                    direccion_ruc_id=company.main_address,
                    **owner,
                )
            provider.companies.append(company)
            # Las de quienes actúan las atiende el técnico que actúa; las demás, el otro.
            for people, technician in (
                (company.actors, provider.actors[TECNICO]),
                (company.accounts, provider.accounts[TECNICO]),
            ):
                for user_id in people.values():
                    self._attend(connection, provider, company, user_id, technician)
        actors = [*provider.actors.values()]
        actors += [id for c in provider.companies for id in c.actors.values()]
        people = [*provider.actors.values(), *provider.accounts.values()]
        for company in provider.companies:
            people += [*company.actors.values(), *company.accounts.values()]
        for user_id in people:
            provider.notifications[user_id] = insert(
                connection, "notificacion", usuario_id=user_id
            )
        # Todos los permisos, también el que empieza deshabilitado.
        connection.execute(text("UPDATE permiso_rol SET habilitado = true"))
        connection.execute(
            text(
                "UPDATE usuario SET debe_cambiar_contrasena = false"
                " WHERE id = ANY(:ids)"
            ),
            {"ids": actors},
        )
        return provider

    @staticmethod
    def _attend(connection, provider, company, user_id, technician):
        """Una incidencia de esa persona, atendida por ese técnico."""
        conversation = connection.scalar(
            text("SELECT id FROM conversacion WHERE usuario_id = :id"), {"id": user_id}
        )
        incident = insert(
            connection,
            "incidencia",
            empresa_proveedora_id=provider.id,
            cliente_empresarial_id=company.client,
            conversacion_id=conversation,
            ruc_id=company.main_ruc,
            usuario_afectado_id=user_id,
            creado_por_usuario_id=user_id,
            tecnico_responsable_id=technician,
            estado="EN_ATENCION",
            titulo=company.mark,
        )
        connection.execute(
            text(
                "INSERT INTO asignacion_incidencia (incidencia_id,"
                " empresa_proveedora_id, tecnico_usuario_id, origen, estado,"
                " fecha_creacion, fecha_inicio)"
                " VALUES (:id, :p, :t, 'BANDEJA', 'VIGENTE', now(), now())"
            ),
            {"id": incident, "p": provider.id, "t": technician},
        )
        insert(
            connection,
            "mensaje",
            conversacion_id=conversation,
            incidencia_id=incident,
            remitente_usuario_id=user_id,
            contenido=company.mark,
            identificador_envio=uuid4(),
        )
        insert(connection, "evento_incidencia", incidencia_id=incident)
        company.conversations[user_id] = conversation
        company.incidents[user_id] = incident

    # --- Quién actúa ---

    def id_of(self, actor):
        provider = self.providers[actor.provider]
        owner = provider if actor.company is None else provider.companies[actor.company]
        return owner.actors[actor.rol]

    def device(self, actor):
        """Abre su sesión sin contraseña: el inicio de sesión ya tiene sus pruebas."""
        key = ApiSettings().jwt_secret
        device = Device(self.app, MOVIL)
        with Session(self.engine) as session:
            tokens = sessions.open_session(
                session,
                key,
                self.id_of(actor),
                tipo_dispositivo=sessions.TipoDispositivo.MOVIL,
            )
            device.access = tokens.access_token.get_secret_value()
            session.commit()
        return device

    # --- Sobre qué se actúa ---

    def companies_of(self, actor):
        """Los clientes que alcanza quien actúa."""
        companies = self.providers[actor.provider].companies
        return companies if actor.company is None else [companies[actor.company]]

    def own(self, actor, target, company=None):
        """Un registro de ese tipo dentro del alcance de quien actúa.

        Si no se indica un cliente, del último que alcanza.
        """
        if target is None:
            return None
        if target in (ADMIN, TECNICO):
            return self.providers[actor.provider].accounts[target]
        if target == "notification":
            person = self.id_of(actor)
            return self.providers[actor.provider].notifications[person]
        company = company or self.companies_of(actor)[-1]
        if target in (JEFE, TRABAJADOR):
            return company.accounts[target]
        worker = company.actors[TRABAJADOR]
        if target == "own_conversation":
            return company.conversations[company.actors.get(actor.rol, worker)]
        if target == "conversation":
            return company.conversations[worker]
        if target in ("incident", "offered"):
            return company.incidents[worker]
        return getattr(company, "main_ruc" if target == "used_ruc" else target)

    def _reaches(self, actor, company, user_id, target):
        """Lo que es de esa persona de un cliente a su alcance (5.3, 6.2 y 7.1)."""
        if target == "own_conversation" or actor.rol == TRABAJADOR:
            return user_id == self.id_of(actor)
        if actor.rol == JEFE:
            # Lo suyo y lo de sus trabajadores, no lo de otro jefe.
            workers = (company.actors[TRABAJADOR], company.accounts[TRABAJADOR])
            return user_id in (self.id_of(actor), *workers)
        if actor.rol == TECNICO:
            # Las que atiende. Las conversaciones, ninguna. Se le puede ofrecer cualquiera.
            if target == "offered":
                return True
            return target == "incident" and user_id in company.actors.values()
        return True

    @staticmethod
    def _records(provider, company, target):
        """Todos los registros de ese tipo."""
        if isinstance(target, Rol):
            owner = provider if target in (ADMIN, TECNICO) else company
            return [owner.actors[target], owner.accounts[target]]
        return {
            "client": [company.client],
            "ruc": company.rucs,
            "used_ruc": [company.main_ruc],
            "address": company.addresses,
        }[target]

    def out_of_reach(self, actor, operation, target):
        """Todos los registros de ese tipo que la tabla no le permite usar así.

        Si su rol no puede hacerlo nunca, son todos. Si puede, los de otra proveedora,
        los de otro cliente cuando es un jefe, y siempre su propia cuenta.
        """
        allowed = needs(actor.rol, operation, target) is not None
        found = set()
        if target == "notification":
            return sorted(
                id
                for provider in self.providers.values()
                for person, id in provider.notifications.items()
                if person != self.id_of(actor)
            )
        for provider in self.providers.values():
            for company in provider.companies:
                if target in ("conversation", "own_conversation", "incident", "offered"):
                    of_incidents = target in ("incident", "offered")
                    kind = "incidents" if of_incidents else "conversations"
                    mine = allowed and company in self.companies_of(actor)
                    found.update(
                        id
                        for person, id in getattr(company, kind).items()
                        if not (mine and self._reaches(actor, company, person, target))
                    )
                    continue
                if not (allowed and company in self.companies_of(actor)):
                    found.update(self._records(provider, company, target))
        if target == actor.rol:
            found.add(self.id_of(actor))
        return sorted(found)

    def request(self, actor, operation, id, company=None):
        """La petición, con datos válidos que no se repiten."""
        method, path = operation
        provider = self.providers[actor.provider]
        company = company or self.companies_of(actor)[-1]
        ruc = {
            "numero_ruc": self.ruc_number(),
            "razon_social": company.mark,
            "direccion": f"Jr. {company.mark}",
        }
        person = {
            "nombres": company.mark,
            "apellidos": "Peña",
            "correo": self.email(),
        }
        message = {
            "contenido": f"Hola, {company.mark}",
            "identificador_envio": str(uuid4()),
        }
        bodies = {
            ("PATCH", "/permissions"): {
                "rol": JEFE,
                "permiso": "ASIGNACIONES_GESTIONAR",
                "habilitado": False,
            },
            ("POST", "/clients"): {
                "nombre": f"{company.mark} {next(self._numbers)}",
                "correo": self.email(),
                "ruc": ruc,
            },
            ("PATCH", "/clients/{id}"): {"telefono": self.ruc_number()[2:]},
            ("POST", "/clients/{id}/rucs"): ruc,
            ("PATCH", "/rucs/{id}"): {
                "numero_ruc": ruc["numero_ruc"],
                "confirma_correccion": True,
            },
            ("POST", "/rucs/{id}/addresses"): {"direccion": ruc["direccion"]},
            ("PATCH", "/addresses/{id}"): {
                "direccion": f"{ruc['direccion']} {next(self._numbers)}"
            },
            ("POST", "/technicians"): person | {"nombres": provider.mark},
            ("POST", "/clients/{id}/managers"): person,
            ("POST", "/clients/{id}/workers"): person
            | {"direccion_principal_id": company.main_address},
            ("PATCH", "/users/{id}"): {"apellidos": f"Ñahui {self.ruc_number()}"},
            ("POST", "/users/{id}/email-correction"): {
                "correo": self.email(),
                "confirma_identidad": True,
            },
            ("PUT", "/users/{id}/addresses"): {
                "principal_id": company.address,
                "adicionales": [company.main_address],
            },
            ("POST", "/conversations/{id}/messages"): message,
            ("POST", "/incidents"): {
                "ruc_id": company.main_ruc,
                "descripcion": f"{company.mark} no imprime",
                "identificador_envio": str(uuid4()),
                "confirma_nueva": True,
            },
            ("PATCH", "/incidents/{id}"): {
                "titulo": f"{company.mark} {next(self._numbers)}"
            },
            ("POST", "/incidents/{id}/messages"): message,
            ("POST", "/incidents/{id}/assignment"): {
                "tecnico_id": provider.actors[TECNICO]
            },
            ("POST", "/incidents/{id}/transfer"): {
                "tecnico_id": provider.accounts[TECNICO],
                "motivo": f"Lo pide {company.mark}",
            },
            # A una que no existe: perform() indica la verdadera.
            **{
                ("POST", f"/incidents/{{id}}/{step}"): {"oferta_id": MISSING}
                for step in (
                    "assignment/cancel",
                    "assignment/reject",
                    "transfer/accept",
                    "transfer/reject",
                    "transfer/cancel",
                )
            },
            ("POST", "/incidents/{id}/interventions"): {
                "descripcion": f"Llamada a {company.mark}"
            },
            ("POST", "/incidents/{id}/resolve"): {"identificador_envio": str(uuid4())},
            ("POST", "/incidents/{id}/confirm"): {
                "calificacion": 4,
                "fecha_resolucion": "2026-01-01T00:00:00Z",
            },
            ("POST", "/incidents/{id}/continue"): {
                "fecha_resolucion": "2026-01-01T00:00:00Z"
            },
            ("POST", "/incidents/{id}/reopen"): {"fecha_cierre": "2026-01-01T00:00:00Z"},
            ("PUT", "/incidents/{id}/priority"): {
                "prioridad": "ALTA",
                "motivo": f"{company.mark} {next(self._numbers)}",
            },
        }
        return method, path.replace("{id}", str(id)), bodies.get(operation)
