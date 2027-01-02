"""A new upload's first scope lowers nothing.

Revision ID: 0033
Revises: 0032

0031 required every scope but institutional to be marked as a lowering. A
student's new document is ``personal`` from its first decision and nothing
could retrieve it before, so marking it would put every fresh upload in the
``denied_assets`` of the tenant's retrieving calls. Only that one case is
allowed: ``personal`` at version 1.
"""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_TABLE = "content_scope_assignments"
_NAME = "ck_content_scope_assignments_lowers"
_BEFORE = "lowers = (scope <> 'institutional')"
_AFTER = "lowers = (scope <> 'institutional') OR (NOT lowers AND scope = 'personal' AND version = 1)"


def upgrade() -> None:
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, _AFTER)


def downgrade() -> None:
    # The old rule has no room for them: they become lowerings, which only
    # denies a document nothing retrieves.
    op.execute("UPDATE content_scope_assignments SET lowers = TRUE WHERE scope = 'personal' AND NOT lowers")
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, _BEFORE)
