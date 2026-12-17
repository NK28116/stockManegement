"""月中損失停止 (第5版 独立リスク管理 / 停止)

- 日本時間の当月の累積実現損益が一度でも 0 円未満になったら停止を DB に保存する
- 停止中・停止状態を確認できないときは新規の購入を断る (売却は止めない)
- 同月中は解除できず、回復・再起動・月替わりでも自動では解除しない
- 解除は翌月以降に本人の承認 ID を記録して行う
"""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from python.db.models import Base, TradeSale, TradingHalt
from python.trading import buy_and_sell_stock as bss
from python.trading import pnl, risk_guard
from python.trading.stock_status import StockStatus
from python.web.routes import actions, analytics

COLUMNS = ["code", "name", "quantity", "purchase_price", "purchase_date", "purpose", "status"]


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(bss, "get_price", lambda code: 1500.0)
    monkeypatch.setattr(bss, "get_name", lambda code: f"NAME-{code}")
    monkeypatch.setattr(
        "python.utils.alert.send_alert", lambda msg, level="INFO", **k: sent.append((level, msg))
    )
    return sent


def _factory(url):
    engine = create_engine(url, connect_args={"check_same_thread": False})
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

    return factory


@pytest.fixture
def db(tmp_path):
    # ファイルの SQLite にして、別の接続 (再起動後) からも同じ停止状態を読めるか確かめる
    return _factory(f"sqlite:///{tmp_path / 'halt.db'}")


@pytest.fixture
def store(monkeypatch, alerts):
    data = {
        "df": pd.DataFrame(
            [
                ["7203.T", "TOYOTA", 100, 1000.0, "2026-11-01", "swing", StockStatus.HOLDING],
                ["9434.T", "SOFTBANK", 100, 200.0, "2026-11-01", "long", StockStatus.HOLDING],
            ],
            columns=COLUMNS,
        )
    }
    monkeypatch.setattr(bss, "load_codes", lambda path: data["df"].copy())
    monkeypatch.setattr(bss, "save_codes", lambda df, path: data.update(df=df.copy()))
    return data


def _sell(db, code, price, when, qty=10, sell_type="loss"):
    return bss.sell_stock(
        code, sell_type, sale_price=price, quantity=qty, executed_at=when, session_factory=db
    )


def _halts(db):
    with db() as session:
        return session.scalars(select(TradingHalt).order_by(TradingHalt.month)).all()


def _allowed(db):
    try:
        risk_guard.assert_new_trade_allowed(db)
        return True
    except risk_guard.TradingHalted:
        return False


# --- 停止の判定 ---------------------------------------------------------------


def test_first_realized_loss_of_month_halts_and_alerts(store, db, alerts):
    result = _sell(db, "7203", 990, datetime(2026, 12, 3, 10, 0))  # -100
    assert result["halted"] and "2026-12" in result["halted"]

    (halt,) = _halts(db)
    assert halt.month == "2026-12"
    assert halt.cumulative_pnl == Decimal("-100.00")
    assert halt.released_at is None
    assert ("CRITICAL", halt.reason) in alerts
    assert not _allowed(db)


def test_no_halt_while_cumulative_stays_non_negative(store, db):
    _sell(db, "9434", 250, datetime(2026, 12, 3), sell_type="profit")  # +500
    _sell(db, "7203", 960, datetime(2026, 12, 4))  # -400 → 累積 +100
    assert _halts(db) == []
    assert _allowed(db)


def test_recovery_in_same_month_does_not_release(store, db):
    _sell(db, "7203", 990, datetime(2026, 12, 3))  # -100
    _sell(db, "9434", 250, datetime(2026, 12, 4), sell_type="profit")  # +500 → 累積 +400
    assert len(_halts(db)) == 1
    assert not _allowed(db)


def test_backdated_loss_is_judged_in_execution_order(store, db):
    """後から月初の損失を入力しても、約定順にたどって一度でも負なら停止する"""
    _sell(db, "9434", 250, datetime(2026, 12, 10), sell_type="profit")  # +500
    assert _halts(db) == []
    _sell(db, "7203", 980, datetime(2026, 12, 2))  # 12/2 時点で -200
    (halt,) = _halts(db)
    assert halt.cumulative_pnl == Decimal("-200.00")


def test_month_boundary_is_jst(store, db):
    # 日本時間 11/30 23:59 の損失は 11 月、12/1 0:00 の利益は 12 月
    _sell(db, "7203", 990, datetime(2026, 11, 30, 23, 59))
    _sell(db, "9434", 250, datetime(2026, 12, 1, 0, 0), sell_type="profit")
    assert [h.month for h in _halts(db)] == ["2026-11"]


