# python/web/routes/actions.py

import asyncio
import logging
import os
from datetime import datetime, timedelta
from typing import List, Optional

import pandas as pd
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from python.trading import buy_and_sell_stock, risk_guard
from python.trading.stock_status import StockStatus
from python.web import constants
from python.web.services import chart_jobs as chart_jobs_module
from python.web.services.chart_jobs import chart_jobs

router = APIRouter(prefix="/api/actions", tags=["actions"])
logger = logging.getLogger(__name__)

# 市場データ更新ロジックのインポート
try:
    from python import watch
except ImportError:
    watch = None

try:
    from python.watch import analyze
except ImportError:
    analyze = None

# チャート一括再生成モジュール
try:
    from python.visualization import generate_all_charts
except ImportError:
    generate_all_charts = None


# 停止状態を読む DB セッション (テストでは差し替える。None なら本番の DB)
_halt_session_factory = None


def _ensure_new_buy_allowed() -> None:
    """月中損失で停止中 (または停止状態を確認できない) なら新規の購入を 409 で断る。"""
    try:
        risk_guard.assert_new_trade_allowed(_halt_session_factory)
    except risk_guard.TradingHalted as e:
        raise HTTPException(status_code=409, detail=str(e))


def _held_quantity(df, code) -> int:
    idx = buy_and_sell_stock.find_rows(df, code)
    if len(idx) == 0 or buy_and_sell_stock._is_not_held_row(df, idx[0]):
        return 0
    return int(df.at[idx[0], "quantity"])


def _adds_holding(df, code: str, changes: dict) -> bool:
    """編集で保有株数が増える (監視中などを保有中に変える、株数を増やす) か。

    値が不正な変更は False を返し、ふだんの検証 (update_stock) にエラーを任せる。
    """
    try:
        after = buy_and_sell_stock.update_stock(df.copy(), code, changes)
    except (KeyError, ValueError):
        return False
    return _held_quantity(after, code) > _held_quantity(df, code)


class SellRequest(BaseModel):
    sell_type: str  # 'profit' or 'loss'
    # 1 株あたりの約定単価。実現損益の計算に使うため必須 (Issue #51)
    sale_price: Optional[float] = None
    # 売却株数。省略すると保有株数をすべて売却する
    quantity: Optional[int] = None
    # 約定日時。タイムゾーンなしは日本時間とみなす。省略すると現在時刻
    executed_at: Optional[datetime] = None
    # 手数料などの直接費 (円)
    fees: float = 0
    # 証券会社の約定番号 (任意)。同じ番号の売却は二重に記録しない
    execution_id: Optional[str] = None


class BuyRequest(BaseModel):
    quantity: int
    # 1 株あたりの価格。省略 (または 0) なら現在値で記録する
    price: Optional[float] = None
    purpose: Optional[str] = None
    # 登録区分。HOLDING (購入) / NEXT_BUY (次回のスイングで購入) / WATCHING (監視中)
    status: Optional[str] = None


def _row_payload(df, code: str) -> Optional[dict]:
    """保存した行を、画面 (チャート一覧の 1 行) と同じ形で返す。"""
    idx = buy_and_sell_stock.find_rows(df, code)
    if len(idx) == 0:
        return None
    row = df.loc[idx[0]]

    def _text(key):
        value = row.get(key, "")
        return "" if pd.isna(value) else str(value)

    return {
        "code": buy_and_sell_stock.code_key(code),
        "name": _text("name") or code,
        "status": _text("status"),
        "quantity": _text("quantity"),
        "purchase_price": float(row.get("purchase_price") or 0),
        "purchase_date": _text("purchase_date"),
        "purpose": _text("purpose"),
    }


_REGISTRABLE_STATUSES = tuple(choice["key"] for choice in constants.register_choices())


