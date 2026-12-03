"""Remember how far notifications got.

``notification_state`` holds one number per notification stream, e.g. the last price-history row
already reported, so a restart neither repeats nor skips a message.

Revision ID: 002_notification_state
Revises: 001_initial
Create Date: 2026-12-03 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "002_notification_state"
down_revision: str | None = "001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE notification_state (
            name TEXT PRIMARY KEY,
            value BIGINT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS notification_state;")