def test_one_halt_per_month(store, db):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    result = _sell(db, "7203", 980, datetime(2026, 12, 4))
    assert result["halted"] is None
    assert len(_halts(db)) == 1


def test_halt_survives_restart(store, db, tmp_path):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    restarted = _factory(f"sqlite:///{tmp_path / 'halt.db'}")
    assert not _allowed(restarted)


def test_new_month_does_not_release_previous_halt(store, db):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    _sell(db, "9434", 250, datetime(2027, 1, 5), sell_type="profit")  # 1 月は黒字
    assert [h.month for h in _halts(db)] == ["2026-12"]
    assert not _allowed(db)


# --- 解除 ---------------------------------------------------------------------


def _halt_id(db):
    return _halts(db)[0].id


def test_release_is_refused_in_same_month(store, db):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    with db() as session, pytest.raises(ValueError, match="同月中"):
        risk_guard.release_halt(
            session, _halt_id(db), "APR-1", "owner", now=datetime(2026, 12, 31, 23, 59)
        )


@pytest.mark.parametrize("approval_id,approved_by", [("", "owner"), ("APR-1", " "), (None, "owner")])
def test_release_requires_approval(store, db, approval_id, approved_by):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    with db() as session, pytest.raises(ValueError, match="承認"):
        risk_guard.release_halt(
            session, _halt_id(db), approval_id, approved_by, now=datetime(2027, 1, 5)
        )


def test_release_next_month_with_approval(store, db):
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    halt_id = _halt_id(db)
    with db() as session:
        halt = risk_guard.release_halt(
            session, halt_id, "APR-1", "owner", now=datetime(2027, 1, 1, 0, 0)
        )
        session.commit()
        assert halt.release_approval_id == "APR-1"
    assert _allowed(db)

    with db() as session, pytest.raises(ValueError, match="解除済み"):
        risk_guard.release_halt(session, halt_id, "APR-2", "owner", now=datetime(2027, 1, 2))


def test_other_unreleased_halt_still_blocks(store, db):
    _sell(db, "7203", 990, datetime(2026, 11, 3))
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    with db() as session:
        nov = session.scalar(select(TradingHalt).where(TradingHalt.month == "2026-11"))
        risk_guard.release_halt(session, nov.id, "APR-1", "owner", now=datetime(2027, 1, 5))
        session.commit()
    assert not _allowed(db)


def test_unknown_state_is_treated_as_halted():
    """停止状態を読めない (テーブルが無い・DB 障害) ときは購入を断る"""
    empty = sessionmaker(bind=create_engine("sqlite://"))

    @contextmanager
    def factory():
        session = empty()
        try:
            yield session
        finally:
            session.close()

    with pytest.raises(risk_guard.TradingHalted, match="確認できない"):
        risk_guard.assert_new_trade_allowed(factory)


# --- API ----------------------------------------------------------------------


@pytest.fixture
def client(store, db, monkeypatch):
    real = bss.sell_stock
    monkeypatch.setattr(bss, "sell_stock", lambda *a, **k: real(*a, session_factory=db, **k))
    monkeypatch.setattr(actions, "_halt_session_factory", db)
    monkeypatch.setattr(analytics, "_session_factory", db)
    app = FastAPI()
    app.include_router(actions.router)
    app.include_router(analytics.router)
    return TestClient(app)


