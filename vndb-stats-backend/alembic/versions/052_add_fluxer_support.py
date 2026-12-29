"""Add Fluxer platform columns and composite vote primary keys.

Revision ID: 052_add_fluxer_support
Revises: 051_add_vn_external_ratings
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "052_add_fluxer_support"
down_revision = "051_add_vn_external_ratings"
branch_labels = None
depends_on = None


def _has_column(inspector, table: str, column: str) -> bool:
    return any(col["name"] == column for col in inspector.get_columns(table))


def _recreate_vote_pk(inspector, table: str, cols: list[str]) -> None:
    pk = inspector.get_pk_constraint(table)
    pk_name = pk.get("name") or f"{table}_pkey"
    if pk.get("constrained_columns") == cols:
        return
    if pk.get("name"):
        op.drop_constraint(pk_name, table, type_="primary")
    op.create_primary_key(pk_name, table, cols)


def upgrade() -> None:
    inspector = inspect(op.get_bind())

    for table in ("movie_night_cycles", "roudoku_cycles"):
        for col in ("fluxer_channel_id", "fluxer_message_id"):
            if not _has_column(inspector, table, col):
                op.add_column(table, sa.Column(col, sa.BigInteger(), nullable=True))

    for table in ("movie_nominations", "roudoku_nominations"):
        if not _has_column(inspector, table, "nominated_by_platform"):
            op.add_column(
                table,
                sa.Column(
                    "nominated_by_platform",
                    sa.String(16),
                    nullable=False,
                    server_default="discord",
                ),
            )

    for table in ("movie_votes", "roudoku_votes"):
        if not _has_column(inspector, table, "platform"):
            op.add_column(
                table,
                sa.Column(
                    "platform",
                    sa.String(16),
                    nullable=False,
                    server_default="discord",
                ),
            )

    inspector = inspect(op.get_bind())
    for table in ("movie_votes", "roudoku_votes"):
        _recreate_vote_pk(inspector, table, ["cycle_id", "platform", "user_id"])


def downgrade() -> None:
    inspector = inspect(op.get_bind())

    for table in ("movie_votes", "roudoku_votes"):
        _recreate_vote_pk(inspector, table, ["cycle_id", "user_id"])
        if _has_column(inspector, table, "platform"):
            op.drop_column(table, "platform")

    for table in ("movie_nominations", "roudoku_nominations"):
        if _has_column(inspector, table, "nominated_by_platform"):
            op.drop_column(table, "nominated_by_platform")

    for table in ("movie_night_cycles", "roudoku_cycles"):
        for col in ("fluxer_message_id", "fluxer_channel_id"):
            if _has_column(inspector, table, col):
                op.drop_column(table, col)
