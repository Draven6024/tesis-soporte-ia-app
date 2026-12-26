"""Pruebas de la estructura de los modelos. No se conectan a PostgreSQL.

Comprueban qué declaran los modelos y el SQL que se generaría. Que PostgreSQL
rechace de verdad los datos incorrectos se prueba cuando existan las tablas.
"""

import re

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.base import Base
from app.models import ClienteEmpresarial, DireccionRuc, EmpresaProveedora, Ruc

MODELS = [EmpresaProveedora, ClienteEmpresarial, Ruc, DireccionRuc]
TABLES = [model.__table__ for model in MODELS]
TIMESTAMP = "TIMESTAMP WITH TIME ZONE"

# Columna: (tipo, admite nulos)
COMMON_COLUMNS = {
    "id": ("BIGINT", False),
    "estado": ("BOOLEAN", False),
    "fecha_registro": (TIMESTAMP, False),
}
COLUMNS = {
    "empresa_proveedora": {
        "razon_social": ("VARCHAR(255)", False),
        "ruc": ("CHAR(11)", False),
        "correo": ("VARCHAR(254)", False),
        "telefono": ("VARCHAR(20)", True),
        "direccion": ("VARCHAR(255)", False),
    },
    "cliente_empresarial": {
        "empresa_proveedora_id": ("BIGINT", False),
        "nombre": ("VARCHAR(255)", False),
        "correo": ("VARCHAR(254)", False),
        "telefono": ("VARCHAR(20)", True),
    },
    "ruc": {
        "empresa_proveedora_id": ("BIGINT", False),
        "cliente_empresarial_id": ("BIGINT", False),
        "numero_ruc": ("CHAR(11)", False),
        "razon_social": ("VARCHAR(255)", False),
    },
    "direccion_ruc": {
        "ruc_id": ("BIGINT", False),
        "direccion": ("VARCHAR(255)", False),
    },
}
UNIQUES = {
    "empresa_proveedora": {"uq_empresa_proveedora_ruc": ["ruc"]},
    "cliente_empresarial": {
        "uq_cliente_empresarial_empresa_proveedora_id_id": [
            "empresa_proveedora_id",
            "id",
        ]
    },
    "ruc": {
        "uq_ruc_empresa_proveedora_id_numero_ruc": [
            "empresa_proveedora_id",
            "numero_ruc",
        ]
    },
    "direccion_ruc": {},
}
# Nombre: (columnas, columnas de destino)
FOREIGN_KEYS = {
    "empresa_proveedora": {},
    "cliente_empresarial": {
        "fk_cliente_empresarial_empresa_proveedora_id": (
            ["empresa_proveedora_id"],
            ["empresa_proveedora.id"],
        )
    },
    "ruc": {
        "fk_ruc_empresa_proveedora_id_cliente_empresarial_id": (
            ["empresa_proveedora_id", "cliente_empresarial_id"],
            ["cliente_empresarial.empresa_proveedora_id", "cliente_empresarial.id"],
        )
    },
    "direccion_ruc": {"fk_direccion_ruc_ruc_id": (["ruc_id"], ["ruc.id"])},
}
NOT_BLANK = {
    "empresa_proveedora": ["razon_social", "correo", "telefono", "direccion"],
    "cliente_empresarial": ["nombre", "correo", "telefono"],
    "ruc": ["razon_social"],
    "direccion_ruc": ["direccion"],
}
RUC_FORMAT = {"empresa_proveedora": "ruc", "ruc": "numero_ruc"}
INDEXES = {
    "empresa_proveedora": set(),
    "cliente_empresarial": {
        "CREATE UNIQUE INDEX uq_cliente_empresarial_empresa_proveedora_id_nombre"
        " ON cliente_empresarial"
        ' (empresa_proveedora_id, lower(nombre COLLATE "pg_c_utf8"))'
    },
    "ruc": {
        "CREATE INDEX ix_ruc_cliente_empresarial_id ON ruc (cliente_empresarial_id)"
    },
    "direccion_ruc": {
        "CREATE INDEX ix_direccion_ruc_ruc_id ON direccion_ruc (ruc_id)"
    },
}

by_table = pytest.mark.parametrize("table", TABLES, ids=lambda table: table.name)


