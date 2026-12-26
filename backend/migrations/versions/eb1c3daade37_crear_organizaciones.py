"""Crear organizaciones: proveedoras, clientes, RUC y direcciones.

Revision ID: eb1c3daade37
Revises:
Create Date: 2026-12-25 21:44:30.795739

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'eb1c3daade37'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crea las cuatro tablas, cada una después de aquella de la que depende."""
    op.create_table('empresa_proveedora',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('razon_social', sa.String(length=255), nullable=False),
    sa.Column('ruc', sa.CHAR(length=11), nullable=False),
    sa.Column('correo', sa.String(length=254), nullable=False),
    sa.Column('telefono', sa.String(length=20), nullable=True),
    sa.Column('direccion', sa.String(length=255), nullable=False),
    sa.Column('estado', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('fecha_registro', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("btrim(correo) <> ''", name=op.f('ck_empresa_proveedora_correo_no_vacio')),
    sa.CheckConstraint("btrim(direccion) <> ''", name=op.f('ck_empresa_proveedora_direccion_no_vacio')),
    sa.CheckConstraint("btrim(razon_social) <> ''", name=op.f('ck_empresa_proveedora_razon_social_no_vacio')),
    sa.CheckConstraint("btrim(telefono) <> ''", name=op.f('ck_empresa_proveedora_telefono_no_vacio')),
    sa.CheckConstraint("ruc ~ '^[0-9]{11}$'", name=op.f('ck_empresa_proveedora_ruc_formato')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_empresa_proveedora')),
    sa.UniqueConstraint('ruc', name=op.f('uq_empresa_proveedora_ruc'))
    )
    op.create_table('cliente_empresarial',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('nombre', sa.String(length=255), nullable=False),
    sa.Column('correo', sa.String(length=254), nullable=False),
    sa.Column('telefono', sa.String(length=20), nullable=True),
    sa.Column('estado', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('fecha_registro', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("btrim(correo) <> ''", name=op.f('ck_cliente_empresarial_correo_no_vacio')),
    sa.CheckConstraint("btrim(nombre) <> ''", name=op.f('ck_cliente_empresarial_nombre_no_vacio')),
    sa.CheckConstraint("btrim(telefono) <> ''", name=op.f('ck_cliente_empresarial_telefono_no_vacio')),
    sa.ForeignKeyConstraint(['empresa_proveedora_id'], ['empresa_proveedora.id'], name=op.f('fk_cliente_empresarial_empresa_proveedora_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_cliente_empresarial')),
    sa.UniqueConstraint('empresa_proveedora_id', 'id', name=op.f('uq_cliente_empresarial_empresa_proveedora_id_id'))
    )
    op.create_index('uq_cliente_empresarial_empresa_proveedora_id_nombre', 'cliente_empresarial', ['empresa_proveedora_id', sa.literal_column('lower(nombre COLLATE "pg_c_utf8")')], unique=True)
    op.create_table('ruc',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('cliente_empresarial_id', sa.BigInteger(), nullable=False),
    sa.Column('numero_ruc', sa.CHAR(length=11), nullable=False),
    sa.Column('razon_social', sa.String(length=255), nullable=False),
    sa.Column('estado', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('fecha_registro', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("btrim(razon_social) <> ''", name=op.f('ck_ruc_razon_social_no_vacio')),
    sa.CheckConstraint("numero_ruc ~ '^[0-9]{11}$'", name=op.f('ck_ruc_numero_ruc_formato')),
    sa.ForeignKeyConstraint(['empresa_proveedora_id', 'cliente_empresarial_id'], ['cliente_empresarial.empresa_proveedora_id', 'cliente_empresarial.id'], name=op.f('fk_ruc_empresa_proveedora_id_cliente_empresarial_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_ruc')),
    sa.UniqueConstraint('empresa_proveedora_id', 'numero_ruc', name=op.f('uq_ruc_empresa_proveedora_id_numero_ruc'))
    )
    op.create_index(op.f('ix_ruc_cliente_empresarial_id'), 'ruc', ['cliente_empresarial_id'], unique=False)
    op.create_table('direccion_ruc',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('ruc_id', sa.BigInteger(), nullable=False),
    sa.Column('direccion', sa.String(length=255), nullable=False),
    sa.Column('estado', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('fecha_registro', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("btrim(direccion) <> ''", name=op.f('ck_direccion_ruc_direccion_no_vacio')),
    sa.ForeignKeyConstraint(['ruc_id'], ['ruc.id'], name=op.f('fk_direccion_ruc_ruc_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_direccion_ruc'))
    )
    op.create_index(op.f('ix_direccion_ruc_ruc_id'), 'direccion_ruc', ['ruc_id'], unique=False)


def downgrade() -> None:
    """Elimina las cuatro tablas y todos sus datos, en el orden inverso."""
    op.drop_index(op.f('ix_direccion_ruc_ruc_id'), table_name='direccion_ruc')
    op.drop_table('direccion_ruc')
    op.drop_index(op.f('ix_ruc_cliente_empresarial_id'), table_name='ruc')
    op.drop_table('ruc')
    op.drop_index('uq_cliente_empresarial_empresa_proveedora_id_nombre', table_name='cliente_empresarial')
    op.drop_table('cliente_empresarial')
    op.drop_table('empresa_proveedora')
