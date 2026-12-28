"""Agregar el permiso para corregir un RUC con historial de incidencias.

Revision ID: b27c41d09e6a
Revises: 5d910ffb14e5
Create Date: 2026-12-28 00:20:00

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b27c41d09e6a'
down_revision: Union[str, Sequence[str], None] = '5d910ffb14e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Lo añade, deshabilitado, a las proveedoras que ya existen."""
    op.execute(
        "INSERT INTO permiso_rol (empresa_proveedora_id, rol, permiso, habilitado) "
        "SELECT id, 'TECNICO', 'RUC_CORREGIR_CON_INCIDENCIAS', false "
        "FROM empresa_proveedora ORDER BY id"
    )


def downgrade() -> None:
    """Lo quita. Se pierde si estaba habilitado; la auditoría se conserva."""
    op.execute(
        "DELETE FROM permiso_rol WHERE permiso = 'RUC_CORREGIR_CON_INCIDENCIAS'"
    )
