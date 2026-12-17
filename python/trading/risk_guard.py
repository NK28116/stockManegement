"""月中損失停止 (第5版 独立リスク管理 / 停止)

- 日本時間の当月の累積実現損益が一度でも 0 円未満になったら、新規取引の停止を DB に保存する
- 停止中は新規の購入を受け付けない。停止状態を確認できないときも受け付けない (不明なら拒否)
- 同月中は再開できない。損益が回復しても、再起動しても、月が替わっても自動では解除しない
- 解除は翌月以降に、本人の承認 ID を記録して release_halt で行う
  (原因分析・再検証・承認の手続きそのものはこのモジュールの外で行う)
- 売却 (リスクの縮小) は止めない
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from python.db.models import TradeSale, TradingHalt
from python.trading import pnl


class TradingHalted(Exception):
    """新規取引が止まっている (または停止状態を確認できない)。"""


def evaluate_month(
    session: Session, month: str, now: Optional[datetime] = None
) -> Optional[TradingHalt]:
    """その月の売却を約定順にたどり、累積実現損益が一度でも 0 円未満なら停止を記録する。

    後から過去日付の売却を入力しても判定できるよう、月の売却をすべてたどる。
    新しく停止を作ったときだけ返す (flush まで。commit は呼び出し元が行う)。
    """
    if session.scalar(select(TradingHalt.id).where(TradingHalt.month == month)):
        return None

    start, end = pnl.month_range_utc(month)
    sales = session.scalars(
        select(TradeSale)
        .where(TradeSale.executed_at >= start, TradeSale.executed_at < end)
        .order_by(TradeSale.executed_at, TradeSale.id)
    ).all()

    total = Decimal("0")
    for sale in sales:
        total += pnl.to_decimal(sale.realized_pnl)
        if total < 0:
            halt = TradingHalt(
                month=month,
                reason=(
                    f"{month} の累積実現損益が {total:,.0f} 円になったため "
                    "新規取引を停止しました"
                ),
                triggered_at=pnl.to_utc_naive(now or datetime.now(timezone.utc)),
                cumulative_pnl=total,
                trigger_sale_id=sale.id,
            )
            session.add(halt)
            session.flush()
            return halt
    return None


def blocking_halts(session: Session) -> List[TradingHalt]:
    """解除されていない停止 (月を問わない)。"""
    return list(
        session.scalars(
            select(TradingHalt)
            .where(TradingHalt.released_at.is_(None))
            .order_by(TradingHalt.month)
        ).all()
    )


def assert_new_trade_allowed(session_factory=None) -> None:
    """新規取引を受け付けてよいか確かめる。だめなら TradingHalted を送出する。"""
    if session_factory is None:
        from python.db.database import get_db_session as session_factory

    try:
        with session_factory() as session:
            halts = blocking_halts(session)
    except Exception as e:
        raise TradingHalted(
            "停止状態を確認できないため、新規の購入を受け付けません "
            f"(trading_halts テーブルが無い場合は alembic upgrade head を実行してください): {e}"
        )
    if halts:
        months = ", ".join(h.month for h in halts)
        raise TradingHalted(
            f"月中損失で新規取引を停止しています ({months})。"
            "解除には原因分析・再検証と本人の承認が必要です。"
        )


def release_halt(
    session: Session,
    halt_id: int,
    approval_id: str,
    approved_by: str,
    now: Optional[datetime] = None,
) -> TradingHalt:
    """停止を解除する。同月中・承認 ID なしの解除は ValueError (flush まで)。"""
    halt = session.get(TradingHalt, halt_id)
    if halt is None:
        raise ValueError(f"停止 {halt_id} が見つかりません")
    if halt.released_at is not None:
        raise ValueError(f"停止 {halt_id} は解除済みです")
    if not (approval_id or "").strip() or not (approved_by or "").strip():
        raise ValueError("解除には本人の承認 ID と承認者が必要です")
    if session.scalar(
        select(TradingHalt.id).where(
            TradingHalt.release_approval_id == approval_id.strip()
        )
    ):
        raise ValueError(f"承認 ID {approval_id.strip()} は別の解除に使用済みです")
    now_utc = pnl.to_utc_naive(now or datetime.now(timezone.utc))
    if pnl.month_key(now_utc) <= halt.month:
        raise ValueError(f"{halt.month} の停止は同月中に解除できません (翌月以降)")

    halt.released_at = now_utc
    halt.release_approval_id = approval_id.strip()
    halt.released_by = approved_by.strip()
    session.flush()
    return halt


def halt_status(session: Session) -> dict:
    halts = blocking_halts(session)
    return {
        "new_trades_allowed": not halts,
        "halts": [
            {
                "month": h.month,
                "reason": h.reason,
                "triggered_at": pnl.format_jst(h.triggered_at),
                "cumulative_pnl": pnl.to_decimal(h.cumulative_pnl),
            }
            for h in halts
        ],
    }
