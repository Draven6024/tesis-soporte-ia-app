"""Estructura de los modelos de conversaciones e incidencias.

No se conecta a PostgreSQL: comprueba qué declaran los modelos y el SQL que generan.
"""

import re

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex

from app.db.base import Base
from app.models import Conversacion, Incidencia, Mensaje
from app.models.incidents import (
    EstadoAsignacion,
    EstadoDerivacion,
    EstadoIncidencia,
    EstadoSolicitud,
    MotivoCierre,
    MotivoFin,
    OrigenAsignacion,
    OrigenSolicitud,
    Prioridad,
    TipoMensaje,
)

TIMESTAMP = "TIMESTAMP WITH TIME ZONE"
ID = ("BIGINT", False)
OPTIONAL_ID = ("BIGINT", True)
DATE = (TIMESTAMP, False)
OPTIONAL_DATE = (TIMESTAMP, True)

# Columna: (tipo, admite nulos). El id se comprueba aparte.
COLUMNS = {
    "conversacion": {
        "usuario_id": ID,
        "cliente_empresarial_id": ID,
        "fecha_creacion": DATE,
        "fecha_actualizacion": DATE,
    },
    "incidencia": {
        "empresa_proveedora_id": ID,
        "cliente_empresarial_id": ID,
        "conversacion_id": ID,
        "ruc_id": ID,
        "usuario_afectado_id": ID,
        "creado_por_usuario_id": ID,
        "tecnico_responsable_id": OPTIONAL_ID,
        "titulo": ("VARCHAR(200)", False),
        "estado": ("VARCHAR(20)", False),
        "prioridad_actual": ("VARCHAR(10)", True),
        "prioridad_sugerida_ia": ("VARCHAR(10)", True),
        "motivo_prioridad": ("VARCHAR(500)", True),
        "espera_respuesta": ("BOOLEAN", False),
        "fecha_creacion": DATE,
        "fecha_resolucion": OPTIONAL_DATE,
        "fecha_limite_confirmacion": OPTIONAL_DATE,
        "fecha_limite_respuesta": OPTIONAL_DATE,
        "fecha_suspension": OPTIONAL_DATE,
        "fecha_cierre": OPTIONAL_DATE,
        "motivo_cierre": ("VARCHAR(30)", True),
    },
    "mensaje": {
        "conversacion_id": ID,
        "incidencia_id": OPTIONAL_ID,
        "remitente_usuario_id": OPTIONAL_ID,
        "tipo": ("VARCHAR(10)", False),
        "contenido": ("VARCHAR(5000)", False),
        "identificador_envio": ("UUID", True),
        "fecha_creacion": DATE,
    },
    "solicitud_atencion": {
        "incidencia_id": ID,
        "empresa_proveedora_id": ID,
        "solicitada_por_usuario_id": OPTIONAL_ID,
        "origen": ("VARCHAR(20)", False),
        "estado": ("VARCHAR(20)", False),
        "atendida_por_usuario_id": OPTIONAL_ID,
        "fecha_creacion": DATE,
        "fecha_atencion": OPTIONAL_DATE,
    },
    "asignacion_incidencia": {
        "incidencia_id": ID,
        "empresa_proveedora_id": ID,
        "tecnico_usuario_id": ID,
        "asignada_por_usuario_id": OPTIONAL_ID,
        "origen": ("VARCHAR(20)", False),
        "estado": ("VARCHAR(20)", False),
        "fecha_creacion": DATE,
        "fecha_inicio": OPTIONAL_DATE,
        "fecha_fin": OPTIONAL_DATE,
        "motivo_fin": ("VARCHAR(30)", True),
    },
    "derivacion_incidencia": {
        "incidencia_id": ID,
        "empresa_proveedora_id": ID,
        "origen_usuario_id": ID,
        "destino_usuario_id": ID,
        "solicitada_por_usuario_id": ID,
        "motivo": ("VARCHAR(500)", False),
        "estado": ("VARCHAR(20)", False),
        "fecha_creacion": DATE,
        "fecha_respuesta": OPTIONAL_DATE,
    },
    "evento_incidencia": {
        "incidencia_id": ID,
        "usuario_id": OPTIONAL_ID,
        "tipo": ("VARCHAR(50)", False),
        "detalle": ("JSONB", False),
        "fecha_hora": DATE,
    },
    "notificacion": {
        "usuario_id": ID,
        "tipo": ("VARCHAR(50)", False),
        "incidencia_id": OPTIONAL_ID,
        "ruc_id": OPTIONAL_ID,
        "fecha_creacion": DATE,
        "fecha_lectura": OPTIONAL_DATE,
    },
    "evaluacion_incidencia": {
        "incidencia_id": ID,
        "empresa_proveedora_id": ID,
        "usuario_id": ID,
        "calificacion": ("SMALLINT", False),
        "fecha_creacion": DATE,
    },
    "evaluacion_tecnico": {
        "evaluacion_incidencia_id": ID,
        "empresa_proveedora_id": ID,
        "tecnico_usuario_id": ID,
    },
}
TABLES = [Base.metadata.tables[name] for name in COLUMNS]


