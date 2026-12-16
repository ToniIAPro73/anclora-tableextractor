"""Access requests, SecureFlow external_ref, and Anclora Identity explicit link."""
from alembic import op
import sqlalchemy as sa

revision = "0003_access_journey_and_identity"
down_revision = "0002_auth_access_control"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("identity_sub", sa.Text(), nullable=True))
    op.create_unique_constraint("uq_users_identity_sub", "users", ["identity_sub"])
    op.create_table(
        "auth_access_requests",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("locale", sa.Text(), nullable=False, server_default="es"),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("external_ref", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_auth_access_requests_email", "auth_access_requests", ["email"])
    op.create_index("ix_auth_access_requests_status", "auth_access_requests", ["status"])


def downgrade() -> None:
    op.drop_index("ix_auth_access_requests_status", table_name="auth_access_requests")
    op.drop_index("ix_auth_access_requests_email", table_name="auth_access_requests")
    op.drop_table("auth_access_requests")
    op.drop_constraint("uq_users_identity_sub", "users", type_="unique")
    op.drop_column("users", "identity_sub")
