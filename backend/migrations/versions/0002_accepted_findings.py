"""runs.accepted_findings: the findings the user accepted at approval, with reasons.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05

Nullable JSONB with no default, constraint or index: NULL means "never
approved". Adding a nullable column without a default does not rewrite the
table, and dropping it is a metadata change, so both directions are cheap.

Downgrade LOSES every stored acceptance: after 0001 and back to 0002 the column
is NULL for all runs. NULL means "not approved" (the publisher refuses to build a
description without an Approval), so such runs must be approved again.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("accepted_findings", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "accepted_findings")
