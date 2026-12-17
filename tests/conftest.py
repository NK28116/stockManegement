"""テスト全体の共通設定。

認証は APP_ENV が未設定だと本番扱いとなり、APP_PASSWORD_HASH /
AUTH_SECRET_KEY 未設定で起動が失敗する (フェイルクローズ / PRIDEV-521)。
テストは開発環境として動かすため、テストモジュールの import より前に
APP_ENV を設定する。
"""

import os

os.environ.setdefault("APP_ENV", "test")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_trading_halt(monkeypatch):
    """購入 API の停止確認を、停止のない空の SQLite へ向ける。

    既定のままだと本番用の PostgreSQL へ接続しようとし、確認できないため購入が
    すべて 409 になる (不明なら拒否)。停止のテストはこの差し替えを上書きする。
    """
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from python.db.models import TradingHalt
    from python.web.routes import actions

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    TradingHalt.__table__.create(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(actions, "_halt_session_factory", factory)
