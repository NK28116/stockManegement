from datetime import datetime

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Portfolio(Base):
    """
    保有銘柄（ポートフォリオ）管理テーブル
    """

    __tablename__ = "portfolio"

    # サロゲートキー（ID）を導入し、同日同銘柄の複数取引に対応
    id = Column(Integer, primary_key=True, autoincrement=True)

    code = Column(String, nullable=False, index=True)
    name = Column(String)
    quantity = Column(Integer)

    # 金額は NUMERIC 型を使用 (全体桁数, 小数点以下桁数)
    purchase_price = Column(Numeric(10, 2))
    purchase_date = Column(Date, nullable=False)

    status = Column(String)  # 'HOLD', 'SOLD' など

    current_price = Column(Numeric(10, 2))
    profit_loss = Column(Numeric(15, 2))
    profit_loss_percent = Column(Numeric(10, 4))  # パーセントは数値で管理

    last_updated = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    purpose = Column(Text)

    # 既存のCSVインポートロジック（code + purchase_dateでユニーク）を維持したい場合のみ有効化
    # ただし、デイトレード等に対応するならこの制約は外すべき
    __table_args__ = (
        UniqueConstraint("code", "purchase_date", name="uix_portfolio_code_date"),
    )


class Stock(Base):
    __tablename__ = "stocks"

    code = Column(String, primary_key=True)
    name = Column(String)
    market = Column(String)


class DailyPrice(Base):
    __tablename__ = "daily_prices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    stock_code = Column(String, nullable=False, index=True)
    date = Column(Date, nullable=False)
    open = Column(Numeric(10, 2))
    high = Column(Numeric(10, 2))
    low = Column(Numeric(10, 2))
    close = Column(Numeric(10, 2))
    volume = Column(Integer)
    rsi = Column(Numeric(10, 2))
    bb_upper = Column(Numeric(10, 2))
    bb_lower = Column(Numeric(10, 2))

    __table_args__ = (
        UniqueConstraint("stock_code", "date", name="uix_daily_price_code_date"),
    )


class Signal(Base):
    """
    週足スイングトレード分析シグナルテーブル
    """

    __tablename__ = "signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String, nullable=False, index=True)
    analysis_date = Column(Date, nullable=False)
    signal_type = Column(String, nullable=False)  # 'LONG', 'SHORT', 'NONE'
    score = Column(Integer)
    detected_patterns = Column(String)  # JSON 形式で保存
    stop_loss = Column(Float)
    take_profit = Column(Float)
    rationale = Column(Text)
    created_at = Column(DateTime, default=datetime.now)


class SignalHistory(Base):
    """
    シグナル履歴テーブル
    売買シグナルの履歴を記録する
    """

    __tablename__ = "signal_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    stock_code = Column(String, nullable=False, index=True)
    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    signal = Column(String, nullable=False)  # 'BUY', 'SELL', 'HOLD'
    price = Column(Numeric(10, 2), nullable=False)
    reason = Column(Text)  # 'パターン（++）エントリー' など
    rule_version = Column(String)  # 使用したルールのバージョン


class Watchlist(Base):
    """
    監視銘柄（ウォッチリスト）テーブル
    保有していないが追跡したい銘柄を登録する
    """

    __tablename__ = "watchlist"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String, nullable=False, unique=True, index=True)
    added_at = Column(DateTime, default=datetime.now, nullable=False)
    tags = Column(String)
    priority = Column(Integer, default=0, nullable=False)


class StockNote(Base):
    """
    銘柄メモテーブル
    1 銘柄に対して複数のフリーテキストメモを保持する
    """

    __tablename__ = "stock_notes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String, nullable=False, index=True)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.now, onupdate=datetime.now, nullable=False
    )


class TradeSale(Base):
    """
    売却の記録 (実現損益の元データ)

    ポートフォリオ CSV は売却すると株数が 0 になり、売却単価が残らなかった (Issue #51)。
    月次の実現損益を後から集計できるよう、売却 1 回ごとに 1 行を残す。
    executed_at は UTC (タイムゾーンなし) で保存し、月の区切りは日本時間で判定する。
    """

    __tablename__ = "trade_sales"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String, nullable=False, index=True)
    quantity = Column(Integer, nullable=False)
    sale_price = Column(Numeric(12, 2), nullable=False)  # 約定単価
    cost_basis = Column(Numeric(12, 2), nullable=False)  # 売却時点の平均取得単価
    fees = Column(Numeric(12, 2), nullable=False, default=0)  # 手数料などの直接費
    realized_pnl = Column(Numeric(15, 2), nullable=False)
    sell_type = Column(String, nullable=False)  # 'profit' / 'loss'
    executed_at = Column(DateTime, nullable=False, index=True)
    # 証券会社の約定番号 (任意)。同じ約定を二重に計上しないよう、入力されたものは一意にする
    execution_id = Column(String, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class TradingHalt(Base):
    """
    月中損失による新規取引の停止 (第5版 独立リスク管理)

    日本時間の当月の累積実現損益が一度でも 0 円未満になったら 1 行作る。
    released_at が空のあいだは新規の購入を止める。同月中の再開はできず、
    月が替わっても自動では解除しない (release_halt で本人の承認 ID を記録して解除する)。
    """

    __tablename__ = "trading_halts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    month = Column(String, nullable=False, unique=True)  # 日本時間の月 'YYYY-MM'
    reason = Column(Text, nullable=False)
    triggered_at = Column(DateTime, nullable=False)  # UTC
    cumulative_pnl = Column(Numeric(15, 2), nullable=False)  # 停止した時点の累積
    trigger_sale_id = Column(Integer)  # 0 円未満になった売却 (trade_sales.id)
    released_at = Column(DateTime)  # UTC
    release_approval_id = Column(String)
    released_by = Column(String)