def of_provider(column):
    return {f"{column}, empresa_proveedora_id": "usuario(id, empresa_proveedora_id)"}


INCIDENT = {
    "incidencia_id, empresa_proveedora_id": "incidencia(id, empresa_proveedora_id)"
}

# Tabla: {columnas: tabla y columnas de destino}
FOREIGN_KEYS = {
    "conversacion": {
        "usuario_id, cliente_empresarial_id": "usuario(id, cliente_empresarial_id)"
    },
    "incidencia": {
        "empresa_proveedora_id, cliente_empresarial_id": "cliente_empresarial"
        "(empresa_proveedora_id, id)",
        "conversacion_id, usuario_afectado_id, cliente_empresarial_id": "conversacion"
        "(id, usuario_id, cliente_empresarial_id)",
        "ruc_id, cliente_empresarial_id": "ruc(id, cliente_empresarial_id)",
        "creado_por_usuario_id, cliente_empresarial_id": "usuario"
        "(id, cliente_empresarial_id)",
        **of_provider("tecnico_responsable_id"),
    },
    "mensaje": {
        "conversacion_id": "conversacion(id)",
        "incidencia_id, conversacion_id": "incidencia(id, conversacion_id)",
        "remitente_usuario_id": "usuario(id)",
    },
    "solicitud_atencion": {
        **INCIDENT,
        "solicitada_por_usuario_id": "usuario(id)",
        **of_provider("atendida_por_usuario_id"),
    },
    "asignacion_incidencia": {
        **INCIDENT,
        **of_provider("tecnico_usuario_id"),
        **of_provider("asignada_por_usuario_id"),
    },
    "derivacion_incidencia": {
        **INCIDENT,
        **of_provider("origen_usuario_id"),
        **of_provider("destino_usuario_id"),
        **of_provider("solicitada_por_usuario_id"),
    },
    "evento_incidencia": {
        "incidencia_id": "incidencia(id)",
        "usuario_id": "usuario(id)",
    },
    "notificacion": {
        "usuario_id": "usuario(id)",
        "incidencia_id": "incidencia(id)",
        "ruc_id": "ruc(id)",
    },
    "evaluacion_incidencia": {**INCIDENT, "usuario_id": "usuario(id)"},
    "evaluacion_tecnico": {
        "evaluacion_incidencia_id, empresa_proveedora_id": "evaluacion_incidencia"
        "(id, empresa_proveedora_id)",
        **of_provider("tecnico_usuario_id"),
    },
}
UNIQUES = {
    "conversacion": {("usuario_id",), ("id", "usuario_id", "cliente_empresarial_id")},
    "incidencia": {("id", "conversacion_id"), ("id", "empresa_proveedora_id")},
    "mensaje": {("remitente_usuario_id", "identificador_envio")},
    "evaluacion_incidencia": {("incidencia_id",), ("id", "empresa_proveedora_id")},
    "evaluacion_tecnico": {("evaluacion_incidencia_id", "tecnico_usuario_id")},
}
UNIQUE_INDEXES = {
    "CREATE UNIQUE INDEX uq_solicitud_atencion_pendiente ON solicitud_atencion"
    " (incidencia_id) WHERE estado = 'PENDIENTE'",
    "CREATE UNIQUE INDEX uq_asignacion_incidencia_abierta ON asignacion_incidencia"
    " (incidencia_id) WHERE estado IN ('PENDIENTE', 'VIGENTE')",
    "CREATE UNIQUE INDEX uq_derivacion_incidencia_pendiente ON derivacion_incidencia"
    " (incidencia_id) WHERE estado = 'PENDIENTE'",
}