@router.post("/buy/{code}")
async def buy_stock(code: str, buy_request: BuyRequest):
    """
    銘柄を一覧へ登録するAPIエンドポイント。

    status が HOLDING (省略時) なら購入として記録し、NEXT_BUY / WATCHING なら
    保有せずに一覧へ載せる。
    """
    code = buy_and_sell_stock.normalize_code(code)
    status = buy_request.status or StockStatus.HOLDING
    if status not in _REGISTRABLE_STATUSES:
        raise HTTPException(
            status_code=400, detail=f"登録できないステータスです: {status}"
        )
    if status == StockStatus.HOLDING and buy_request.quantity <= 0:
        raise HTTPException(
            status_code=400, detail="購入する株数は 1 以上で指定してください"
        )
    if buy_request.quantity < 0:
        raise HTTPException(status_code=400, detail="株数は 0 以上で指定してください")
    if status == StockStatus.HOLDING:
        _ensure_new_buy_allowed()

    try:
        # 既存のCSVファイルを読み込む
        df = buy_and_sell_stock.load_codes(buy_and_sell_stock.config.codes_path)

        if status == StockStatus.HOLDING:
            updated_df = buy_and_sell_stock.buy(
                df, code, buy_request.quantity, buy_request.price
            )
        else:
            try:
                updated_df = buy_and_sell_stock.register_planned(
                    df,
                    code,
                    status,
                    buy_request.quantity,
                    buy_request.price,
                    buy_request.purpose,
                )
            except ValueError as e:
                raise HTTPException(status_code=409, detail=str(e))

        # purposeが指定されていれば更新
        if buy_request.purpose and code in updated_df["code"].values:
            updated_df.loc[updated_df["code"] == code, "purpose"] = buy_request.purpose

        # 更新されたデータフレームをCSVファイルに保存
        buy_and_sell_stock.save_codes(updated_df, buy_and_sell_stock.config.codes_path)

        return {
            "status": "success",
            "code": code,
            "registered_status": status,
            "message": f"Successfully registered {code} as {status}.",
            "item": _row_payload(updated_df, code),
        }
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Portfolio file not found.")
    except Exception as e:
        logger.error(f"Error buying stock {code}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sell/{code}")
