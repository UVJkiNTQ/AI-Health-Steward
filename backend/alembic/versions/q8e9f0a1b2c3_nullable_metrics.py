"""Keep qualitative results separate and correct postmeal low flags."""
from alembic import op
import sqlalchemy as sa

revision = "q8e9f0a1b2c3"
down_revision = "p7d8e9f0a1b2"


def upgrade():
    op.create_table("draft_receipts",
        sa.Column("draft_id", sa.String(32), primary_key=True),
        sa.Column("member_id", sa.BigInteger(), sa.ForeignKey("family_members.id", ondelete="CASCADE"), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False))
    op.add_column("paired_devices", sa.Column("previous_hash", sa.String(64)))
    op.add_column("paired_devices", sa.Column("previous_until", sa.DateTime(timezone=True)))
    op.add_column("report_records", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("report_records", sa.Column("content_digest", sa.String(64), nullable=True))
    op.create_index("uq_archived_report_content", "report_records", ["member_id", "content_digest"],
                    unique=True, postgresql_where=sa.text("status='archived'"))
    op.alter_column("metric_records", "value", existing_type=sa.Float(), nullable=True)
    op.execute("""UPDATE metric_records SET value = NULL
                  WHERE source_type='report' AND value=0 AND text_value IS NOT NULL""")
    op.execute("""UPDATE metric_records AS m SET
        reference_lower = CASE WHEN f.birth_date > CAST(m.measured_at AT TIME ZONE 'Asia/Shanghai' AS date) - interval '18 years'
                               THEN 3.3 ELSE 3.9 END
        FROM family_members AS f WHERE m.member_id=f.id AND m.metric_name='postmeal_glucose'
        AND (m.reference_lower IS NULL OR m.reference_lower=0) AND m.value IS NOT NULL""")
    op.execute("""UPDATE metric_records SET
        is_abnormal = true, is_critical = is_critical OR value BETWEEN 0.5 AND 2.8
        WHERE metric_name='postmeal_glucose' AND (value < reference_lower OR value <= 2.8)
        AND value > 0""")


def downgrade():
    op.drop_table("draft_receipts")
    op.drop_column("paired_devices", "previous_hash")
    op.drop_column("paired_devices", "previous_until")
    op.drop_column("report_records", "version")
    op.drop_index("uq_archived_report_content", table_name="report_records")
    op.drop_column("report_records", "content_digest")
    op.execute("UPDATE metric_records SET value=0 WHERE value IS NULL")
    op.alter_column("metric_records", "value", existing_type=sa.Float(), nullable=False)
