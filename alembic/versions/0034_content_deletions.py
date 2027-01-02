"""The document-deletion outbox (G-32).

Revision ID: 0034
Revises: 0033

A row is written in the transaction that deletes a document, and is pending
until the AI service confirms it has removed the document's index. One row
per document: a deleted document can't be deleted again.

Nothing existing changes and no rows are written.
"""

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

_TABLE = "content_deletions"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("asset_id", sa.String(36), nullable=False),
        sa.Column("source_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("state", sa.String(8), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        # No ondelete: an unfinished deletion must never be lost with its document.
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["content_assets.tenant_id", "content_assets.id"],
            name="fk_content_deletions_asset",
        ),
        sa.UniqueConstraint("tenant_id", "asset_id", name="uq_content_deletions_asset"),
        sa.CheckConstraint("state IN ('pending', 'done')", name="ck_content_deletions_state"),
        sa.CheckConstraint("(state = 'pending') = (completed_at IS NULL)", name="ck_content_deletions_completed"),
        sa.CheckConstraint("attempts >= 0", name="ck_content_deletions_attempts"),
    )
    op.create_index("ix_content_deletions_due", _TABLE, ["next_attempt_at"], postgresql_where=sa.text("state = 'pending'"))


def downgrade() -> None:
    op.drop_index("ix_content_deletions_due", table_name=_TABLE)
    op.drop_table(_TABLE)