def compile_sql(element):
    """Genera el SQL para PostgreSQL, sin ejecutarlo."""
    return str(element.compile(dialect=postgresql.dialect())).strip()


def constraints(table, kind):
    return [c for c in table.constraints if type(c) is kind]


def test_only_the_approved_tables_are_registered():
    assert set(Base.metadata.tables) == set(COLUMNS)


@by_table
def test_columns_types_and_nullability(table):
    columns = {
        c.name: (c.type.compile(postgresql.dialect()), c.nullable)
        for c in table.columns
    }

    assert columns == COMMON_COLUMNS | COLUMNS[table.name]


@by_table
def test_primary_key_is_generated_by_postgresql(table):
    assert table.primary_key.name == f"pk_{table.name}"
    assert table.primary_key.columns.keys() == ["id"]
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in compile_sql(CreateTable(table))


@by_table
def test_initial_values(table):
    sql = compile_sql(CreateTable(table))

    assert "estado BOOLEAN DEFAULT true NOT NULL" in sql
    assert f"fecha_registro {TIMESTAMP} DEFAULT now() NOT NULL" in sql


@by_table
def test_unique_constraints(table):
    uniques = {
        c.name: c.columns.keys() for c in constraints(table, UniqueConstraint)
    }

    assert uniques == UNIQUES[table.name]


@by_table
def test_foreign_keys_prevent_deleting_referenced_rows(table):
    keys = constraints(table, ForeignKeyConstraint)

    assert {
        key.name: (key.column_keys, [e.target_fullname for e in key.elements])
        for key in keys
    } == FOREIGN_KEYS[table.name]
    assert all(key.ondelete == "RESTRICT" for key in keys)
    # Sin ON UPDATE, un cliente con RUC no puede cambiar de proveedora.
    assert all(key.onupdate is None for key in keys)


@by_table
def test_check_constraints(table):
    name = table.name
    expected = {
        f"ck_{name}_{column}_no_vacio": f"btrim({column}) <> ''"
        for column in NOT_BLANK[name]
    }
    if column := RUC_FORMAT.get(name):
        expected[f"ck_{name}_{column}_formato"] = f"{column} ~ '^[0-9]{{11}}$'"

    checks = {c.name: str(c.sqltext) for c in constraints(table, CheckConstraint)}

    assert checks == expected


@by_table
def test_indexes(table):
    assert {compile_sql(CreateIndex(i)) for i in table.indexes} == INDEXES[table.name]


@by_table
def test_names_follow_the_convention_and_fit_in_postgresql(table):
    items = [*table.constraints, *table.indexes]

    for item in items:
        assert re.match(rf"(pk|fk|uq|ck|ix)_{table.name}(_|$)", item.name)
        assert len(item.name) <= 63


# --- Relaciones ---


@pytest.mark.parametrize(
    ("parent", "children", "child", "back"),
    [
        (EmpresaProveedora, "clientes", ClienteEmpresarial, "empresa_proveedora"),
        (ClienteEmpresarial, "rucs", Ruc, "cliente_empresarial"),
        (Ruc, "direcciones", DireccionRuc, "ruc"),
    ],
)
def test_relationships_work_both_ways_without_cascade_delete(
    parent, children, child, back
):
    configure_mappers()
    to_children = parent.__mapper__.relationships[children]
    to_parent = child.__mapper__.relationships[back]

    assert to_children.mapper.class_ is child and to_children.uselist
    assert to_parent.mapper.class_ is parent and not to_parent.uselist

    parent_object, child_object = parent(), child()
    getattr(parent_object, children).append(child_object)
    assert getattr(child_object, back) is parent_object

    assert not to_children.cascade.delete
    assert not to_children.cascade.delete_orphan
    assert to_children.passive_deletes == "all"


def test_ruc_takes_its_provider_from_its_client():
    pairs = Ruc.__mapper__.relationships["cliente_empresarial"].local_remote_pairs

    # Son las columnas que SQLAlchemy copia del cliente al guardar un RUC.
    assert {(local.name, remote.name) for local, remote in pairs} == {
        ("empresa_proveedora_id", "empresa_proveedora_id"),
        ("cliente_empresarial_id", "id"),
    }
