"""売却の記録と実現損益の集計 (Issue #51)

実現損益 = (約定単価 - 平均取得単価) × 株数 - 手数料などの直接費
スプレッドと滑りは約定単価に含まれるため、ここでは差し引かない。

月の区切りは日本時間の月初から翌月初の直前まで。DB の executed_at は UTC
(タイムゾーンなし) で保存し、集計時に日本時間の月の範囲を UTC へ直して検索する。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from python.db.models import TradeSale

JST = timezone(timedelta(hours=9))
SELL_TYPES = ("profit", "loss")
_CENT = Decimal("0.01")


def to_decimal(value) -> Decimal:
    # float をそのまま Decimal にすると 0.1 が 0.1000000000000000055... になるため文字列を経由する
    return Decimal(str(value))


def realized_pnl(sale_price, cost_basis, quantity: int, fees=0) -> Decimal:
    pnl = (to_decimal(sale_price) - to_decimal(cost_basis)) * quantity - to_decimal(
        fees
    )
    return pnl.quantize(_CENT)


def to_utc_naive(dt: datetime) -> datetime:
    """タイムゾーンなしの値は日本時間とみなし、UTC (タイムゾーンなし) にそろえる。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def format_jst(dt_utc_naive: datetime) -> str:
    return (
        dt_utc_naive.replace(tzinfo=timezone.utc)
        .astimezone(JST)
        .strftime("%Y-%m-%d %H:%M")
    )


def month_key(dt_utc_naive: datetime) -> str:
    """UTC で保存した日時が属する日本時間の月 (例: '2026-12')。"""
    jst = dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(JST)
    return f"{jst.year:04d}-{jst.month:02d}"


def parse_month(month: str) -> Tuple[int, int]:
    try:
        year, mon = (int(part) for part in month.split("-"))
    except ValueError:
        raise ValueError(f"月は YYYY-MM で指定してください: {month}")
    if not 1 <= mon <= 12:
        raise ValueError(f"月は YYYY-MM で指定してください: {month}")
    return year, mon


def month_range_utc(month: str) -> Tuple[datetime, datetime]:
    """日本時間の月初〜翌月初を UTC (タイムゾーンなし) で返す。終わりは含まない。"""
    year, mon = parse_month(month)
    start = datetime(year, mon, 1, tzinfo=JST)
    end = datetime(year + mon // 12, mon % 12 + 1, 1, tzinfo=JST)
    return to_utc_naive(start), to_utc_naive(end)


def current_month(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return month_key(to_utc_naive(now))


def record_sale(
    session: Session,
    code: str,
    quantity: int,
    sale_price,
    cost_basis,
    sell_type: str,
    executed_at: datetime,
    fees=0,
    execution_id: Optional[str] = None,
) -> TradeSale:
    """売却を 1 行追加する (flush まで。commit は呼び出し元が行う)。

    execution_id (約定番号) が入力され、同じ番号の売却が既にあれば ValueError (二重計上の防止)。
    """
    if quantity <= 0:
        raise ValueError("売却株数は 1 以上で指定してください")
    if to_decimal(sale_price) <= 0:
        raise ValueError("売却単価は 0 より大きい値で指定してください")
    if to_decimal(fees) < 0:
        raise ValueError("手数料は 0 以上で指定してください")
    if sell_type not in SELL_TYPES:
        raise ValueError("sell_type は 'profit' か 'loss' で指定してください")
    execution_id = (execution_id or "").strip() or None
    if execution_id and session.scalar(
        select(TradeSale.id).where(TradeSale.execution_id == execution_id)
    ):
        raise ValueError(f"約定番号 {execution_id} の売却は記録済みです")

    # 保存する値 (銭単位) から実現損益を計算し、記録だけで再計算できるようにする
    sale_price = to_decimal(sale_price).quantize(_CENT)
    cost_basis = to_decimal(cost_basis).quantize(_CENT)
    fees = to_decimal(fees).quantize(_CENT)
    sale = TradeSale(
        code=code,
        quantity=quantity,
        sale_price=sale_price,
        cost_basis=cost_basis,
        fees=fees,
        realized_pnl=realized_pnl(sale_price, cost_basis, quantity, fees),
        sell_type=sell_type,
        executed_at=to_utc_naive(executed_at),
        execution_id=execution_id,
    )
    session.add(sale)
    session.flush()
    return sale


def monthly_realized(session: Session, month: str) -> dict:
    """日本時間の 1 か月分の実現損益 (合計と銘柄別)。"""
    start, end = month_range_utc(month)
    in_month = (TradeSale.executed_at >= start) & (TradeSale.executed_at < end)
    rows = session.execute(
        select(
            TradeSale.code,
            func.count(TradeSale.id),
            func.sum(TradeSale.realized_pnl),
            func.sum(TradeSale.fees),
        )
        .where(in_month)
        .group_by(TradeSale.code)
        .order_by(TradeSale.code)
    ).all()
    by_code = [
        {
            "code": code,
            "sales": count,
            "realized_pnl": to_decimal(pnl).quantize(_CENT),
            "fees": to_decimal(fees).quantize(_CENT),
        }
        for code, count, pnl, fees in rows
    ]
    return {
        "month": month,
        "realized_pnl": sum((r["realized_pnl"] for r in by_code), Decimal("0.00")),
        "fees": sum((r["fees"] for r in by_code), Decimal("0.00")),
        "sales": sum(r["sales"] for r in by_code),
        "by_code": by_code,
    }
