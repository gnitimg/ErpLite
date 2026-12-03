"""auth attempts and database backup archives

Revision ID: 20260829_02
Revises: 20260829_01
"""
from alembic import op
import sqlalchemy as sa

revision = "20260829_02"
down_revision = "20260829_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "auth_attempts" not in tables:
        _create_auth_attempts()
    if "backup_archives" not in tables:
        _create_backup_archives()


def _create_auth_attempts() -> None:
    op.create_table(
        "auth_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ip_address", sa.String(64), server_default=""),
        sa.Column("action", sa.String(20), server_default=""),
        sa.Column("username", sa.String(60), server_default=""),
        sa.Column("success", sa.Boolean(), server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_auth_attempts_ip_address", "auth_attempts", ["ip_address"])
    op.create_index("ix_auth_attempts_action", "auth_attempts", ["action"])
    op.create_index("ix_auth_attempts_success", "auth_attempts", ["success"])
    op.create_index("ix_auth_attempts_created_at", "auth_attempts", ["created_at"])
    op.create_index("ix_auth_attempts_ip_action_time", "auth_attempts", ["ip_address", "action", "created_at"])
def _create_backup_archives() -> None:
    op.create_table(
        "backup_archives",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("filename", sa.String(255), unique=True),
        sa.Column("backup_type", sa.String(20), server_default="MANUAL"),
        sa.Column("source_backup", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.Integer(), server_default="0"),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_backup_archives_filename", "backup_archives", ["filename"])
    op.create_index("ix_backup_archives_created_at", "backup_archives", ["created_at"])


def downgrade() -> None:
    op.drop_table("backup_archives")
    op.drop_table("auth_attempts")
