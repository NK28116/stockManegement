"""add trade_sales table (Issue #51)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-17

売却単価・株数・約定日時・手数料を残すテーブルを追加する。
既存テーブルには触れない。テーブルが既にある DB では何もしない。
"""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "trade_sales" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "trade_sales",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("sale_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("cost_basis", sa.Numeric(12, 2), nullable=False),
        sa.Column("fees", sa.Numeric(12, 2), nullable=False),
        sa.Column("realized_pnl", sa.Numeric(15, 2), nullable=False),
        sa.Column("sell_type", sa.String(), nullable=False),
        sa.Column("executed_at", sa.DateTime(), nullable=False),
        sa.Column("execution_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_id", name="uq_trade_sales_execution_id"),
    )
    op.create_index(op.f("ix_trade_sales_code"), "trade_sales", ["code"], unique=False)
    op.create_index(
        op.f("ix_trade_sales_executed_at"), "trade_sales", ["executed_at"], unique=False
    )


def downgrade() -> None:
    # 売却の記録は月次損益の元データのため、巻き戻しでは削除しない
    pass
