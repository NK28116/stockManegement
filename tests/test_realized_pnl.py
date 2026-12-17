"""売却の記録と実現損益 (Issue #51)

- 売却単価・株数・約定日時・手数料を trade_sales へ残し、実現損益を計算する
- 実現損益 = (約定単価 - 平均取得単価) × 株数 - 手数料 (スプレッド・滑りは再控除しない)
- 月次の集計は日本時間の月初〜翌月初直前
- DB へ残せなかった売却は一覧も変更しない (月次損益から漏れないように)
- 売り切った行は株数 0 でも実現損益を表示し続ける
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from python.db.models import Base, TradeSale, TradingHalt
from python.trading import buy_and_sell_stock as bss
from python.trading import pnl
from python.trading.stock_status import StockStatus
from python.web.routes import actions, analytics, charts

COLUMNS = ["code", "name", "quantity", "purchase_price", "purchase_date", "purpose", "status"]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(bss, "get_price", lambda code: 1500.0)
    monkeypatch.setattr(bss, "get_name", lambda code: f"NAME-{code}")
    monkeypatch.setattr("python.utils.alert.send_alert", lambda *a, **k: None)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine, tables=[TradeSale.__table__, TradingHalt.__table__])
    Session = sessionmaker(bind=engine)

    @contextmanager
    def factory():
        session = Session()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    factory.Session = Session
    return factory


@pytest.fixture
def store(monkeypatch):
    data = {
        "df": pd.DataFrame(
            [
                ["7203.T", "TOYOTA", 100, 1000.0, "2026-11-01", "swing", StockStatus.HOLDING],
                ["9434.T", "SOFTBANK", 50, 200.0, "2026-11-01", "long", StockStatus.HOLDING],
            ],
            columns=COLUMNS,
        ),
        "saves": 0,
    }

    def save(df, path):
        data["df"] = df.copy()
        data["saves"] += 1

    monkeypatch.setattr(bss, "load_codes", lambda path: data["df"].copy())
    monkeypatch.setattr(bss, "save_codes", save)
    return data


def _sales(db):
    with db() as session:
        return session.execute(select(TradeSale).order_by(TradeSale.id)).scalars().all()


# --- 計算 ---------------------------------------------------------------------


def test_realized_pnl_subtracts_fees_once():
    assert pnl.realized_pnl(1200, 1000, 100, 550) == Decimal("19450.00")
    assert pnl.realized_pnl(950, 1000, 100, 0) == Decimal("-5000.00")


def test_realized_pnl_has_no_float_error():
    assert pnl.realized_pnl(0.3, 0.1, 1, 0.2) == Decimal("0.00")


def test_month_range_is_jst_month_in_utc():
    start, end = pnl.month_range_utc("2026-12")
    assert start == datetime(2026, 11, 30, 15, 0)
    assert end == datetime(2026, 12, 31, 15, 0)


def test_month_key_uses_jst_boundary():
    # 日本時間 12/1 0:30 は UTC では 11/30 だが、12 月として数える
    assert pnl.month_key(datetime(2026, 11, 30, 15, 30)) == "2026-12"
    assert pnl.month_key(datetime(2026, 11, 30, 14, 59)) == "2026-11"


@pytest.mark.parametrize("month", ["2026-13", "2026", "abc", "2026-00"])
def test_parse_month_rejects_invalid(month):
    with pytest.raises(ValueError):
        pnl.parse_month(month)


def test_naive_datetime_is_treated_as_jst():
    assert pnl.to_utc_naive(datetime(2026, 12, 1, 9, 0)) == datetime(2026, 12, 1, 0, 0)
    aware = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    assert pnl.to_utc_naive(aware) == datetime(2026, 12, 1, 9, 0)


# --- 売却 ---------------------------------------------------------------------


def test_full_sale_records_price_and_realized_loss(store, db):
    result = bss.sell_stock(
        "7203",
        "loss",
        sale_price=950,
        executed_at=datetime(2026, 12, 10, 10, 30),
        fees=300,
        session_factory=db,
    )
    assert "error" not in result, result
    assert result["realized_pnl"] == -5300.0

    (sale,) = _sales(db)
    assert (sale.code, sale.quantity, sale.sell_type) == ("7203.T", 100, "loss")
    assert sale.sale_price == Decimal("950.00")
    assert sale.cost_basis == Decimal("1000.00")
    assert sale.fees == Decimal("300.00")
    assert sale.realized_pnl == Decimal("-5300.00")
    assert sale.executed_at == datetime(2026, 12, 10, 1, 30)  # UTC

    row = store["df"].set_index("code").loc["7203.T"]
    assert row["quantity"] == 0
    assert row["status"] == StockStatus.SOLD_LOSS
    assert row["sale_price"] == 950.0
    assert row["sale_quantity"] == 100
    assert row["sale_date"] == "2026-12-10 10:30"
    assert row["realized_pnl"] == -5300.0
    assert row["profit_loss"] == -5300.0
    assert row["profit_loss_percent"] == "-5.30%"


def test_partial_sale_keeps_holding(store, db):
    result = bss.sell_stock(
        "9434", "profit", sale_price=250, quantity=20, session_factory=db
    )
    assert result["remaining"] == 30
    assert result["realized_pnl"] == 1000.0

    row = store["df"].set_index("code").loc["9434.T"]
    assert row["quantity"] == 30
    assert row["status"] == StockStatus.HOLDING
    assert len(_sales(db)) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sale_price": None},
        {"sale_price": 0},
        {"sale_price": 950, "quantity": 101},
        {"sale_price": 950, "quantity": 0},
        {"sale_price": 950, "fees": -1},
    ],
)
def test_invalid_sale_changes_nothing(store, db, kwargs):
    before = store["df"].copy()
    result = bss.sell_stock("7203", "loss", session_factory=db, **kwargs)
    assert "error" in result
    assert _sales(db) == []
    assert store["saves"] == 0
    pd.testing.assert_frame_equal(store["df"], before)


def test_invalid_sell_type(store, db):
    assert "error" in bss.sell_stock("7203", "other", sale_price=1, session_factory=db)


def test_sale_is_not_applied_when_table_is_missing(store):
    """trade_sales が無い (マイグレーション未適用) 場合は一覧も売却前のまま"""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Session = sessionmaker(bind=engine)

    @contextmanager
    def factory():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    result = bss.sell_stock("7203", "loss", sale_price=950, session_factory=factory)
    assert "alembic upgrade head" in result["error"]
    assert store["saves"] == 0
    assert store["df"].set_index("code").loc["7203.T", "quantity"] == 100


def test_csv_is_restored_when_commit_fails(store, db, monkeypatch):
    def fail(self):
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    monkeypatch.setattr(db.Session.class_, "commit", fail)
    result = bss.sell_stock("7203", "loss", sale_price=950, session_factory=db)
    assert "error" in result
    assert store["df"].set_index("code").loc["7203.T", "quantity"] == 100
    assert store["df"].set_index("code").loc["7203.T", "status"] == StockStatus.HOLDING


def test_rebuying_sold_row_clears_previous_sale(store, db):
    bss.sell_stock("7203", "loss", sale_price=950, session_factory=db)
    df = bss.buy(store["df"], "7203.T", 10, 900.0)
    row = df.set_index("code").loc["7203.T"]
    assert row["status"] == StockStatus.HOLDING
    assert row["sale_price"] == "" and row["realized_pnl"] == ""
    assert row["profit_loss"] == "" and row["profit_loss_percent"] == ""


def test_refresh_prices_keeps_realized_pnl_of_sold_rows(store, db):
    bss.sell_stock("7203", "loss", sale_price=950, session_factory=db)
    refreshed = bss.refresh_prices(store["df"]).set_index("code")
    assert refreshed.loc["7203.T", "profit_loss"] == -5000.0
    # 保有中の行は従来どおり現在値で計算する
    assert refreshed.loc["9434.T", "profit_loss"] == (1500.0 - 200.0) * 50


# --- 月次集計 -----------------------------------------------------------------


def _add(session, code, price, when, fees=0, qty=10, cost=1000):
    pnl.record_sale(session, code, qty, price, cost, "profit", when, fees)


def test_monthly_realized_uses_jst_month(db):
    with db() as session:
        _add(session, "7203.T", 1100, datetime(2026, 12, 1, 0, 30), fees=100)  # 12 月
        _add(session, "7203.T", 900, datetime(2026, 12, 31, 23, 59))  # 12 月
        _add(session, "9434.T", 1200, datetime(2026, 12, 15, 9, 0))  # 12 月
        _add(session, "9434.T", 2000, datetime(2026, 11, 30, 23, 59))  # 11 月
        _add(session, "9434.T", 2000, datetime(2027, 1, 1, 0, 0))  # 1 月
        session.commit()

        result = pnl.monthly_realized(session, "2026-12")

    assert result["sales"] == 3
    assert result["realized_pnl"] == Decimal("1900.00")  # 900 + (-1000) + 2000
    assert result["fees"] == Decimal("100.00")
    by_code = {r["code"]: r for r in result["by_code"]}
    assert by_code["7203.T"]["realized_pnl"] == Decimal("-100.00")
    assert by_code["9434.T"]["sales"] == 1


def test_monthly_realized_of_empty_month(db):
    with db() as session:
        result = pnl.monthly_realized(session, "2026-12")
    assert result["realized_pnl"] == Decimal("0.00") and result["by_code"] == []


# --- API ----------------------------------------------------------------------


@pytest.fixture
def client(store, db, monkeypatch):
    real = bss.sell_stock
    monkeypatch.setattr(
        bss, "sell_stock", lambda *a, **k: real(*a, session_factory=db, **k)
    )
    monkeypatch.setattr(analytics, "_session_factory", db)
    app = FastAPI()
    app.include_router(actions.router)
    app.include_router(analytics.router)
    return TestClient(app)


def test_api_sell_records_sale(client):
    res = client.post(
        "/api/actions/sell/7203",
        json={
            "sell_type": "profit",
            "sale_price": 1200,
            "quantity": 100,
            "executed_at": "2026-12-10T10:30",
            "fees": 550,
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["realized_pnl"] == 19450.0

    month = client.get("/api/analytics/realized/monthly", params={"month": "2026-12"})
    assert month.status_code == 200, month.text
    assert month.json()["realized_pnl"] == 19450.0


def test_api_sell_requires_sale_price(client):
    res = client.post("/api/actions/sell/7203", json={"sell_type": "profit"})
    assert res.status_code == 400
    assert "売却単価" in res.json()["detail"]


def test_api_monthly_rejects_invalid_month(client):
    res = client.get("/api/analytics/realized/monthly", params={"month": "2026-13"})
    assert res.status_code == 400


# --- 一覧 ---------------------------------------------------------------------


class _StubGcs:
    use_gcs = True
    CSV = (
        "code,name,quantity,status,purpose,purchase_price,current_price,profit_loss,"
        "profit_loss_percent,sale_price,sale_quantity,sale_date,sale_fees,realized_pnl\n"
        "7203.T,TOYOTA,0,SOLD_LOSS,swing,1000,1500,-5300,-5.30%,950,100,2026-12-10 10:30,300,-5300\n"
        "9434.T,SOFTBANK,5,HOLDING,long,100,110,50,10%,,,,,\n"
    )

    def get_file_content(self, path):
        return self.CSV.encode("utf-8") if path == "my_stock.csv" else None

    def list_files(self, prefix):
        return []


def test_chart_list_shows_sale_of_sold_rows(monkeypatch):
    monkeypatch.setattr(charts, "gcs", _StubGcs())
    listed = {item["code"]: item for item in asyncio.run(charts.list_charts())}

    sold = listed["7203"]
    assert sold["profit_loss"] == -5300.0
    assert sold["sale_price"] == 950.0
    assert sold["sale_quantity"] == 100.0
    assert sold["sale_date"] == "2026-12-10 10:30"
    assert sold["realized_pnl"] == -5300.0

    held = listed["9434"]
    assert held["sale_price"] is None and held["realized_pnl"] is None


def test_same_execution_id_is_not_counted_twice(store, db):
    first = bss.sell_stock(
        "9434", "profit", sale_price=250, quantity=10, execution_id="E-1", session_factory=db
    )
    assert "error" not in first
    second = bss.sell_stock(
        "9434", "profit", sale_price=250, quantity=10, execution_id="E-1", session_factory=db
    )
    assert "記録済み" in second["error"]
    assert len(_sales(db)) == 1
    assert store["df"].set_index("code").loc["9434.T", "quantity"] == 40


def test_sales_without_execution_id_are_all_recorded(store, db):
    bss.sell_stock("9434", "profit", sale_price=250, quantity=10, session_factory=db)
    bss.sell_stock("9434", "profit", sale_price=250, quantity=10, execution_id=" ", session_factory=db)
    assert len(_sales(db)) == 2


def test_monthly_total_matches_sum_of_sales(store, db):
    bss.sell_stock("9434", "profit", sale_price=250, quantity=10, fees=30,
                   executed_at=datetime(2026, 12, 5), session_factory=db)
    bss.sell_stock("7203", "loss", sale_price=990, quantity=40, fees=55,
                   executed_at=datetime(2026, 12, 6), session_factory=db)
    with db() as session:
        month = pnl.monthly_realized(session, "2026-12")
    assert month["realized_pnl"] == sum(s.realized_pnl for s in _sales(db))
    # 一部売却は売った株数分の原価だけを使う: (250-200)*10-30 + (990-1000)*40-55
    assert month["realized_pnl"] == Decimal("15.00")


def test_realized_pnl_is_reproducible_from_stored_values(db):
    with db() as session:
        sale = pnl.record_sale(
            session, "7203.T", 3, 1000.006, 999.994, "profit", datetime(2026, 12, 1), 0.004
        )
        # 保存値 1000.01 / 999.99 / 0.00 から (1000.01 - 999.99) × 3 - 0 = 0.06
        assert (sale.sale_price, sale.cost_basis, sale.fees) == (
            Decimal("1000.01"), Decimal("999.99"), Decimal("0.00")
        )
        assert sale.realized_pnl == Decimal("0.06")
