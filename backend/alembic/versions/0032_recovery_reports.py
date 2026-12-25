"""Store dry-run results alongside their job, independent of archive history."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0032_recovery_reports"
down_revision = "0031_monitoring"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "job_recovery_rows",
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("archive_id", sa.Integer(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
    )


def downgrade():
    op.drop_table("job_recovery_rows")
