"""Persist dispatch dates, archive revision and evidence for future qB stops."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0031_monitoring"
down_revision = "0030_job_dispatch"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("encoder_auto_items", sa.Column("absent_torrent_id", sa.Integer(), nullable=True))
    op.add_column("encoder_auto_items", sa.Column("last_attempt_at", sa.DateTime(), nullable=True))
    op.add_column("encoder_auto_items", sa.Column("retry_after", sa.DateTime(), nullable=True))
    op.add_column("torrent_archive", sa.Column("metadata_revision", sa.Integer(), nullable=True))
    op.add_column("torrent_archive", sa.Column("qb_retirement", JSONB(), nullable=True))


def downgrade():
    op.drop_column("encoder_auto_items", "absent_torrent_id")
    op.drop_column("torrent_archive", "qb_retirement")
    op.drop_column("torrent_archive", "metadata_revision")
    op.drop_column("encoder_auto_items", "retry_after")
    op.drop_column("encoder_auto_items", "last_attempt_at")
