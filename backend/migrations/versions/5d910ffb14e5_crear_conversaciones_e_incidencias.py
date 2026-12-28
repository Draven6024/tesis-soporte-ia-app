"""Crear conversaciones, incidencias y su atención.

Revision ID: 5d910ffb14e5
Revises: 6986b7ea07e2
Create Date: 2026-12-27 23:55:06.728287

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '5d910ffb14e5'
down_revision: Union[str, Sequence[str], None] = '6986b7ea07e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crea las diez tablas, limita sus permisos y da conversación a las cuentas."""
    # Va primero: las claves compuestas de las tablas nuevas la necesitan.
    op.create_unique_constraint(op.f('uq_usuario_id_empresa_proveedora_id'), 'usuario', ['id', 'empresa_proveedora_id'])
    op.create_table('conversacion',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('cliente_empresarial_id', sa.BigInteger(), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('fecha_actualizacion', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('fecha_actualizacion >= fecha_creacion', name=op.f('ck_conversacion_fechas')),
    sa.ForeignKeyConstraint(['usuario_id', 'cliente_empresarial_id'], ['usuario.id', 'usuario.cliente_empresarial_id'], name=op.f('fk_conversacion_usuario_id_cliente_empresarial_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_conversacion')),
    sa.UniqueConstraint('id', 'usuario_id', 'cliente_empresarial_id', name=op.f('uq_conversacion_id_usuario_id_cliente_empresarial_id')),
    sa.UniqueConstraint('usuario_id', name=op.f('uq_conversacion_usuario_id'))
    )
    op.create_index(op.f('ix_conversacion_cliente_empresarial_id'), 'conversacion', ['cliente_empresarial_id'], unique=False)
    op.create_table('incidencia',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('cliente_empresarial_id', sa.BigInteger(), nullable=False),
    sa.Column('conversacion_id', sa.BigInteger(), nullable=False),
    sa.Column('ruc_id', sa.BigInteger(), nullable=False),
    sa.Column('usuario_afectado_id', sa.BigInteger(), nullable=False),
    sa.Column('creado_por_usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('tecnico_responsable_id', sa.BigInteger(), nullable=True),
    sa.Column('titulo', sa.String(length=200), nullable=False),
    sa.Column('estado', sa.String(length=20), server_default=sa.text("'ABIERTA'"), nullable=False),
    sa.Column('prioridad_actual', sa.String(length=10), nullable=True),
    sa.Column('prioridad_sugerida_ia', sa.String(length=10), nullable=True),
    sa.Column('motivo_prioridad', sa.String(length=500), nullable=True),
    sa.Column('espera_respuesta', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_resolucion', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_limite_confirmacion', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_limite_respuesta', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_suspension', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_cierre', sa.DateTime(timezone=True), nullable=True),
    sa.Column('motivo_cierre', sa.String(length=30), nullable=True),
    sa.CheckConstraint("(estado = 'ABIERTA') = (tecnico_responsable_id IS NULL)", name=op.f('ck_incidencia_responsable')),
    sa.CheckConstraint("(estado = 'CERRADA') = (fecha_cierre IS NOT NULL) AND (fecha_cierre IS NULL) = (motivo_cierre IS NULL)", name=op.f('ck_incidencia_cierre')),
    sa.CheckConstraint("(estado = 'RESUELTA' AND fecha_suspension IS NULL) = (fecha_limite_confirmacion IS NOT NULL)", name=op.f('ck_incidencia_plazo_confirmacion')),
    sa.CheckConstraint("(estado IN ('RESUELTA', 'CERRADA')) = (fecha_resolucion IS NOT NULL)", name=op.f('ck_incidencia_resolucion')),
    sa.CheckConstraint("NOT espera_respuesta OR estado = 'EN_ATENCION'", name=op.f('ck_incidencia_espera_respuesta')),
    sa.CheckConstraint("btrim(motivo_prioridad) <> ''", name=op.f('ck_incidencia_motivo_prioridad_no_vacio')),
    sa.CheckConstraint("btrim(titulo) <> ''", name=op.f('ck_incidencia_titulo_no_vacio')),
    sa.CheckConstraint("estado IN ('ABIERTA', 'EN_ATENCION', 'RESUELTA', 'CERRADA')", name=op.f('ck_incidencia_estado_valido')),
    sa.CheckConstraint("fecha_suspension IS NULL OR estado <> 'CERRADA'", name=op.f('ck_incidencia_suspension')),
    sa.CheckConstraint("motivo_cierre IN ('CONFIRMADA', 'FALTA_DE_CONFIRMACION')", name=op.f('ck_incidencia_motivo_cierre_valido')),
    sa.CheckConstraint("prioridad_actual IN ('BAJA', 'MEDIA', 'ALTA', 'CRITICA')", name=op.f('ck_incidencia_prioridad_actual_valido')),
    sa.CheckConstraint("prioridad_sugerida_ia IN ('BAJA', 'MEDIA', 'ALTA', 'CRITICA')", name=op.f('ck_incidencia_prioridad_sugerida_ia_valido')),
    sa.CheckConstraint('(espera_respuesta AND fecha_suspension IS NULL) = (fecha_limite_respuesta IS NOT NULL)', name=op.f('ck_incidencia_plazo_respuesta')),
    sa.CheckConstraint("fecha_limite_confirmacion >= fecha_resolucion + interval '48 hours' AND (motivo_cierre <> 'FALTA_DE_CONFIRMACION' OR fecha_cierre >= fecha_resolucion + interval '48 hours')", name=op.f('ck_incidencia_plazo_minimo')),
    sa.CheckConstraint('(prioridad_actual IS NULL) = (motivo_prioridad IS NULL)', name=op.f('ck_incidencia_prioridad_justificada')),
    sa.CheckConstraint('fecha_resolucion >= fecha_creacion AND fecha_cierre >= fecha_resolucion AND fecha_limite_respuesta > fecha_creacion AND fecha_suspension >= fecha_creacion', name=op.f('ck_incidencia_fechas')),
    sa.ForeignKeyConstraint(['conversacion_id', 'usuario_afectado_id', 'cliente_empresarial_id'], ['conversacion.id', 'conversacion.usuario_id', 'conversacion.cliente_empresarial_id'], name='fk_incidencia_conversacion', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['creado_por_usuario_id', 'cliente_empresarial_id'], ['usuario.id', 'usuario.cliente_empresarial_id'], name='fk_incidencia_creado_por', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['empresa_proveedora_id', 'cliente_empresarial_id'], ['cliente_empresarial.empresa_proveedora_id', 'cliente_empresarial.id'], name='fk_incidencia_cliente', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['ruc_id', 'cliente_empresarial_id'], ['ruc.id', 'ruc.cliente_empresarial_id'], name='fk_incidencia_ruc', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['tecnico_responsable_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_incidencia_tecnico_responsable', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_incidencia')),
    sa.UniqueConstraint('id', 'conversacion_id', name=op.f('uq_incidencia_id_conversacion_id')),
    sa.UniqueConstraint('id', 'empresa_proveedora_id', name=op.f('uq_incidencia_id_empresa_proveedora_id'))
    )
    op.create_index(op.f('ix_incidencia_cliente_empresarial_id'), 'incidencia', ['cliente_empresarial_id'], unique=False)
    op.create_index(op.f('ix_incidencia_conversacion_id'), 'incidencia', ['conversacion_id'], unique=False)
    op.create_index(op.f('ix_incidencia_empresa_proveedora_id_estado'), 'incidencia', ['empresa_proveedora_id', 'estado'], unique=False)
    op.create_index('ix_incidencia_por_confirmar', 'incidencia', ['fecha_limite_confirmacion'], unique=False, postgresql_where=sa.text('fecha_limite_confirmacion IS NOT NULL'))
    op.create_index('ix_incidencia_por_responder', 'incidencia', ['fecha_limite_respuesta'], unique=False, postgresql_where=sa.text('fecha_limite_respuesta IS NOT NULL'))
    op.create_index(op.f('ix_incidencia_ruc_id'), 'incidencia', ['ruc_id'], unique=False)
    op.create_index(op.f('ix_incidencia_tecnico_responsable_id'), 'incidencia', ['tecnico_responsable_id'], unique=False)
    op.create_table('asignacion_incidencia',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('tecnico_usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('asignada_por_usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('origen', sa.String(length=20), nullable=False),
    sa.Column('estado', sa.String(length=20), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_inicio', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fecha_fin', sa.DateTime(timezone=True), nullable=True),
    sa.Column('motivo_fin', sa.String(length=30), nullable=True),
    sa.CheckConstraint("(estado IN ('PENDIENTE', 'VIGENTE')) = (fecha_fin IS NULL) AND (estado = 'FINALIZADA') = (motivo_fin IS NOT NULL)", name=op.f('ck_asignacion_incidencia_fin')),
    sa.CheckConstraint("(estado IN ('VIGENTE', 'FINALIZADA')) = (fecha_inicio IS NOT NULL)", name=op.f('ck_asignacion_incidencia_inicio')),
    sa.CheckConstraint("origen = 'ADMINISTRADOR' OR estado NOT IN ('PENDIENTE', 'RECHAZADA', 'CANCELADA')", name=op.f('ck_asignacion_incidencia_reserva')),
    sa.CheckConstraint("origen <> 'ADMINISTRADOR' OR asignada_por_usuario_id IS NOT NULL", name=op.f('ck_asignacion_incidencia_autor')),
    sa.CheckConstraint("estado IN ('PENDIENTE', 'VIGENTE', 'FINALIZADA', 'RECHAZADA', 'CANCELADA')", name=op.f('ck_asignacion_incidencia_estado_valido')),
    sa.CheckConstraint("motivo_fin IN ('DERIVACION', 'SIN_RESPUESTA', 'TECNICO_DESACTIVADO', 'CIERRE')", name=op.f('ck_asignacion_incidencia_motivo_fin_valido')),
    sa.CheckConstraint("origen IN ('BANDEJA', 'ADMINISTRADOR', 'DERIVACION', 'REAPERTURA')", name=op.f('ck_asignacion_incidencia_origen_valido')),
    sa.CheckConstraint('fecha_inicio >= fecha_creacion AND fecha_fin >= fecha_creacion AND fecha_fin >= fecha_inicio', name=op.f('ck_asignacion_incidencia_fechas')),
    sa.ForeignKeyConstraint(['asignada_por_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_asignacion_incidencia_asignada_por', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['incidencia_id', 'empresa_proveedora_id'], ['incidencia.id', 'incidencia.empresa_proveedora_id'], name='fk_asignacion_incidencia_incidencia', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['tecnico_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_asignacion_incidencia_tecnico', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_asignacion_incidencia'))
    )
    op.create_index(op.f('ix_asignacion_incidencia_incidencia_id'), 'asignacion_incidencia', ['incidencia_id'], unique=False)
    op.create_index(op.f('ix_asignacion_incidencia_tecnico_usuario_id'), 'asignacion_incidencia', ['tecnico_usuario_id'], unique=False)
    op.create_index('uq_asignacion_incidencia_abierta', 'asignacion_incidencia', ['incidencia_id'], unique=True, postgresql_where=sa.text("estado IN ('PENDIENTE', 'VIGENTE')"))
    op.create_table('derivacion_incidencia',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('origen_usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('destino_usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('solicitada_por_usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('motivo', sa.String(length=500), nullable=False),
    sa.Column('estado', sa.String(length=20), server_default=sa.text("'PENDIENTE'"), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_respuesta', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(estado = 'PENDIENTE') = (fecha_respuesta IS NULL)", name=op.f('ck_derivacion_incidencia_respuesta')),
    sa.CheckConstraint("btrim(motivo) <> ''", name=op.f('ck_derivacion_incidencia_motivo_no_vacio')),
    sa.CheckConstraint("estado IN ('PENDIENTE', 'ACEPTADA', 'RECHAZADA', 'CANCELADA')", name=op.f('ck_derivacion_incidencia_estado_valido')),
    sa.CheckConstraint('fecha_respuesta >= fecha_creacion', name=op.f('ck_derivacion_incidencia_fechas')),
    sa.CheckConstraint('origen_usuario_id <> destino_usuario_id', name=op.f('ck_derivacion_incidencia_personas')),
    sa.ForeignKeyConstraint(['destino_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_derivacion_incidencia_destino', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['incidencia_id', 'empresa_proveedora_id'], ['incidencia.id', 'incidencia.empresa_proveedora_id'], name='fk_derivacion_incidencia_incidencia', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['origen_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_derivacion_incidencia_origen', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['solicitada_por_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_derivacion_incidencia_solicitada_por', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_derivacion_incidencia'))
    )
    op.create_index(op.f('ix_derivacion_incidencia_destino_usuario_id'), 'derivacion_incidencia', ['destino_usuario_id'], unique=False)
    op.create_index(op.f('ix_derivacion_incidencia_incidencia_id'), 'derivacion_incidencia', ['incidencia_id'], unique=False)
    op.create_index(op.f('ix_derivacion_incidencia_origen_usuario_id'), 'derivacion_incidencia', ['origen_usuario_id'], unique=False)
    op.create_index('uq_derivacion_incidencia_pendiente', 'derivacion_incidencia', ['incidencia_id'], unique=True, postgresql_where=sa.text("estado = 'PENDIENTE'"))
    op.create_table('evaluacion_incidencia',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('calificacion', sa.SmallInteger(), nullable=False),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.CheckConstraint('calificacion BETWEEN 1 AND 5', name=op.f('ck_evaluacion_incidencia_calificacion')),
    sa.ForeignKeyConstraint(['incidencia_id', 'empresa_proveedora_id'], ['incidencia.id', 'incidencia.empresa_proveedora_id'], name='fk_evaluacion_incidencia_incidencia', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_evaluacion_incidencia_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evaluacion_incidencia')),
    sa.UniqueConstraint('id', 'empresa_proveedora_id', name=op.f('uq_evaluacion_incidencia_id_empresa_proveedora_id')),
    sa.UniqueConstraint('incidencia_id', name=op.f('uq_evaluacion_incidencia_incidencia_id'))
    )
    op.create_table('evento_incidencia',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('tipo', sa.String(length=50), nullable=False),
    sa.Column('detalle', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('fecha_hora', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.CheckConstraint("btrim(tipo) <> ''", name=op.f('ck_evento_incidencia_tipo_no_vacio')),
    sa.CheckConstraint("jsonb_typeof(detalle) = 'object'", name=op.f('ck_evento_incidencia_detalle_objeto')),
    sa.ForeignKeyConstraint(['incidencia_id'], ['incidencia.id'], name=op.f('fk_evento_incidencia_incidencia_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_evento_incidencia_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evento_incidencia'))
    )
    op.create_index(op.f('ix_evento_incidencia_incidencia_id_id'), 'evento_incidencia', ['incidencia_id', 'id'], unique=False)
    op.create_table('mensaje',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('conversacion_id', sa.BigInteger(), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=True),
    sa.Column('remitente_usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('tipo', sa.String(length=10), nullable=False),
    sa.Column('contenido', sa.String(length=5000), nullable=False),
    sa.Column('identificador_envio', sa.Uuid(), nullable=True),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.CheckConstraint("(tipo = 'USUARIO') = (remitente_usuario_id IS NOT NULL) AND (tipo = 'USUARIO') = (identificador_envio IS NOT NULL)", name=op.f('ck_mensaje_remitente')),
    sa.CheckConstraint("btrim(contenido) <> ''", name=op.f('ck_mensaje_contenido_no_vacio')),
    sa.CheckConstraint("tipo IN ('USUARIO', 'SISTEMA')", name=op.f('ck_mensaje_tipo_valido')),
    sa.ForeignKeyConstraint(['conversacion_id'], ['conversacion.id'], name=op.f('fk_mensaje_conversacion_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['incidencia_id', 'conversacion_id'], ['incidencia.id', 'incidencia.conversacion_id'], name='fk_mensaje_incidencia', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['remitente_usuario_id'], ['usuario.id'], name=op.f('fk_mensaje_remitente_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_mensaje')),
    sa.UniqueConstraint('remitente_usuario_id', 'identificador_envio', name=op.f('uq_mensaje_remitente_usuario_id_identificador_envio'))
    )
    op.create_index(op.f('ix_mensaje_conversacion_id_id'), 'mensaje', ['conversacion_id', 'id'], unique=False)
    op.create_index(op.f('ix_mensaje_incidencia_id_id'), 'mensaje', ['incidencia_id', 'id'], unique=False)
    op.create_table('notificacion',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('usuario_id', sa.BigInteger(), nullable=False),
    sa.Column('tipo', sa.String(length=50), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=True),
    sa.Column('ruc_id', sa.BigInteger(), nullable=True),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_lectura', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("btrim(tipo) <> ''", name=op.f('ck_notificacion_tipo_no_vacio')),
    sa.CheckConstraint('fecha_lectura >= fecha_creacion', name=op.f('ck_notificacion_fechas')),
    sa.ForeignKeyConstraint(['incidencia_id'], ['incidencia.id'], name=op.f('fk_notificacion_incidencia_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['ruc_id'], ['ruc.id'], name=op.f('fk_notificacion_ruc_id'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['usuario_id'], ['usuario.id'], name=op.f('fk_notificacion_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notificacion'))
    )
    op.create_index('ix_notificacion_no_leida', 'notificacion', ['usuario_id'], unique=False, postgresql_where=sa.text('fecha_lectura IS NULL'))
    op.create_index(op.f('ix_notificacion_usuario_id_id'), 'notificacion', ['usuario_id', 'id'], unique=False)
    op.create_table('solicitud_atencion',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('solicitada_por_usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('origen', sa.String(length=20), nullable=False),
    sa.Column('estado', sa.String(length=20), server_default=sa.text("'PENDIENTE'"), nullable=False),
    sa.Column('atendida_por_usuario_id', sa.BigInteger(), nullable=True),
    sa.Column('fecha_creacion', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('fecha_atencion', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(estado = 'ATENDIDA') = (fecha_atencion IS NOT NULL) AND (fecha_atencion IS NULL) = (atendida_por_usuario_id IS NULL)", name=op.f('ck_solicitud_atencion_atencion')),
    sa.CheckConstraint("(origen = 'DEVOLUCION') = (solicitada_por_usuario_id IS NULL)", name=op.f('ck_solicitud_atencion_solicitante')),
    sa.CheckConstraint("estado IN ('PENDIENTE', 'ATENDIDA')", name=op.f('ck_solicitud_atencion_estado_valido')),
    sa.CheckConstraint("origen IN ('REPORTE', 'CLIENTE', 'REAPERTURA', 'DEVOLUCION')", name=op.f('ck_solicitud_atencion_origen_valido')),
    sa.CheckConstraint('fecha_atencion >= fecha_creacion', name=op.f('ck_solicitud_atencion_fechas')),
    sa.ForeignKeyConstraint(['atendida_por_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_solicitud_atencion_atendida_por', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['incidencia_id', 'empresa_proveedora_id'], ['incidencia.id', 'incidencia.empresa_proveedora_id'], name='fk_solicitud_atencion_incidencia', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['solicitada_por_usuario_id'], ['usuario.id'], name=op.f('fk_solicitud_atencion_solicitada_por_usuario_id'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_solicitud_atencion'))
    )
    op.create_index(op.f('ix_solicitud_atencion_incidencia_id'), 'solicitud_atencion', ['incidencia_id'], unique=False)
    op.create_index('uq_solicitud_atencion_pendiente', 'solicitud_atencion', ['incidencia_id'], unique=True, postgresql_where=sa.text("estado = 'PENDIENTE'"))
    op.create_table('evaluacion_tecnico',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('evaluacion_incidencia_id', sa.BigInteger(), nullable=False),
    sa.Column('empresa_proveedora_id', sa.BigInteger(), nullable=False),
    sa.Column('tecnico_usuario_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['evaluacion_incidencia_id', 'empresa_proveedora_id'], ['evaluacion_incidencia.id', 'evaluacion_incidencia.empresa_proveedora_id'], name='fk_evaluacion_tecnico_evaluacion', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['tecnico_usuario_id', 'empresa_proveedora_id'], ['usuario.id', 'usuario.empresa_proveedora_id'], name='fk_evaluacion_tecnico_tecnico', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evaluacion_tecnico')),
    sa.UniqueConstraint('evaluacion_incidencia_id', 'tecnico_usuario_id', name='uq_evaluacion_tecnico_participante')
    )
    op.create_index(op.f('ix_evaluacion_tecnico_tecnico_usuario_id'), 'evaluacion_tecnico', ['tecnico_usuario_id'], unique=False)

    # Los mensajes, el historial y las evaluaciones solo se insertan y consultan.
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON mensaje, evento_incidencia, "
        "evaluacion_incidencia, evaluacion_tecnico FROM CURRENT_USER"
    )
    # La clave foránea de evaluacion_tecnico bloquea la fila que referencia, y
    # PostgreSQL exige para ello algún permiso UPDATE. Se da sobre la única columna que
    # no puede cambiar: la incidencia es siempre de una sola proveedora.
    op.execute(
        "GRANT UPDATE (empresa_proveedora_id) ON evaluacion_incidencia TO CURRENT_USER"
    )
    # El resto cambia de estado, pero nunca se borra.
    op.execute(
        "REVOKE DELETE, TRUNCATE ON conversacion, incidencia, solicitud_atencion, "
        "asignacion_incidencia, derivacion_incidencia FROM CURRENT_USER"
    )
    # Cada jefe o trabajador ya registrado, activo o no, recibe su conversación.
    op.execute(
        "INSERT INTO conversacion (usuario_id, cliente_empresarial_id) "
        "SELECT id, cliente_empresarial_id FROM usuario "
        "WHERE cliente_empresarial_id IS NOT NULL ORDER BY id"
    )


def downgrade() -> None:
    """Elimina las diez tablas y sus datos. Las cuentas se conservan."""
    op.drop_index(op.f('ix_evaluacion_tecnico_tecnico_usuario_id'), table_name='evaluacion_tecnico')
    op.drop_table('evaluacion_tecnico')
    op.drop_index('uq_solicitud_atencion_pendiente', table_name='solicitud_atencion', postgresql_where=sa.text("estado = 'PENDIENTE'"))
    op.drop_index(op.f('ix_solicitud_atencion_incidencia_id'), table_name='solicitud_atencion')
    op.drop_table('solicitud_atencion')
    op.drop_index(op.f('ix_notificacion_usuario_id_id'), table_name='notificacion')
    op.drop_index('ix_notificacion_no_leida', table_name='notificacion', postgresql_where=sa.text('fecha_lectura IS NULL'))
    op.drop_table('notificacion')
    op.drop_index(op.f('ix_mensaje_incidencia_id_id'), table_name='mensaje')
    op.drop_index(op.f('ix_mensaje_conversacion_id_id'), table_name='mensaje')
    op.drop_table('mensaje')
    op.drop_index(op.f('ix_evento_incidencia_incidencia_id_id'), table_name='evento_incidencia')
    op.drop_table('evento_incidencia')
    op.drop_table('evaluacion_incidencia')
    op.drop_index('uq_derivacion_incidencia_pendiente', table_name='derivacion_incidencia', postgresql_where=sa.text("estado = 'PENDIENTE'"))
    op.drop_index(op.f('ix_derivacion_incidencia_origen_usuario_id'), table_name='derivacion_incidencia')
    op.drop_index(op.f('ix_derivacion_incidencia_incidencia_id'), table_name='derivacion_incidencia')
    op.drop_index(op.f('ix_derivacion_incidencia_destino_usuario_id'), table_name='derivacion_incidencia')
    op.drop_table('derivacion_incidencia')
    op.drop_index('uq_asignacion_incidencia_abierta', table_name='asignacion_incidencia', postgresql_where=sa.text("estado IN ('PENDIENTE', 'VIGENTE')"))
    op.drop_index(op.f('ix_asignacion_incidencia_tecnico_usuario_id'), table_name='asignacion_incidencia')
    op.drop_index(op.f('ix_asignacion_incidencia_incidencia_id'), table_name='asignacion_incidencia')
    op.drop_table('asignacion_incidencia')
    op.drop_index(op.f('ix_incidencia_tecnico_responsable_id'), table_name='incidencia')
    op.drop_index(op.f('ix_incidencia_ruc_id'), table_name='incidencia')
    op.drop_index('ix_incidencia_por_responder', table_name='incidencia', postgresql_where=sa.text('fecha_limite_respuesta IS NOT NULL'))
    op.drop_index('ix_incidencia_por_confirmar', table_name='incidencia', postgresql_where=sa.text('fecha_limite_confirmacion IS NOT NULL'))
    op.drop_index(op.f('ix_incidencia_empresa_proveedora_id_estado'), table_name='incidencia')
    op.drop_index(op.f('ix_incidencia_conversacion_id'), table_name='incidencia')
    op.drop_index(op.f('ix_incidencia_cliente_empresarial_id'), table_name='incidencia')
    op.drop_table('incidencia')
    op.drop_index(op.f('ix_conversacion_cliente_empresarial_id'), table_name='conversacion')
    op.drop_table('conversacion')
    op.drop_constraint(op.f('uq_usuario_id_empresa_proveedora_id'), 'usuario', type_='unique')