def _halt_via_api(client):
    res = client.post(
        "/api/actions/sell/7203",
        json={"sell_type": "loss", "sale_price": 990, "quantity": 10, "executed_at": "2026-12-03T10:00"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["halted"]


def test_api_halt_blocks_new_buy_but_not_sell_or_watch(client, store):
    _halt_via_api(client)

    res = client.post("/api/actions/buy/9984", json={"quantity": 10, "price": 100})
    assert res.status_code == 409
    assert "停止" in res.json()["detail"]
    assert "9984.T" not in list(store["df"]["code"])

    # 監視・次回購入の登録はリスクを増やさないので受け付ける
    res = client.post("/api/actions/buy/9984", json={"quantity": 0, "status": StockStatus.WATCHING})
    assert res.status_code == 200, res.text

    # 売却 (リスクの縮小) は止めない
    res = client.post("/api/actions/sell/9434", json={"sell_type": "profit", "sale_price": 250})
    assert res.status_code == 200, res.text


def test_api_halt_blocks_purchase_in_cart(client):
    _halt_via_api(client)
    res = client.post(
        "/api/actions/commit", json={"registrations": [{"code": "9984", "quantity": 10, "price": 100}]}
    )
    assert res.status_code == 409


def test_api_halt_status(client):
    assert client.get("/api/analytics/trading-halt").json()["new_trades_allowed"] is True
    _halt_via_api(client)
    body = client.get("/api/analytics/trading-halt").json()
    assert body["new_trades_allowed"] is False
    assert body["halts"][0]["month"] == "2026-12"
    assert body["halts"][0]["cumulative_pnl"] == -100.0


def test_api_halt_status_unknown_is_not_allowed(client, monkeypatch):
    @contextmanager
    def broken():
        raise RuntimeError("db down")
        yield

    monkeypatch.setattr(analytics, "_session_factory", broken)
    body = client.get("/api/analytics/trading-halt").json()
    assert body["new_trades_allowed"] is False


def test_pnl_month_helpers_used_by_guard():
    # 停止判定が使う月の範囲が日本時間であること (12 月 = UTC 11/30 15:00〜12/31 15:00)
    assert pnl.month_range_utc("2026-12") == (datetime(2026, 11, 30, 15), datetime(2026, 12, 31, 15))


def test_exactly_zero_does_not_halt_but_one_yen_below_does(store, db):
    _sell(db, "9434", 250, datetime(2026, 12, 3), sell_type="profit")  # +500
    _sell(db, "7203", 950, datetime(2026, 12, 4))  # -500 → 累積 0 円
    assert _halts(db) == []
    bss.sell_stock(
        "7203", "loss", sale_price=999.99, quantity=1,
        executed_at=datetime(2026, 12, 5), session_factory=db,
    )  # -0.01 → 累積 -0.01 円
    (halt,) = _halts(db)
    assert halt.cumulative_pnl == Decimal("-0.01")


def test_profit_then_loss_then_recovery_keeps_halt(store, db):
    _sell(db, "9434", 250, datetime(2026, 12, 3), sell_type="profit")  # +500
    _sell(db, "7203", 940, datetime(2026, 12, 4))  # -600 → 累積 -100
    _sell(db, "9434", 260, datetime(2026, 12, 5), sell_type="profit")  # +600 → 累積 +500
    (halt,) = _halts(db)
    assert halt.cumulative_pnl == Decimal("-100.00")
    assert not _allowed(db)


def test_approval_id_cannot_be_reused(store, db):
    _sell(db, "7203", 990, datetime(2026, 11, 3))
    _sell(db, "7203", 990, datetime(2026, 12, 3))
    with db() as session:
        nov, dec = session.scalars(select(TradingHalt).order_by(TradingHalt.month)).all()
        risk_guard.release_halt(session, nov.id, "APR-1", "owner", now=datetime(2027, 1, 5))
        with pytest.raises(ValueError, match="使用済み"):
            risk_guard.release_halt(session, dec.id, "APR-1", "owner", now=datetime(2027, 1, 5))


@pytest.mark.parametrize(
    "path,method,body",
    [
        ("/api/actions/stock/7203", "put", {"quantity": 200}),  # 株数を増やす
        ("/api/actions/stocks", "put", {"updates": [{"code": "7203", "quantity": 200}]}),
        ("/api/actions/commit", "post", {"updates": [{"code": "7203", "quantity": 200}]}),
    ],
)
def test_api_halt_blocks_edits_that_add_holding(client, store, path, method, body):
    _halt_via_api(client)  # 7203 を 10 株売って停止 (残り 90 株)
    res = getattr(client, method)(path, json=body)
    assert res.status_code == 409, res.text
    assert store["df"].set_index("code").loc["7203.T", "quantity"] == 90


def test_api_halt_blocks_watching_row_changed_to_holding(client, store):
    store["df"].loc[len(store["df"])] = ["9984.T", "SBG", 10, 100.0, "2026-11-01", "", StockStatus.WATCHING]
    _halt_via_api(client)
    res = client.put("/api/actions/stock/9984", json={"status": StockStatus.HOLDING})
    assert res.status_code == 409, res.text


def test_api_halt_allows_edits_that_do_not_add_holding(client, store):
    _halt_via_api(client)
    res = client.put("/api/actions/stock/7203", json={"quantity": 50, "purpose": "long"})
    assert res.status_code == 200, res.text
    res = client.put("/api/actions/stock/7203", json={"purchase_price": 1010})
    assert res.status_code == 200, res.text
