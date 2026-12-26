"""Crear usuarios, direcciones asignadas, contraseñas anteriores, recuperación y sesiones.

Revision ID: 482660cb444d
Revises: eb1c3daade37
Create Date: 2026-12-26 11:37:59.518361

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '482660cb444d'
down_revision: Union[str, Sequence[str], None] = 'eb1c3daade37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Primero, los destinos de las claves compuestas; después, las cinco tablas."""
    # No cambian los datos: el id ya hace única cada pareja.
    op.create_unique_constraint(op.f('uq_ruc_id_cliente_empresarial_id'), 'ruc', ['id', 'cliente_empresarial_id'])
    op.create_unique_constraint(op.f('uq_direccion_ruc_id_ruc_id'), 'direccion_ruc', ['id', 'ruc_id'])
    op.create_table('usuario',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=True),
    sa.Column('cliente_empresarial_id', sa.BigInteger(), nullable=True),
    sa.Column('rol', sa.String(length=30), nullable=False),
    sa.Column('nombres', sa.String(length=100), nullable=False),
    sa.Column('apellidos', sa.String(length=100), nullable=False),
    sa.Column('correo', sa.String(length=254), nullable=True),
    sa.Column('nombre_usuario', sa.String(length=50), nullable=True),
    sa.Column('telefono', sa.String(length=20), nullable=True),
    sa.Column('contrasena_hash', sa.String(length=255), nullable=False),
    sa.Column('debe_cambiar_contrasena', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('intentos_fallidos', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('bloqueado_hasta', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ultimo_acceso', sa.DateTime(timezone=True), nullable=True),
    sa.Column('estado', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('fecha_registro', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("CASE WHEN rol IN ('ADMINISTRADOR_SOPORTE', 'TECNICO') THEN empresa_proveedora_id IS NOT NULL AND cliente_empresarial_id IS NULL ELSE empresa_proveedora_id IS NULL AND cliente_empresarial_id IS NOT NULL END", name=op.f('ck_usuario_rol_organizacion')),
    sa.CheckConstraint("CASE rol WHEN 'TECNICO' THEN correo IS NOT NULL WHEN 'TRABAJADOR' THEN correo IS NOT NULL OR nombre_usuario IS NOT NULL ELSE correo IS NOT NULL AND nombre_usuario IS NULL END", name=op.f('ck_usuario_identificadores')),
    sa.CheckConstraint("btrim(apellidos) <> ''", name=op.f('ck_usuario_apellidos_no_vacio')),
    sa.CheckConstraint("btrim(nombres) <> ''", name=op.f('ck_usuario_nombres_no_vacio')),
    sa.CheckConstraint("btrim(telefono) <> ''", name=op.f('ck_usuario_telefono_no_vacio')),
    sa.CheckConstraint("contrasena_hash ~ '^\\$argon2id\\$v=[0-9]+\\$m=[0-9]+,t=[0-9]+,p=[0-9]+\\$[A-Za-z0-9+/]+\\$[A-Za-z0-9+/]+$'", name=op.f('ck_usuario_contrasena_hash_argon2id')),
    sa.CheckConstraint("correo ~ '^[^@\\s]+@[^@\\s]+$'", name=op.f('ck_usuario_correo_formato')),
    sa.CheckConstraint("rol IN ('ADMINISTRADOR_SOPORTE', 'TECNICO', 'JEFE_MYPE', 'TRABAJADOR')", name=op.f('ck_usuario_rol_valido')),
    sa.CheckConstraint('intentos_fallidos >= 0', name=op.f('ck_usuario_intentos_fallidos_positivo')),
    sa.CheckConstraint('nombre_usuario COLLATE "C" ~ \'^[A-Za-z0-9._-]{3,50}$\'', name=op.f('ck_usuario_nombre_usuario_formato')),
    sa.ForeignKeyConstraint(['cliente_empresarial_id'], ['cliente_empresarial.id'], name=op.f('fk_usuario_cliente_empresarial_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['empresa_proveedora_id'], ['empresa_proveedora.id'], name=op.f('fk_usuario_empresa_proveedora_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_usuario')),
    sa.UniqueConstraint('id', 'cliente_empresarial_id', name=op.f('uq_usuario_id_cliente_empresarial_id'))
    )
    op.create_index(op.f('ix_usuario_cliente_empresarial_id'), 'usuario', ['cliente_empresarial_id'], unique=False)
    op.create_index(op.f('ix_usuario_empresa_proveedora_id'), 'usuario', ['empresa_proveedora_id'], unique=False)
    op.create_index('uq_usuario_correo', 'usuario', [sa.literal_column('lower(correo COLLATE "pg_c_utf8")')], unique=True)
    op.create_index('uq_usuario_nombre_usuario', 'usuario', [sa.literal_column('lower(nombre_usuario COLLATE "pg_c_utf8")')], unique=True)
    op.create_table('usuario_direccion',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('cliente_empresarial_id', sa.BigInteger(), nullable=False),
    sa.Column('ruc_id', sa.BigInteger(), nullable=False),
    sa.Column('direccion_ruc_id', sa.BigInteger(), nullable=False),
    sa.Column('es_principal', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('fecha_asignacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_fin', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint('fecha_fin >= fecha_asignacion', name=op.f('ck_usuario_direccion_fechas')),
    sa.ForeignKeyConstraint(['direccion_ruc_id', 'ruc_id'], ['direccion_ruc.id', 'direccion_ruc.ruc_id'], name=op.f('fk_usuario_direccion_direccion_ruc_id_ruc_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['ruc_id', 'cliente_empresarial_id'], ['ruc.id', 'ruc.cliente_empresarial_id'], name=op.f('fk_usuario_direccion_ruc_id_cliente_empresarial_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['usuario_id', 'cliente_empresarial_id'], ['usuario.id', 'usuario.cliente_empresarial_id'], name=op.f('fk_usuario_direccion_usuario_id_cliente_empresarial_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_usuario_direccion'))
    )
    op.create_index(op.f('ix_usuario_direccion_direccion_ruc_id'), 'usuario_direccion', ['direccion_ruc_id'], unique=False)
    op.create_index(op.f('ix_usuario_direccion_ruc_id'), 'usuario_direccion', ['ruc_id'], unique=False)
    op.create_index('uq_usuario_direccion_principal', 'usuario_direccion', ['usuario_id'], unique=True, postgresql_where=sa.text('es_principal AND fecha_fin IS NULL'))
    op.create_index('uq_usuario_direccion_vigente', 'usuario_direccion', ['usuario_id', 'direccion_ruc_id'], unique=True, postgresql_where=sa.text('fecha_fin IS NULL'))
    op.create_table('historial_contrasena',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('contrasena_hash', sa.String(length=255), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("contrasena_hash ~ '^\\$argon2id\\$v=[0-9]+\\$m=[0-9]+,t=[0-9]+,p=[0-9]+\\$[A-Za-z0-9+/]+\\$[A-Za-z0-9+/]+$'", name=op.f('ck_historial_contrasena_contrasena_hash_argon2id')),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_historial_contrasena_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_historial_contrasena'))
    )
    op.create_index(op.f('ix_historial_contrasena_usuario_id_fecha_creacion'), 'historial_contrasena', ['usuario_id', 'fecha_creacion'], unique=False)
    op.create_table('token_recuperacion',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('token_hash', sa.String(length=255), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('fecha_expiracion', sa.DateTime(timezone=True), nullable=False),
    sa.Column('fecha_uso', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_revocacion', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name=op.f('ck_token_recuperacion_token_hash_sha256')),
    sa.CheckConstraint('fecha_expiracion > fecha_creacion', name=op.f('ck_token_recuperacion_fechas')),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_token_recuperacion_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_token_recuperacion')),
    sa.UniqueConstraint('token_hash', name=op.f('uq_token_recuperacion_token_hash'))
    )
    op.create_index(op.f('ix_token_recuperacion_usuario_id_fecha_creacion'), 'token_recuperacion', ['usuario_id', 'fecha_creacion'], unique=False)
    op.create_table('sesion_usuario',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('identificador', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('refresh_token_hash', sa.String(length=255), nullable=False),
    sa.Column('tipo_dispositivo', sa.String(length=10), nullable=False),
    sa.Column('dispositivo_info', sa.String(length=255), nullable=True),
    sa.Column('ip_creacion', postgresql.INET(), nullable=True),
    sa.Column('mantener_sesion', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('fecha_expiracion', sa.DateTime(timezone=True), nullable=False),
    sa.Column('fecha_ultima_actividad', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('fecha_revocacion', sa.DateTime(timezone=True), nullable=True),
    sa.Column('motivo_revocacion', sa.String(length=30), nullable=True),
    sa.CheckConstraint("motivo_revocacion IN ('LOGOUT', 'CAMBIO_CONTRASENA', 'RECUPERACION_CONTRASENA', 'ADMINISTRATIVA', 'EXPIRADA', 'TOKEN_REUTILIZADO', 'CUENTA_DESACTIVADA')", name=op.f('ck_sesion_usuario_motivo_revocacion')),
    sa.CheckConstraint("refresh_token_hash ~ '^[0-9a-f]{64}$'", name=op.f('ck_sesion_usuario_refresh_token_hash_sha256')),
    sa.CheckConstraint("tipo_dispositivo = 'PC' OR NOT mantener_sesion", name=op.f('ck_sesion_usuario_mantener_sesion_solo_pc')),
    sa.CheckConstraint("tipo_dispositivo IN ('MOVIL', 'PC')", name=op.f('ck_sesion_usuario_tipo_dispositivo')),
    sa.CheckConstraint('(fecha_revocacion IS NULL) = (motivo_revocacion IS NULL)', name=op.f('ck_sesion_usuario_revocacion_completa')),
    sa.CheckConstraint('fecha_expiracion > fecha_creacion', name=op.f('ck_sesion_usuario_fechas')),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_sesion_usuario_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_sesion_usuario')),
    sa.UniqueConstraint('identificador', name=op.f('uq_sesion_usuario_identificador')),
    sa.UniqueConstraint('refresh_token_hash', name=op.f('uq_sesion_usuario_refresh_token_hash'))
    )
    op.create_index(op.f('ix_sesion_usuario_usuario_id'), 'sesion_usuario', ['usuario_id'], unique=False)


def downgrade() -> None:
    """Elimina las cinco tablas y sus datos. Las organizaciones se conservan."""
    op.drop_index(op.f('ix_sesion_usuario_usuario_id'), table_name='sesion_usuario')
    op.drop_table('sesion_usuario')
    op.drop_index(op.f('ix_token_recuperacion_usuario_id_fecha_creacion'), table_name='token_recuperacion')
    op.drop_table('token_recuperacion')
    op.drop_index(op.f('ix_historial_contrasena_usuario_id_fecha_creacion'), table_name='historial_contrasena')
    op.drop_table('historial_contrasena')
    op.drop_index('uq_usuario_direccion_vigente', table_name='usuario_direccion', postgresql_where=sa.text('fecha_fin IS NULL'))
    op.drop_index('uq_usuario_direccion_principal', table_name='usuario_direccion', postgresql_where=sa.text('es_principal AND fecha_fin IS NULL'))
    op.drop_index(op.f('ix_usuario_direccion_ruc_id'), table_name='usuario_direccion')
    op.drop_index(op.f('ix_usuario_direccion_direccion_ruc_id'), table_name='usuario_direccion')
    op.drop_table('usuario_direccion')
    op.drop_index('uq_usuario_nombre_usuario', table_name='usuario')
    op.drop_index('uq_usuario_correo', table_name='usuario')
    op.drop_index(op.f('ix_usuario_empresa_proveedora_id'), table_name='usuario')
    op.drop_index(op.f('ix_usuario_cliente_empresarial_id'), table_name='usuario')
    op.drop_table('usuario')
    op.drop_constraint(op.f('uq_ruc_id_cliente_empresarial_id'), 'ruc', type_='unique')
    op.drop_constraint(op.f('uq_direccion_ruc_id_ruc_id'), 'direccion_ruc', type_='unique')
