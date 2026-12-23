"""add paired_devices table, report_records.is_redacted, and core indexes

Revision ID: p7d8e9f0a1b2
Revises: o6c7d8e9f0a1
Create Date: 2026-12-23 13:15:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "p7d8e9f0a1b2"
down_revision = "o6c7d8e9f0a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "paired_devices" not in existing_tables:
        op.create_table(
            "paired_devices",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("device_name", sa.String(length=128), nullable=False, server_default="Unknown Device"),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("member_id", sa.BigInteger(), nullable=True),
            sa.Column("platform", sa.String(length=16), nullable=True),
            sa.Column("role", sa.String(length=16), nullable=False, server_default="admin"),
            sa.Column("paired_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("token_issued_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("token_ttl", sa.Integer(), nullable=False, server_default="2592000"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_paired_devices_token_hash", "paired_devices", ["token_hash"], unique=True)

    report_cols = {c["name"] for c in inspector.get_columns("report_records")}
    if "is_redacted" not in report_cols:
        op.add_column(
            "report_records",
            sa.Column("is_redacted", sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    # Core indexes for time-series and per-member queries
    indexes = [
        ("ix_metric_records_member_measured", "metric_records", ["member_id", "measured_at"]),
        ("ix_metric_records_member_name_measured", "metric_records", ["member_id", "metric_name", "measured_at"]),
        ("ix_diagnoses_member_id", "diagnoses", ["member_id"]),
        ("ix_medications_member_id", "medications", ["member_id"]),
        ("ix_allergies_member_id", "allergies", ["member_id"]),
        ("ix_lifestyles_member_id", "lifestyles", ["member_id"]),
        ("ix_family_histories_member_id", "family_histories", ["member_id"]),
        ("ix_surgeries_member_id", "surgeries", ["member_id"]),
        ("ix_vaccinations_member_id", "vaccinations", ["member_id"]),
        ("ix_chat_messages_member_source_id", "chat_messages", ["member_id", "source", "id"]),
        ("ix_report_chunks_report_id", "report_chunks", ["report_id"]),
    ]
    for idx_name, table_name, cols in indexes:
        if table_name not in existing_tables:
            continue
        existing_idx = {ix["name"] for ix in inspector.get_indexes(table_name)}
        if idx_name not in existing_idx:
            op.create_index(idx_name, table_name, cols, unique=False)


def downgrade() -> None:
    for idx_name, table_name in [
        ("ix_report_chunks_report_id", "report_chunks"),
        ("ix_chat_messages_member_source_id", "chat_messages"),
        ("ix_vaccinations_member_id", "vaccinations"),
        ("ix_surgeries_member_id", "surgeries"),
        ("ix_family_histories_member_id", "family_histories"),
        ("ix_lifestyles_member_id", "lifestyles"),
        ("ix_allergies_member_id", "allergies"),
        ("ix_medications_member_id", "medications"),
        ("ix_diagnoses_member_id", "diagnoses"),
        ("ix_metric_records_member_name_measured", "metric_records"),
        ("ix_metric_records_member_measured", "metric_records"),
    ]:
        op.drop_index(idx_name, table_name=table_name)
    op.drop_column("report_records", "is_redacted")
    op.drop_index("ix_paired_devices_token_hash", table_name="paired_devices")
    op.drop_table("paired_devices")