by_table = pytest.mark.parametrize("table", TABLES, ids=lambda table: table.name)


def constraints(table, kind):
    return [c for c in table.constraints if type(c) is kind]


@by_table
def test_columns_types_and_nullability(table):
    columns = {
        c.name: (c.type.compile(postgresql.dialect()), c.nullable)
        for c in table.columns
    }

    assert columns == {"id": ID} | COLUMNS[table.name]
    assert table.c.id.identity.always
    assert table.primary_key.columns.keys() == ["id"]


@by_table
def test_foreign_keys_prevent_deleting_referenced_rows(table):
    keys = constraints(table, ForeignKeyConstraint)
    found = {}
    for key in keys:
        target = ", ".join(element.column.name for element in key.elements)
        found[", ".join(key.column_keys)] = f"{key.referred_table.name}({target})"

    assert found == FOREIGN_KEYS[table.name]
    assert all(key.ondelete == "RESTRICT" and key.onupdate is None for key in keys)


@by_table
def test_unique_constraints(table):
    found = {tuple(c.columns.keys()) for c in constraints(table, UniqueConstraint)}

    assert found == UNIQUES.get(table.name, set())


def test_unique_indexes():
    assert {
        str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
        for table in TABLES
        for index in table.indexes
        if index.unique
    } == UNIQUE_INDEXES


@by_table
def test_names_follow_the_convention_and_fit_in_postgresql(table):
    for item in [*table.constraints, *table.indexes]:
        assert re.match(rf"(pk|fk|uq|ck|ix)_{table.name}(_|$)", item.name)
        assert len(item.name) <= 63


@pytest.mark.parametrize(
    ("table", "column", "values"),
    [
        ("incidencia", "estado", EstadoIncidencia),
        ("incidencia", "prioridad_actual", Prioridad),
        ("incidencia", "prioridad_sugerida_ia", Prioridad),
        ("incidencia", "motivo_cierre", MotivoCierre),
        ("mensaje", "tipo", TipoMensaje),
        ("solicitud_atencion", "estado", EstadoSolicitud),
        ("solicitud_atencion", "origen", OrigenSolicitud),
        ("asignacion_incidencia", "estado", EstadoAsignacion),
        ("asignacion_incidencia", "origen", OrigenAsignacion),
        ("asignacion_incidencia", "motivo_fin", MotivoFin),
        ("derivacion_incidencia", "estado", EstadoDerivacion),
    ],
)
def test_postgresql_accepts_the_same_values_as_python(table, column, values):
    table = Base.metadata.tables[table]
    name = f"ck_{table.name}_{column}_valido"
    [check] = [c for c in constraints(table, CheckConstraint) if c.name == name]

    assert set(re.findall(r"'(\w+)'", str(check.sqltext))) == set(values)
    assert all(len(value) <= table.c[column].type.length for value in values)


def test_the_approved_states():
    assert set(EstadoIncidencia) == {"ABIERTA", "EN_ATENCION", "RESUELTA", "CERRADA"}
    assert set(MotivoCierre) == {"CONFIRMADA", "FALTA_DE_CONFIRMACION"}
    assert set(Prioridad) == {"BAJA", "MEDIA", "ALTA", "CRITICA"}


def test_what_was_discarded_does_not_exist():
    assert "estado" not in Conversacion.__table__.c
    assert "comentario" not in Base.metadata.tables["evaluacion_incidencia"].c
    assert "solicitud_incidencia" not in Base.metadata.tables


def test_deleting_a_conversation_is_never_cascaded():
    configure_mappers()

    for relationship in Conversacion.__mapper__.relationships:
        assert not relationship.cascade.delete
        assert not relationship.cascade.delete_orphan


def test_printing_a_row_does_not_show_its_data():
    shown = f"{Mensaje(contenido='secreto')!r} {Incidencia(titulo='secreto')!r}"

    assert "secreto" not in shown