async def sell_stock(code: str, sell_request: SellRequest):
    try:
        result = buy_and_sell_stock.sell_stock(
            code,
            sell_type=sell_request.sell_type,
            sale_price=sell_request.sale_price,
            quantity=sell_request.quantity,
            executed_at=sell_request.executed_at,
            fees=sell_request.fees,
            execution_id=sell_request.execution_id,
        )
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        return {
            "status": "success",
            "message": result.get("message", f"Stock {code} sold."),
            "realized_pnl": result.get("realized_pnl"),
            "remaining": result.get("remaining"),
            "halted": result.get("halted"),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error selling stock {code}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/stock/{code}")
async def delete_stock(code: str):
    """
    銘柄をダッシュボード（CSV）から完全に削除するエンドポイント。
    """
    try:
        result = buy_and_sell_stock.delete_stock(code)
        if "error" in result:
            raise HTTPException(status_code=404, detail=result["error"])
        return {
            "status": "success",
            "message": result.get("message", f"Stock {code} deleted."),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting stock {code}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class UpdateStockRequest(BaseModel):
    """保有銘柄の更新。変更する項目だけを送る。"""

    quantity: Optional[int] = None
    purchase_price: Optional[float] = None
    purchase_date: Optional[str] = None
    status: Optional[str] = None
    purpose: Optional[str] = None


def _validate_purpose(changes: dict) -> None:
    if "purpose" in changes and changes["purpose"] not in (
        "",
        None,
        *constants.purpose_keys(),
    ):
        raise ValueError(f"目的 {changes['purpose']} は指定できません")


@router.put("/stock/{code}")
async def update_stock(code: str, request: UpdateStockRequest):
    """
    登録済みの銘柄の内容 (株数・取得単価・購入日・ステータス・目的) を更新するエンドポイント。
    """
    changes = request.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="変更する項目がありません")

    try:
        df = buy_and_sell_stock.load_codes(buy_and_sell_stock.config.codes_path)
        try:
            _validate_purpose(changes)
            if _adds_holding(df, code, changes):
                _ensure_new_buy_allowed()
            updated_df = buy_and_sell_stock.update_stock(df, code, changes)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Stock code {code} not found.")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        buy_and_sell_stock.save_codes(updated_df, buy_and_sell_stock.config.codes_path)
        return {
            "status": "success",
            "message": f"Updated {code}.",
            "item": _row_payload(updated_df, code),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating stock {code}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class StockUpdateItem(UpdateStockRequest):
    code: str


class BulkUpdateRequest(BaseModel):
    updates: List[StockUpdateItem]


@router.put("/stocks")
async def update_stocks(request: BulkUpdateRequest):
    """
    画面で保存した複数銘柄の変更を、まとめて反映するエンドポイント
    (ダッシュボードの「Update Stock All Data (N)」)。

    すべての変更を検証してから 1 回だけ保存する。1 件でも不正な変更があれば、
    どれも保存せずに 400 を返す (一部だけ反映された状態にしない)。
    """
    if not request.updates:
        raise HTTPException(status_code=400, detail="変更がありません")

    try:
        df = buy_and_sell_stock.load_codes(buy_and_sell_stock.config.codes_path)
        errors = []
        for update in request.updates:
            changes = update.model_dump(exclude_unset=True, exclude={"code"})
            try:
                if not changes:
                    raise ValueError("変更する項目がありません")
                _validate_purpose(changes)
                if _adds_holding(df, update.code, changes):
                    _ensure_new_buy_allowed()
                df = buy_and_sell_stock.update_stock(df, update.code, changes)
            except KeyError:
                errors.append({"code": update.code, "detail": "銘柄が見つかりません"})
            except ValueError as e:
                errors.append({"code": update.code, "detail": str(e)})
        if errors:
            summary = " / ".join(f"{e['code']}: {e['detail']}" for e in errors)
            raise HTTPException(
                status_code=400,
                detail=f"保存しませんでした ({len(errors)} 件の不正な変更): {summary}",
            )

        buy_and_sell_stock.save_codes(df, buy_and_sell_stock.config.codes_path)
        return {
            "status": "success",
            "message": f"Updated {len(request.updates)} stocks.",
            "items": [_row_payload(df, u.code) for u in request.updates],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating stocks: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class RegistrationItem(BuyRequest):
    """カートに入れた新規登録 1 件"""

    code: str


class CommitRequest(BaseModel):
    registrations: List[RegistrationItem] = []
    updates: List[StockUpdateItem] = []


def _apply_registration(df, item: RegistrationItem):
    """登録 1 件を DataFrame に反映する。不正なら ValueError。"""
    code = buy_and_sell_stock.normalize_code(item.code)
    status = item.status or StockStatus.HOLDING
    if status not in _REGISTRABLE_STATUSES:
        raise ValueError(f"登録できないステータスです: {status}")
    if status == StockStatus.HOLDING and item.quantity <= 0:
        raise ValueError("購入する株数は 1 以上で指定してください")
    if item.quantity < 0:
        raise ValueError("株数は 0 以上で指定してください")
    _validate_purpose({"purpose": item.purpose} if item.purpose else {})

    if status == StockStatus.HOLDING:
        df = buy_and_sell_stock.buy(df, code, item.quantity, item.price)
    else:
        df = buy_and_sell_stock.register_planned(
            df, code, status, item.quantity, item.price, item.purpose
        )
    if item.purpose:
        df.loc[buy_and_sell_stock.find_rows(df, code), "purpose"] = item.purpose
    return df, code


def _analyze_after_charts(codes: List[str]) -> None:
    """新しい銘柄のチャートを作り終えたら、その銘柄のシグナルを更新する。"""
    if analyze is None:
        return
    # Check Signals の分析が実行中なら、その状態表示は変えない
    already_analyzing = _state.is_analyzing
    _state.is_analyzing = True
    try:
        analyze.main(codes)
    finally:
        if not already_analyzing:
            _state.is_analyzing = False


@router.post("/commit")
async def commit_changes(request: CommitRequest, background_tasks: BackgroundTasks):
    """
    カートの新規登録と、編集パネルで保存した変更をまとめて反映するエンドポイント
    (ダッシュボードの「Update Stock All Data (N)」)。

    - すべて検証してから 1 回だけ保存する。1 件でも不正なら、どれも保存しない
    - 保存後、新しく登録した銘柄のチャートをバックグラウンドで作り、作り終えたらシグナルを更新する
    """
    if not request.registrations and not request.updates:
        raise HTTPException(status_code=400, detail="反映する変更がありません")
    if any(
        (item.status or StockStatus.HOLDING) == StockStatus.HOLDING
        for item in request.registrations
    ):
        _ensure_new_buy_allowed()

    try:
        df = buy_and_sell_stock.load_codes(buy_and_sell_stock.config.codes_path)
        errors = []
        registered = []
        for item in request.registrations:
            try:
                df, code = _apply_registration(df, item)
                registered.append(code)
            except ValueError as e:
                errors.append({"code": item.code, "detail": str(e)})
        for update in request.updates:
            changes = update.model_dump(exclude_unset=True, exclude={"code"})
            try:
                if not changes:
                    raise ValueError("変更する項目がありません")
                _validate_purpose(changes)
                if _adds_holding(df, update.code, changes):
                    _ensure_new_buy_allowed()
                df = buy_and_sell_stock.update_stock(df, update.code, changes)
            except KeyError:
                errors.append({"code": update.code, "detail": "銘柄が見つかりません"})
            except ValueError as e:
                errors.append({"code": update.code, "detail": str(e)})
        if errors:
            summary = " / ".join(f"{e['code']}: {e['detail']}" for e in errors)
            raise HTTPException(
                status_code=400,
                detail=f"保存しませんでした ({len(errors)} 件の不正な変更): {summary}",
            )

        buy_and_sell_stock.save_codes(df, buy_and_sell_stock.config.codes_path)

        generating = []
        if registered and chart_jobs_module.is_enabled():
            generating = chart_jobs.enqueue(registered)
            background_tasks.add_task(chart_jobs.run, _analyze_after_charts)

        codes = registered + [u.code for u in request.updates]
        return {
            "status": "success",
            "message": f"Registered {len(registered)}, updated {len(request.updates)}.",
            "items": [_row_payload(df, code) for code in codes],
            "generating_charts": generating,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error committing changes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class ActionState:
    last_update_time: Optional[datetime] = None
    is_updating: bool = False
    is_analyzing: bool = False


_state = ActionState()
_UPDATE_COOLDOWN = timedelta(hours=1)


async def _run_market_update():
    """
    バックグラウンドで実行される市場データ更新処理

    ダッシュボードの「Update Market Data」ボタンから呼ばれる。以下のステップを順に実行する。
      1) watch.main(): intraday 株価取得 + DB 保存 (従来通り)
      2) refresh_prices(): ポートフォリオCSVの current_price / profit_loss /
         profit_loss_percent / last_updated を最新の株価で書き換える
      3) generate_all_charts.main(): Plots (MACD/BB) と ChartImg (Signals) の
         PNG 画像を全銘柄ぶん再生成する → これをやらないと横軸の日付が古いまま
    """
    try:
        logger.info("Starting market data update task...")

        loop = asyncio.get_running_loop()

        # --- Step 1: intraday データ取得 (watch.main) ---
        if watch is None:
            logger.warning(
                "python.watch module is not available; skipping intraday fetch."
            )
        else:
            try:
                await loop.run_in_executor(None, watch.main)
                logger.info("Step 1/3: watch.main() completed.")
            except Exception as watch_err:
                # watch.main() が失敗しても、後続のCSV/チャート更新は試す
                logger.error(
                    f"Step 1/3: watch.main() failed: {watch_err}", exc_info=True
                )

        # --- Step 2: ポートフォリオCSVの価格フィールドを最新値に更新 ---
        try:
            path = buy_and_sell_stock.config.codes_path
            df = buy_and_sell_stock.load_codes(path)

            # refresh_prices は code ごとに yfinance から現在値を取得し、
            # current_price / profit_loss / profit_loss_percent / last_updated を上書きする
            df = await loop.run_in_executor(
                None, buy_and_sell_stock.refresh_prices, df, None
            )

            # last_updated は refresh_prices 側では日付のみ ("%Y-%m-%d") が入るため、
            # 従来通り時刻付き表記に再設定して画面と整合させる
            update_time_str = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
            if "last_updated" in df.columns:
                df["last_updated"] = update_time_str

            buy_and_sell_stock.save_codes(df, path)
            logger.info(
                f"Step 2/3: Successfully refreshed prices and last_updated in {path}"
            )
        except Exception as csv_err:
            logger.error(
                f"Step 2/3: Failed to refresh portfolio CSV: {csv_err}",
                exc_info=True,
            )

        # --- Step 3: チャート画像の一括再生成 ---
        # 案B: 重いチャート生成はGCE側のcronワーカーに集約する。
        # Render等のWeb環境では DISABLE_CHART_GENERATION=1 を設定してスキップし、
        # メモリ制約やGCS未連携による「ローカル生成→反映されない」問題を回避する。
        if os.getenv("DISABLE_CHART_GENERATION", "").lower() in ("1", "true", "yes"):
            logger.info(
                "Step 3/3: DISABLE_CHART_GENERATION が設定されているためチャート生成をスキップ "
                "(チャートはGCEワーカーの定期ジョブで生成・GCSへ反映されます)。"
            )
        elif generate_all_charts is None:
            logger.warning(
                "Step 3/3: python.visualization.generate_all_charts is not available; "
                "chart images will NOT be regenerated."
            )
        else:
            try:
                # 日次タスクと同じ 1mo 期間で再生成する
                await loop.run_in_executor(
                    None, lambda: generate_all_charts.main(period="1mo")
                )
                logger.info("Step 3/3: Chart images regenerated successfully.")
            except Exception as chart_err:
                logger.error(
                    f"Step 3/3: Failed to regenerate chart images: {chart_err}",
                    exc_info=True,
                )

        logger.info("Market data update task completed.")

    except Exception as e:
        logger.error(f"Error during market data update: {e}", exc_info=True)
    finally:

        # 成功・失敗に関わらず、必ずフラグを下ろす
        _state.is_updating = False


async def _run_analysis():
    """
    バックグラウンドで実行される分析処理
    """
    try:
        logger.info("Starting analysis task...")

        if analyze is None:
            raise ImportError("python.watch.analyze module could not be imported.")

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, analyze.main)

        logger.info("Analysis task completed successfully.")

    except Exception as e:
        logger.error(f"Error during analysis: {e}", exc_info=True)
    finally:
        _state.is_analyzing = False


@router.post("/update-market-data")
async def trigger_market_update(background_tasks: BackgroundTasks):
    """
    市場データ更新を手動トリガーするエンドポイント
    """
    now = datetime.now()

    # 実行中チェック
    if _state.is_updating:
        raise HTTPException(status_code=409, detail="Update already in progress")

    # クールダウンチェック
    if _state.last_update_time:
        elapsed = now - _state.last_update_time
        if elapsed < _UPDATE_COOLDOWN:
            remaining_minutes = int((_UPDATE_COOLDOWN - elapsed).total_seconds() / 60)
            raise HTTPException(
                status_code=429,
                detail=f"Update limit reached. Please wait {remaining_minutes} minutes.",
            )

    # 状態更新
    _state.is_updating = True
    _state.last_update_time = now

    # バックグラウンドタスクの登録
    background_tasks.add_task(_run_market_update)

    return {
        "status": "accepted",
        "message": "Market data update started in background.",
        "timestamp": now.isoformat(),
    }


@router.post("/analyze-signals")
async def trigger_analysis(background_tasks: BackgroundTasks):
    """
    分析処理を手動トリガーするエンドポイント
    """
    if _state.is_analyzing:
        raise HTTPException(status_code=409, detail="Analysis already in progress")

    _state.is_analyzing = True
    background_tasks.add_task(_run_analysis)

    return {
        "status": "accepted",
        "message": "Analysis started in background.",
        "timestamp": datetime.now().isoformat(),
    }


@router.get("/status")
async def get_action_status():
    """
    現在のアクション実行状態を取得する
    """
    return {
        "is_updating": _state.is_updating,
        "is_analyzing": _state.is_analyzing,
        # 新しく登録した銘柄のチャート作成 (銘柄コードは一覧と同じ 7203 の形)
        "generating_charts": chart_jobs.generating(),
        "chart_failed": chart_jobs.failed(),
        "last_update_time": _state.last_update_time,
        "cooldown_remaining_seconds": (
            max(
                0,
                (
                    _UPDATE_COOLDOWN - (datetime.now() - _state.last_update_time)
                ).total_seconds(),
            )
            if _state.last_update_time
            else 0
        ),
    }
