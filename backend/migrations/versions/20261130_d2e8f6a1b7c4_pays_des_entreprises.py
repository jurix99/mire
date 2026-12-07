"""Pays des entreprises (découverte hors de France) ; les entreprises déjà connues sont françaises

Revision ID: d2e8f6a1b7c4
Revises: c1d7e5a9f3b8
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2e8f6a1b7c4"
down_revision: str | None = "c1d7e5a9f3b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("companies", sa.Column("country", sa.String(length=2), nullable=True))
    op.create_index("ix_companies_country", "companies", ["country"])
    # Jusqu'ici, la découverte ne recensait que des entreprises françaises
    op.execute("UPDATE companies SET country = 'FR'")


def downgrade() -> None:
    op.drop_index("ix_companies_country", table_name="companies")
    op.drop_column("companies", "country")
