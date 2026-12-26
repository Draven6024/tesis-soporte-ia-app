"""Crear permisos por rol y registro de actividad.

Revision ID: 6986b7ea07e2
Revises: 482660cb444d
Create Date: 2026-12-26 11:37:59.518361

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '6986b7ea07e2'
down_revision: Union[str, Sequence[str], None] = '482660cb444d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crea las dos tablas y deja la auditoría en solo inserción y consulta."""
    op.create_table('permiso_rol',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('rol', sa.String(length=30), nullable=False),
    sa.Column('permiso', sa.String(length=50), nullable=False),
    sa.Column('habilitado', sa.Boolean(), nullable=False),
    sa.CheckConstraint("btrim(permiso) <> ''", name=op.f('ck_permiso_rol_permiso_no_vacio')),
    sa.CheckConstraint("rol IN ('TECNICO', 'JEFE_MYPE', 'TRABAJADOR')", name=op.f('ck_permiso_rol_rol_configurable')),
    sa.ForeignKeyConstraint(['empresa_proveedora_id'], ['empresa_proveedora.id'], name=op.f('fk_permiso_rol_empresa_proveedora_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_permiso_rol')),
    sa.UniqueConstraint('empresa_proveedora_id', 'rol', 'permiso', name=op.f('uq_permiso_rol_empresa_proveedora_id_rol_permiso'))
    )
    op.create_table('registro_actividad',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('accion', sa.String(length=50), nullable=False),
    sa.Column('entidad', sa.String(length=50), nullable=False),
    sa.Column('entidad_id', sa.BigInteger(), nullable=True),
    sa.Column('detalle', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('fecha_hora', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("accion <> 'PERMISO_MODIFICADO' OR (usuario_id IS NOT NULL AND detalle ?& ARRAY['rol', 'permiso', 'valor_anterior', 'valor_nuevo'])", name=op.f('ck_registro_actividad_cambio_permiso_completo')),
    sa.CheckConstraint("btrim(accion) <> ''", name=op.f('ck_registro_actividad_accion_no_vacio')),
    sa.CheckConstraint("btrim(entidad) <> ''", name=op.f('ck_registro_actividad_entidad_no_vacio')),
    sa.CheckConstraint("jsonb_typeof(detalle) = 'object'", name=op.f('ck_registro_actividad_detalle_objeto')),
    sa.ForeignKeyConstraint(['empresa_proveedora_id'], ['empresa_proveedora.id'], name=op.f('fk_registro_actividad_empresa_proveedora_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_registro_actividad_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_registro_actividad'))
    )
    op.create_index(op.f('ix_registro_actividad_empresa_proveedora_id_fecha_hora'), 'registro_actividad', ['empresa_proveedora_id', 'fecha_hora'], unique=False)
    # Quien ejecuta la migración es también el usuario de la aplicación. Como propietario
    # podría devolverse estos permisos, pero ninguna operación normal los tiene.
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON registro_actividad FROM CURRENT_USER")


def downgrade() -> None:
    """Elimina las dos tablas y sus datos, incluida la auditoría."""
    op.drop_index(op.f('ix_registro_actividad_empresa_proveedora_id_fecha_hora'), table_name='registro_actividad')
    op.drop_table('registro_actividad')
    op.drop_table('permiso_rol')
