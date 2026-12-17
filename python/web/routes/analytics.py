"""
Analytics API Router

ポートフォリオ分析APIのエンドポイント定義
総資産額と評価損益のサマリーを提供
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder

from python.trading import pnl, risk_guard
from python.utils.logger import get_logger
from python.web.schemas import AnalyticsSummaryResponse
from python.web.services.analytics import analytics_service

logger = get_logger("analytics_router", category="web")

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


@router.get("/summary", response_model=AnalyticsSummaryResponse)
async def get_analytics_summary(
    portfolio_name: str = Query(
        default="my_stock", description="分析対象のポートフォリオ名"
    )
) -> AnalyticsSummaryResponse:
    """
    ポートフォリオ分析サマリーを取得

    総資産額（現在の評価額合計）と評価損益を計算して返却

    Args:
        portfolio_name: 分析対象のポートフォリオ名（デフォルト: "my_stock"）

    Returns:
        AnalyticsSummaryResponse: 分析結果
            - portfolio_name: ポートフォリオ名
            - total_assets: 総資産額
            - total_investment: 総投資額
            - unrealized_pnl: 評価損益
            - unrealized_pnl_percent: 評価損益率（パーセント）
            - last_updated: 最終更新日時
    """
    try:
        logger.info(f"GET /api/analytics/summary: portfolio_name={portfolio_name}")
        result = analytics_service.calculate_total_performance(portfolio_name)
        logger.info(f"分析結果: {result.model_dump()}")
        return result
    except Exception as e:
        logger.error(f"分析エラー: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"分析処理でエラーが発生しました: {e}"
        )


def _session_factory():
    # DB 接続はリクエスト時に初めて作る (テストでは差し替える)
    from python.db.database import get_db_session

    return get_db_session()


@router.get("/realized/monthly")
async def get_monthly_realized(
    month: Optional[str] = Query(
        default=None, description="日本時間の月 (YYYY-MM)。省略すると今月"
    )
) -> dict:
    """日本時間の月初〜翌月初直前に約定した売却の実現損益 (合計と銘柄別)。"""
    month = month or pnl.current_month()
    try:
        pnl.parse_month(month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        with _session_factory() as session:
            return jsonable_encoder(pnl.monthly_realized(session, month))
    except Exception as e:
        logger.error(f"月次実現損益の集計エラー: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="月次実現損益を集計できませんでした"
        )


@router.get("/trading-halt")
async def get_trading_halt() -> dict:
    """月中損失による新規取引の停止状態。確認できないときは停止中として返す。"""
    try:
        with _session_factory() as session:
            return jsonable_encoder(risk_guard.halt_status(session))
    except Exception as e:
        logger.error(f"停止状態の取得エラー: {e}", exc_info=True)
        return {
            "new_trades_allowed": False,
            "halts": [],
            "error": "停止状態を確認できません",
        }
