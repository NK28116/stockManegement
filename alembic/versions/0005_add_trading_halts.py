"""add trading_halts table (月中損失停止)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-17

月中損失による新規取引の停止状態を保存するテーブルを追加する。
既存テーブルには触れない。テーブルが既にある DB では何もしない。
"""

from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "trading_halts" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "trading_halts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("month", sa.String(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("triggered_at", sa.DateTime(), nullable=False),
        sa.Column("cumulative_pnl", sa.Numeric(15, 2), nullable=False),
        sa.Column("trigger_sale_id", sa.Integer(), nullable=True),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("release_approval_id", sa.String(), nullable=True),
        sa.Column("released_by", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("month", name="uq_trading_halts_month"),
    )


def downgrade() -> None:
    # 停止の履歴は保持する規則のため、巻き戻しでは削除しない
    pass
