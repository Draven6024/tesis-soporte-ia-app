"""Quién puede hacer qué, según el documento maestro, y un escenario para comprobarlo.

La tabla se escribió a partir de las reglas aprobadas y no del código de la aplicación:
si se copiara de él, un error parecería correcto. El número que acompaña a cada grupo es
la sección del documento maestro (v3.14). Todos los datos son ficticios.
"""

from dataclasses import dataclass, field
from itertools import count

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

# Los 13 permisos del técnico y los 3 del jefe (5.5).
CONSULTAR = "CLIENTES_CONSULTAR"
PERMISSIONS = {
    TECNICO: {
        CONSULTAR,
        "CLIENTES_REGISTRAR",
        "CLIENTES_MODIFICAR",
        "CLIENTES_CAMBIAR_ESTADO",
        "RUC_REGISTRAR_MODIFICAR",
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


def who(tecnico=None, jefe=None, *, admin=ALWAYS):
    """Qué necesita cada rol. Quien no aparece no puede; el trabajador, nunca (5.3)."""
    roles = {ADMIN: admin, TECNICO: tecnico, JEFE: jefe}
    return {rol: needed for rol, needed in roles.items() if needed}


NOBODY = {}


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
    ("PATCH", "/rucs/{id}"): {"ruc": who("RUC_REGISTRAR_MODIFICAR")},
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
}

CASES = [(operation, target) for operation, by in ACCESS.items() for target in by]


def needs(rol, operation, target):
    """Lo que ese rol necesita, o None si no puede hacerlo nunca."""
    return ACCESS[operation][target].get(rol)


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


@dataclass
class Provider:
    mark: str
    id: int
    actors: dict
    accounts: dict
    companies: list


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
        actors = [*provider.actors.values()]
        actors += [id for c in provider.companies for id in c.actors.values()]
        connection.execute(
            text(
                "UPDATE usuario SET debe_cambiar_contrasena = false"
                " WHERE id = ANY(:ids)"
            ),
            {"ids": actors},
        )
        return provider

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
        company = company or self.companies_of(actor)[-1]
        if target in (JEFE, TRABAJADOR):
            return company.accounts[target]
        return getattr(company, target)

    @staticmethod
    def _records(provider, company, target):
        """Todos los registros de ese tipo."""
        if isinstance(target, Rol):
            owner = provider if target in (ADMIN, TECNICO) else company
            return [owner.actors[target], owner.accounts[target]]
        return {
            "client": [company.client],
            "ruc": company.rucs,
            "address": company.addresses,
        }[target]

    def out_of_reach(self, actor, operation, target):
        """Todos los registros de ese tipo que la tabla no le permite usar así.

        Si su rol no puede hacerlo nunca, son todos. Si puede, los de otra proveedora,
        los de otro cliente cuando es un jefe, y siempre su propia cuenta.
        """
        allowed = needs(actor.rol, operation, target) is not None
        found = set()
        for provider in self.providers.values():
            for company in provider.companies:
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
        }
        return method, path.replace("{id}", str(id)), bodies.get(operation)
