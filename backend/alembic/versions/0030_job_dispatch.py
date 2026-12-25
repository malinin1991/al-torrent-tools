"""Track ownership of queued jobs and temporary file checks."""

from alembic import op
import sqlalchemy as sa

revision = "0030_job_dispatch"
down_revision = "0029_backoffice_torrent_cache"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("torrent_files", sa.Column("checking_job_id", sa.Integer(), nullable=True))
    op.create_index("ix_torrent_files_checking_job", "torrent_files", ["checking_job_id"],
                    postgresql_where=sa.text("checking_job_id IS NOT NULL"))
    op.add_column("jobs", sa.Column("dispatch_token", sa.String(32), nullable=True))
    op.add_column("jobs", sa.Column("dispatch_until", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_index("ix_torrent_files_checking_job", table_name="torrent_files")
    op.drop_column("torrent_files", "checking_job_id")
    op.drop_column("jobs", "dispatch_until")
    op.drop_column("jobs", "dispatch_token")
