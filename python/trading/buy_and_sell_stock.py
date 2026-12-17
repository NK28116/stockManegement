#!/usr/bin/env python3
import argparse
import io
import os
import re
from datetime import datetime

import pandas as pd
from psycopg2 import Error as PgError

from python.config import config
from python.db.database import get_db_connection
from python.trading.stock_status import (
    LEGACY_STATUS_LABELS,
    StockStatus,
    normalize,
    status_keys,
)
from python.utils.gcs_client import gcs

try:
    import yfinance as yf
except Exception:
    yf = None

__all__ = [
    "load_codes",
    "save_codes",
    "get_price",
    "buy",
    "normalize_code",
    "code_key",
    "find_rows",
    "update_stock",
    "PLANNED_STATUSES",
    "register_planned",
    "sell",
    "refresh_prices",
    "get_name",
    "fix_names",
    "pre_buy",
    "main",
]


def load_codes(path: str) -> pd.DataFrame:
    df = None
    if gcs.use_gcs:
        try:
            content = gcs.get_file_content("my_stock.csv")
            if content:
                df = pd.read_csv(io.BytesIO(content))
                print("Loaded my_stock.csv from GCS")
        except Exception as e:
            print(f"Failed to load from GCS: {e}")

    if df is None:
        if not os.path.exists(path):
            raise FileNotFoundError(f"ファイルがありません: {path}")
        df = pd.read_csv(path)
    expected = [
        "code",
        "name",
        "quantity",
        "purchase_price",
        "purchase_date",
        "purpose",  # sectorをpurposeに置き換え
        "status",
    ]
    # 余分な列は残しつつ、最低限の列がなければ補完
    for col in expected:
        if col not in df.columns:
            if col in [
                "name",
                "purpose",
                "purchase_date",
                "status",
                "code",
            ]:  # sectorをpurposeに置き換え
                df[col] = ""
            elif col == "quantity":
                df[col] = 0
            elif col == "purchase_price":
                df[col] = 0.0
    # 型整形
    # 既存の'sector'カラムを'purpose'にリネーム、または削除
    if "sector" in df.columns:
        if "purpose" not in df.columns:
            df = df.rename(columns={"sector": "purpose"})
            print("CSVヘッダー: 'sector' を 'purpose' にリネームしました。")
        else:
            # 'purpose'が既に存在する場合は'sector'を削除
            df = df.drop(columns=["sector"])
            print(
                "CSVヘッダー: 'sector' カラムを削除しました（'purpose'が既に存在するため）。"
            )

    df["quantity"] = (
        pd.to_numeric(df["quantity"], errors="coerce").fillna(0).astype(int)
    )
    df["purchase_price"] = pd.to_numeric(df["purchase_price"], errors="coerce").fillna(
        0.0
    )
    return df


def save_codes(df: pd.DataFrame, path: str):
    if gcs.use_gcs:
        # GCS の my_stock.csv が正。書き込みに失敗したときにローカルへ保存して成功扱いにすると、
        # 画面には「登録しました」と出るのに一覧へ反映されない (Render のコンテナ内に残るだけ)。
        # 失敗は呼び出し元へ伝える
        csv_str = df.to_csv(index=False, encoding="utf-8")
        blob = gcs.bucket.blob("my_stock.csv")
        blob.upload_from_string(csv_str, content_type="text/csv")
        print("更新完了 (GCS): my_stock.csv")
        return

    df.to_csv(path, index=False, encoding="utf-8")
    print(f"更新完了: {os.path.relpath(path, os.path.dirname(__file__))}")


def get_price(code: str) -> float:
    if yf is None:
        return 0.0
    try:
        t = yf.Ticker(code)
        hist = t.history(period="1d")
        if not hist.empty:
            return float(hist["Close"].iloc[-1])
    except Exception:
        pass
    return 0.0


# 東証の銘柄コード (数字 4 桁、または 2024 年以降の英字入り 4 桁。例: 7203 / 285A)
_TSE_CODE = re.compile(r"^[0-9][0-9A-Z]{3}$")

# 保有せずに一覧へ載せるステータス (画面の「次回のスイングで購入」「監視中」)
PLANNED_STATUSES = (StockStatus.NEXT_BUY, StockStatus.WATCHING)


def code_key(code: str) -> str:
    """表記ゆれを除いた比較用のキー (7203 / 7203.T / 7203_T → 7203)。

    画面 (チャート一覧) は接尾辞なしの 7203、保存データは 7203.T を使うため、
    行を探すときはこのキーで比較する。
    """
    code = str(code).strip().upper()
    for suffix in (".T", "_T"):
        if code.endswith(suffix):
            code = code[: -len(suffix)]
    return code.replace(".", "")


def find_rows(df: pd.DataFrame, code: str) -> pd.Index:
    """銘柄コードに一致する行の index (表記ゆれを許容する)。"""
    if df.empty or "code" not in df.columns:
        return df.index[:0]
    key = code_key(code)
    return df.index[df["code"].astype(str).map(code_key) == key]


def normalize_code(code: str) -> str:
    """画面で入力された銘柄コードを保存形式にそろえる (7203 → 7203.T)。

    保存データと株価の取得 (yfinance) は「7203.T」の形を使う。
    すでに市場の接尾辞が付いているコード (例: 7203.T、AAPL) はそのまま返す。
    """
    code = str(code).strip().upper()
    if _TSE_CODE.match(code):
        return f"{code}.T"
    return code


# 保有していないことがはっきりしているステータス。
# 空欄や解釈できない値の行は、保有中として扱う (誤って記録をリセットしない)
_NOT_HELD_STATUSES = (
    *PLANNED_STATUSES,
    StockStatus.SOLD_PROFIT,
    StockStatus.SOLD_LOSS,
    StockStatus.EXCLUDED,
)


def _is_not_held_row(df: pd.DataFrame, i) -> bool:
    if "status" not in df.columns:
        return False
    return normalize(df.at[i, "status"], df.at[i, "quantity"]) in _NOT_HELD_STATUSES


def buy(df: pd.DataFrame, code: str, qty: int, price: float | None) -> pd.DataFrame:
    today = datetime.now().strftime("%Y-%m-%d")
    idx = find_rows(df, code)
    if len(idx) > 0:
        # 古い表記 (7203 など) の行も、保存形式 (7203.T) へそろえる
        df.loc[idx, "code"] = code
    if not price:
        # 単価が分からない (None / 0) ときは現在値で記録する
        price = get_price(code)
    if len(idx) == 0:
        # 新規行
        df.loc[len(df)] = {
            "code": code,
            "name": get_name(code),
            "quantity": qty,
            "purchase_price": float(price) if price else 0.0,
            "purchase_date": today,
            "purpose": "",  # sectorをpurposeに置き換え
        }
        if "status" in df.columns:
            df.loc[len(df) - 1, "status"] = StockStatus.HOLDING
    elif qty > 0 and _is_not_held_row(df, idx[0]):
        # 次回購入・監視中・売却済みなどの行を購入した場合は、新しい購入として記録し直す
        # (予定の株数や登録時の参考価格と合算しない)
        i = idx[0]
        df.at[i, "quantity"] = qty
        df.at[i, "purchase_price"] = round(float(price), 2) if price else 0.0
        df.at[i, "purchase_date"] = today
        if "status" in df.columns:
            df.at[i, "status"] = StockStatus.HOLDING
        # 前回売り切ったときの売却単価・実現損益を新しい購入の行に残さない
        _clear_sale_columns(df, i)
        for col in ("profit_loss", "profit_loss_percent"):
            if col in df.columns:
                _set_cell(df, i, col, "")
    else:
        i = idx[0]
        old_q = int(df.at[i, "quantity"])
        old_p = float(df.at[i, "purchase_price"])
        new_q = old_q + qty
        if new_q <= 0:
            # 全部売却の形になった場合は0で保持
            df.at[i, "quantity"] = 0
            df = df.drop(idx).reset_index(drop=True)  # 保有数が0になったら行を削除
        else:
            # 加重平均は購入時（qty > 0）のみ計算
            if qty > 0 and price and old_q > 0:
                new_p = (old_q * old_p + qty * float(price)) / new_q
            elif qty > 0 and price and old_q == 0:
                new_p = float(price)
            else:
                new_p = old_p
            df.at[i, "quantity"] = new_q
            df.at[i, "purchase_price"] = round(new_p, 2)
            if "status" in df.columns:
                df.at[i, "status"] = StockStatus.HOLDING
        # 購入日は初回のまま残す（必要なら更新: df.at[i,"purchase_date"]=today）
    action = "買い" if qty > 0 else "売り"
    sign = "+" if qty > 0 else ""
    message = f"{action}: {code} {sign}{qty}株 @¥{price if price else 'N/A'}"
    print(message)
    from python.utils.alert import send_alert

    send_alert(message, level="INFO")
    return df


def add_transaction(
    code: str, trade_type: str, quantity: int, price: float, trade_date: str
):
    """
    取引履歴をtransactionsテーブルに追加する
    """
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        # stocksテーブルに銘柄が存在しない場合は追加
        cur.execute(
            "INSERT INTO stocks (code, name, purpose) VALUES (%s, %s, %s) ON CONFLICT (code) DO NOTHING",
            (code, get_name(code), ""),
        )  # purposeは空で追加

        cur.execute(
            """
            INSERT INTO transactions (code, trade_type, quantity, price, trade_date)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (code, trade_type, quantity, price, trade_date),
        )
        conn.commit()
        print(
            f"取引履歴を追加しました: {trade_type} {code} {quantity}株 @¥{price} on {trade_date}"
        )
    except PgError as e:
        print(f"❌ 取引履歴追加エラー: {e}")
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()


# 売却したときに一覧の行へ残す列 (売り切った行の表示用。集計は trade_sales テーブルが正)
SALE_COLUMNS = ("sale_price", "sale_quantity", "sale_date", "sale_fees", "realized_pnl")


def _set_cell(df: pd.DataFrame, i, col: str, value) -> None:
    # CSV から読んだ空の列は float 型になり、文字列を入れると型の警告が出るため object にそろえる
    if col not in df.columns:
        df[col] = ""
    df[col] = df[col].astype(object)
    df.at[i, col] = value


def _clear_sale_columns(df: pd.DataFrame, i) -> None:
    for col in SALE_COLUMNS:
        if col in df.columns:
            _set_cell(df, i, col, "")


def sell_stock(
    code: str,
    sell_type: str,
    sale_price: float | None = None,
    quantity: int | None = None,
    executed_at: datetime | None = None,
    fees: float = 0,
    execution_id: str | None = None,
    session_factory=None,
) -> dict:
    """売却を記録し、一覧の行を更新する (画面の Sell から呼ばれる)。

    売却単価・株数・約定日時・手数料を trade_sales テーブルへ残し、実現損益を計算する。
    DB へ残せなかった売却は月次の実現損益から漏れるため、そのときは一覧も変更せずエラーを返す。

    Args:
        quantity: 売却株数。省略すると保有株数をすべて売却する。
        executed_at: 約定日時。タイムゾーンなしは日本時間とみなす。省略すると現在時刻。
        fees: 手数料などの直接費 (円)。
        execution_id: 証券会社の約定番号 (任意)。同じ番号は二重に記録しない。
        session_factory: DB セッションのコンテキストマネージャ (テスト用)。
    """
    from python.trading import pnl, risk_guard

    if sell_type not in pnl.SELL_TYPES:
        return {"error": "Invalid sell_type specified. Must be 'profit' or 'loss'."}
    if sale_price is None:
        return {"error": "売却単価を入力してください。"}

    path = config.codes_path
    try:
        df = load_codes(path)
    except FileNotFoundError:
        return {"error": f"File not found: {path}"}

    idx = find_rows(df, code)
    if len(idx) == 0:
        return {"error": f"Stock code {code} not found."}

    i = idx[0]
    held = int(df.at[i, "quantity"])
    if held <= 0:
        return {"error": f"No quantity to sell for {code}."}
    if quantity is None:
        quantity = held
    if not 0 < quantity <= held:
        return {"error": f"売却株数は 1〜{held} の範囲で指定してください。"}

    cost_basis = float(df.at[i, "purchase_price"])
    executed_at = executed_at or datetime.now().astimezone()
    original = df.copy()

    if session_factory is None:
        from python.db.database import get_db_session as session_factory

    from sqlalchemy.exc import SQLAlchemyError

    csv_saved = False
    try:
        with session_factory() as session:
            sale = pnl.record_sale(
                session,
                code=df.at[i, "code"],
                quantity=quantity,
                sale_price=sale_price,
                cost_basis=cost_basis,
                sell_type=sell_type,
                executed_at=executed_at,
                fees=fees,
                execution_id=execution_id,
            )
            realized = float(sale.realized_pnl)
            # 売却と同じトランザクションで月中損失停止を判定し、停止状態を保存する
            halt = risk_guard.evaluate_month(session, pnl.month_key(sale.executed_at))
            halt_reason = halt.reason if halt else None
            remaining = held - quantity
            df.at[i, "quantity"] = remaining
            if remaining == 0:
                status = (
                    StockStatus.SOLD_PROFIT
                    if sell_type == "profit"
                    else StockStatus.SOLD_LOSS
                )
                cost = cost_basis * quantity
                _set_cell(df, i, "status", status)
                _set_cell(df, i, "sale_price", float(sale.sale_price))
                _set_cell(df, i, "sale_quantity", quantity)
                _set_cell(df, i, "sale_date", pnl.format_jst(sale.executed_at))
                _set_cell(df, i, "sale_fees", float(sale.fees))
                _set_cell(df, i, "realized_pnl", realized)
                _set_cell(df, i, "profit_loss", realized)
                _set_cell(
                    df,
                    i,
                    "profit_loss_percent",
                    f"{realized / cost * 100:+.2f}%" if cost > 0 else "0.00%",
                )
            else:
                status = StockStatus.HOLDING
                _set_cell(df, i, "status", status)
            save_codes(df, path)
            csv_saved = True
            session.commit()
    except ValueError as e:
        return {"error": str(e)}
    except SQLAlchemyError as e:
        if csv_saved:
            # DB に残せなかったので、一覧も売却前に戻す
            save_codes(original, path)
        print(f"❌ 売却の記録を DB に保存できませんでした: {e}")
        return {
            "error": "売却の記録を保存できませんでした (DB)。"
            "trade_sales テーブルが無い場合は alembic upgrade head を実行してください。"
        }

    message = (
        f"Sold: {code} ({quantity} shares @ {float(sale_price):,.2f}) "
        f"- Status: {status} - Realized P/L: {realized:+,.0f}"
    )
    print(message)
    if halt_reason:
        from python.utils.alert import send_alert

        print(f"⛔ {halt_reason}")
        send_alert(halt_reason, level="CRITICAL")
    return {
        "message": message,
        "realized_pnl": realized,
        "remaining": remaining,
        "halted": halt_reason,
    }


def delete_stock(code: str) -> dict:
    """
    Delete a stock from the portfolio CSV entirely.
    This removes the row from the CSV file (dashboard).
    """
    path = config.codes_path
    try:
        df = load_codes(path)
    except FileNotFoundError:
        return {"error": f"File not found: {path}"}

    # 表記ゆれで重複している行 (7203 と 7203.T など) もまとめて削除する
    idx = find_rows(df, code)
    if len(idx) == 0:
        return {"error": f"Stock code {code} not found."}

    name = df.at[idx[0], "name"] if "name" in df.columns else code
    df = df.drop(idx).reset_index(drop=True)
    save_codes(df, path)

    message = f"Deleted from dashboard: {code} ({name})"
    print(message)
    return {"message": message}


def sell(
    df: pd.DataFrame, code: str, qty: int, profit_loss_status: str | None = None
) -> pd.DataFrame:
    idx = df.index[df["code"] == code]
    if len(idx) == 0:
        print(f"エラー: {code} はmy_stock.csvに存在しません")
        return df
    i = idx[0]
    cur_q = int(df.at[i, "quantity"])
    if qty > cur_q:
        print(f"エラー: 売却数量が保有数を超えています (保有 {cur_q}株)")
        return df
    new_q = cur_q - qty
    df.at[i, "quantity"] = new_q
    if new_q == 0:
        # 直後に行を落とすため status の書き込みは保持しない
        # 平均取得単価はそのまま保持（必要なら0にする: df.at[i,"purchase_price"]=0.0）
        df = df.drop(idx).reset_index(drop=True)  # 保有数が0になったら行を削除
    else:
        if "status" in df.columns:
            df.at[i, "status"] = StockStatus.HOLDING
    message = f"売り: {code} -{qty}株（残 {new_q}株）"
    print(message)
    from python.utils.alert import send_alert

    send_alert(message, level="INFO")
    return df


# 価格更新用: yfinanceで現在値と損益を更新
def refresh_prices(df: pd.DataFrame, target_code: str | None = None) -> pd.DataFrame:
    if not {"purchase_price", "quantity"}.issubset(df.columns):
        return df
    from datetime import datetime

    updated = df.copy()
    now_str = datetime.now().strftime("%Y-%m-%d")

    # 有効なステータス。python/trading/stock_status.py を単一の正とし、
    # 移行前の旧ラベルも許容する (許容しないと未移行データの行が削除される)
    valid_statuses = (
        status_keys()
        + list(LEGACY_STATUS_LABELS)
        + ["売却（利益確定）", "売却（損切り）"]
    )

    rows_to_keep = []
    for i, row in updated.iterrows():
        code = str(row.get("code", "")).strip()
        if not code:
            continue
        if target_code and code != target_code:
            rows_to_keep.append(row)  # ターゲット外の銘柄はそのまま残す
            continue

        qty = int(row.get("quantity", 0) or 0)
        status = str(row.get("status", "")).strip()

        # quantityが0で、かつ売却済み / 除外 / 次回購入 / 監視中ではない場合は削除対象
        # (次回購入・監視中は株数を決めずに登録できる)
        normalized_status = normalize(status, qty)
        if qty == 0 and normalized_status not in (
            StockStatus.SOLD_PROFIT,
            StockStatus.SOLD_LOSS,
            StockStatus.EXCLUDED,
            *PLANNED_STATUSES,
        ):
            print(
                f"銘柄 {code} は保有数が0で、かつ有効な売却みステータスではないため削除します。"
            )
            continue  # この行はrows_to_keepに追加しない

        # statusが有効なリストに含まれていない場合も削除対象
        if status and status not in valid_statuses:
            print(f"銘柄 {code} のステータス '{status}' は無効なため削除します。")
            continue  # この行はrows_to_keepに追加しない

        cur = get_price(code)
        if "current_price" in updated.columns:
            row["current_price"] = round(cur, 2)

        pp = float(row.get("purchase_price", 0.0) or 0.0)
        if normalized_status in (StockStatus.SOLD_PROFIT, StockStatus.SOLD_LOSS):
            # 売り切った行は株数が 0 のため現在値から損益を出すと 0 になる。
            # 売却時に記録した実現損益を表示し続ける (Issue #51)
            if "last_updated" in updated.columns:
                row["last_updated"] = now_str
            rows_to_keep.append(row)
            continue
        if "profit_loss" in updated.columns:
            row["profit_loss"] = round((cur - pp) * qty, 2)
        if "profit_loss_percent" in updated.columns:
            row["profit_loss_percent"] = (
                f"{((cur-pp)/pp*100):+.2f}%" if pp > 0 else "0.00%"
            )
        if "last_updated" in updated.columns:
            row["last_updated"] = now_str

        rows_to_keep.append(row)

    updated = pd.DataFrame(rows_to_keep)
    return updated


# 追加
def register_planned(
    df: pd.DataFrame,
    code: str,
    status: str,
    qty: int = 0,
    price: float | None = None,
    purpose: str | None = None,
) -> pd.DataFrame:
    """保有せずに一覧へ載せる (「次回のスイングで購入」「監視中」)。

    Args:
        qty: 予定の株数。監視だけなら 0 でよい。
        price: 参考価格。省略すると現在値を記録する。

    Raises:
        ValueError: ステータスが対象外、または保有中の銘柄を指定した場合。
    """
    if status not in PLANNED_STATUSES:
        raise ValueError(f"ステータス {status} は登録できません")
    if qty < 0:
        raise ValueError("株数は 0 以上で指定してください")

    today = datetime.now().strftime("%Y-%m-%d")
    if not price:
        price = get_price(code)
    price = round(float(price), 2) if price else 0.0

    idx = find_rows(df, code)
    if len(idx) == 0:
        df.loc[len(df)] = {
            "code": code,
            "name": get_name(code),
            "quantity": qty,
            "purchase_price": price,
            "purchase_date": today,
            "purpose": purpose or "",
            "status": status,
        }
    else:
        i = idx[0]
        if not _is_not_held_row(df, i):
            # 1 銘柄 1 行で管理しているため、保有中の行を予定の行で上書きしない
            raise ValueError(f"{code} は保有中です")
        df.at[i, "code"] = code
        df.at[i, "quantity"] = qty
        df.at[i, "purchase_price"] = price
        df.at[i, "purchase_date"] = today
        df.at[i, "status"] = status
        if purpose:
            df.at[i, "purpose"] = purpose

    label = "次回のスイングで購入" if status == StockStatus.NEXT_BUY else "監視中"
    message = f"{label}: {code} {qty}株 @¥{price if price else 'N/A'}"
    print(message)
    from python.utils.alert import send_alert

    send_alert(message, level="INFO")
    return df


_HOLDING_STATUSES_NEED_QUANTITY = (
    StockStatus.HOLDING,
    StockStatus.SELL_PLANNED_PROFIT,
    StockStatus.SELL_PLANNED_LOSS,
)


def update_stock(df: pd.DataFrame, code: str, changes: dict) -> pd.DataFrame:
    """登録済みの銘柄の内容 (株数・取得単価・購入日・ステータス・目的) を書き換える。

    Args:
        changes: 変更する項目だけを入れた dict。
            quantity / purchase_price / purchase_date / status / purpose

    Raises:
        KeyError: 銘柄が見つからない。
        ValueError: 値が不正。
    """
    idx = find_rows(df, code)
    if len(idx) == 0:
        raise KeyError(code)
    i = idx[0]

    if "quantity" in changes:
        qty = int(changes["quantity"])
        if qty < 0:
            raise ValueError("株数は 0 以上で指定してください")
        df.at[i, "quantity"] = qty
    if "purchase_price" in changes:
        price = float(changes["purchase_price"])
        if price < 0:
            raise ValueError("取得単価は 0 以上で指定してください")
        df.at[i, "purchase_price"] = round(price, 2)
    if "purchase_date" in changes:
        try:
            date = datetime.strptime(str(changes["purchase_date"]), "%Y-%m-%d")
        except ValueError:
            raise ValueError("購入日は YYYY-MM-DD の形式で指定してください")
        df.at[i, "purchase_date"] = date.strftime("%Y-%m-%d")
    if "status" in changes:
        status = str(changes["status"])
        if status not in status_keys():
            raise ValueError(f"ステータス {status} は指定できません")
        df.at[i, "status"] = status
    if "purpose" in changes:
        df.at[i, "purpose"] = changes["purpose"] or ""

    status = normalize(df.at[i, "status"], df.at[i, "quantity"])
    if status in _HOLDING_STATUSES_NEED_QUANTITY and int(df.at[i, "quantity"]) <= 0:
        raise ValueError("保有中・売却予定の銘柄は株数を 1 以上にしてください")
    return df


def get_name(code: str) -> str:
    if yf is None:
        return code
    try:
        t = yf.Ticker(code)
        info = {}
        try:
            info = t.get_info()  # yfinance>=0.2
        except Exception:
            info = getattr(t, "info", {}) or {}
        name = info.get("shortName") or info.get("longName") or info.get("symbol")
        return str(name) if name else code
    except Exception:
        return code


# 追加: 既存レコードのnameを補完
def fix_names(df: pd.DataFrame) -> pd.DataFrame:
    updated = df.copy()
    for i, row in updated.iterrows():
        code = str(row.get("code", "")).strip()
        name = str(row.get("name", "")).strip()
        if not code:
            continue
        if (not name) or (name == code):
            updated.at[i, "name"] = get_name(code)
    return updated


def pre_buy(df: pd.DataFrame, code: str, qty: int, price: float | None) -> pd.DataFrame:
    today = datetime.now().strftime("%Y-%m-%d")
    idx = df.index[df["code"] == code]
    qty = 1
    if price is None:
        price = get_price(code)
    if len(idx) == 0:
        # 新規行
        df.loc[len(df)] = {
            "code": code,
            "name": get_name(code),
            "quantity": qty,
            "purchase_price": float(price) if price else 0.0,
            "purchase_date": today,
            "purpose": "",  # sectorをpurposeに置き換え
            "status": "監視中",
        }
    else:
        i = idx[0]
        if df.at[i, "status"] == "監視中":
            # 既存の監視中があれば更新
            df.at[i, "quantity"] = qty
            df.at[i, "purchase_price"] = float(price) if price else 0.0
            df.at[i, "purchase_date"] = today
        else:
            # 既存の保有株とは別に新規行として追加
            df.loc[len(df)] = {
                "code": code,
                "name": df.at[i, "name"],
                "quantity": qty,
                "purchase_price": float(price) if price else 0.0,
                "purchase_date": today,
                "purpose": df.at[i, "purpose"],  # sectorをpurposeに置き換え
                "status": "監視中",
            }
    message = f"監視中: {code} ({qty}株あたり) @¥{price if price else 'N/A'}"
    print(message)
    from python.utils.alert import send_alert

    send_alert(message, level="INFO")
    return df


def main():
    parser = argparse.ArgumentParser(description="my_stock.csvの売買操作ツール")
    sub = parser.add_subparsers(dest="action", required=True)

    p_buy = sub.add_parser("buy")
    p_buy.add_argument("code")
    p_buy.add_argument("quantity", type=int)
    p_buy.add_argument("--price", type=float, default=None)
    p_buy.add_argument(
        "--purpose", type=str, default=None, help="present / middle / long / swing"
    )

    # 監視中用のパーサーを追加
    p_prebuy = sub.add_parser("prebuy")
    p_prebuy.add_argument("code")
    # quantityはpre_buy関数内で固定されるため、コマンドライン引数からは削除
    p_prebuy.add_argument("--price", type=float, default=None)
    p_prebuy.add_argument(
        "--purpose", type=str, default=None, help="present / middle / long / swing"
    )

    # --watch と --get は排他的な引数
    status_group = p_prebuy.add_mutually_exclusive_group()
    status_group.add_argument(
        "--watch", action="store_true", help="ステータスを '監視中' に設定"
    )
    status_group.add_argument(
        "--get", action="store_true", help="ステータスを '次回のスイングで購入' に設定"
    )
    # --status 引数は --watch / --get と同時に指定できないようにする
    status_group.add_argument(
        "--status",
        type=str,
        choices=[
            "監視中",
            "保有中",
            "次回のスイングで購入",
            "売却（利益確定）",
            "売却（損切り）",
            "除外",
        ],
        help="ステータスを直接指定",
    )

    p_sell = sub.add_parser("sell")
    p_sell.add_argument("code")
    p_sell.add_argument("quantity", type=int)
    p_sell.add_argument(
        "--profit_loss_status",
        type=str,
        default=None,
        help="売却（利益確定） / 売却（損切り）",
    )

    p_refresh = sub.add_parser("refresh")
    p_refresh.add_argument("code", nargs="?", help="特定銘柄のみ更新（省略時は全銘柄）")

    sub.add_parser("csv-check")

    p_csv_edit = sub.add_parser("csv-edit")
    p_csv_edit.add_argument("code")
    p_csv_edit.add_argument(
        "--status",
        type=str,
        choices=[
            "監視中",
            "保有中",
            "次回のスイングで購入",
            "売却（利益確定）",
            "売却（損切り）",
            "除外",
        ],
        help="ステータスを選択",
    )
    p_csv_edit.add_argument(
        "--purpose",
        type=str,
        choices=["present", "middle", "long", "swing"],
        help="目的を選択",
    )

    p_add_transaction = sub.add_parser("add_transaction", help="過去の取引履歴を追加")
    p_add_transaction.add_argument("code", help="銘柄コード")
    p_add_transaction.add_argument(
        "trade_type", choices=["buy", "sell"], help="取引タイプ (buy または sell)"
    )
    p_add_transaction.add_argument("quantity", type=int, help="数量")
    p_add_transaction.add_argument("price", type=float, help="取引価格")
    p_add_transaction.add_argument("trade_date", help="取引日 (YYYY-MM-DD)")

    args = parser.parse_args()

    df = load_codes(config.codes_path)

    if args.action == "buy":
        from python.trading.risk_guard import TradingHalted, assert_new_trade_allowed

        try:
            assert_new_trade_allowed()
        except TradingHalted as e:
            print(f"⛔ {e}")
            return
        df = buy(df, args.code, args.quantity, getattr(args, "price", None))
        if args.purpose and args.code in df["code"].values:
            df.loc[df["code"] == args.code, "purpose"] = args.purpose
    elif args.action == "prebuy":
        # pre_buy関数はquantityを固定で1として扱うため、args.quantityは不要
        # statusの決定ロジック
        prebuy_status = "監視中"  # デフォルト
        if args.watch:
            prebuy_status = "監視中"
        elif args.get:
            prebuy_status = "次回のスイングで購入"
        elif args.status:  # --watch, --get が指定されていない場合のみ --status を考慮
            prebuy_status = args.status

        df = pre_buy(
            df, args.code, 1, getattr(args, "price", None)
        )  # quantityを1に固定
        if args.purpose and args.code in df["code"].values:
            df.loc[df["code"] == args.code, "purpose"] = args.purpose
        if args.code in df["code"].values:  # statusは常に設定される
            df.loc[df["code"] == args.code, "status"] = prebuy_status
    elif args.action == "sell":
        df = sell(
            df, args.code, args.quantity, getattr(args, "profit_loss_status", None)
        )
    elif args.action == "refresh":
        df = refresh_prices(df, getattr(args, "code", None))
    elif args.action == "fixnames":
        df = fix_names(df)
    elif args.action == "csv-check":
        print(
            f"CSVファイル '{config.codes_path}' の形式チェックが完了しました。問題ありません。"
        )
        return  # CSVチェックは保存不要なのでここで終了
    elif args.action == "csv-edit":
        idx = df.index[df["code"] == args.code]
        if len(idx) > 0:
            i = idx[0]  # ここにiの定義を追加
            if args.status:
                df.at[i, "status"] = args.status
                print(f"ステータス更新: {args.code} -> {args.status}")
            if args.purpose:
                df.at[i, "purpose"] = args.purpose
                print(f"目的更新: {args.code} -> {args.purpose}")
            if not args.status and not args.purpose:
                current_status = df.at[i, "status"] if "status" in df.columns else "N/A"
                current_purpose = (
                    df.at[i, "purpose"] if "purpose" in df.columns else "N/A"
                )

                print(f"銘柄: {args.code}")
                print(f"現在のステータス: {current_status}")
                print(f"現在の目的: {current_purpose}")

                status_choices = [
                    "監視中",
                    "保有中",
                    "次回のスイングで購入",
                    "売却（利益確定）",
                    "売却（損切り）",
                    "除外",
                ]
                purpose_choices = ["present", "middle", "long", "swing"]

                print("\n変更する項目を選択してください:")
                print("1. ステータス")
                print("2. 目的")
                print("3. 両方")
                print("0. キャンセル")

                choice = input("選択: ")

                if choice == "1" or choice == "3":
                    print("\n変更先のステータスを選んでください:")
                    for j, s in enumerate(status_choices, 1):
                        print(f"{j}. {s}")
                    status_choice = input("選択: ")
                    try:
                        selected_status = status_choices[int(status_choice) - 1]
                        df.at[i, "status"] = selected_status
                        print(f"ステータス更新: {args.code} -> {selected_status}")
                    except (ValueError, IndexError):
                        print("無効な選択です。ステータスは更新されませんでした。")

                if choice == "2" or choice == "3":
                    print("\n変更先の目的を選んでください:")
                    for j, p in enumerate(purpose_choices, 1):
                        print(f"{j}. {p}")
                    purpose_choice = input("選択: ")
                    try:
                        selected_purpose = purpose_choices[int(purpose_choice) - 1]
                        df.at[i, "purpose"] = selected_purpose
                        print(f"目的更新: {args.code} -> {selected_purpose}")
                    except (ValueError, IndexError):
                        print("無効な選択です。目的は更新されませんでした。")

                if choice == "0":
                    print("変更をキャンセルしました。")
                elif choice not in ["1", "2", "3"]:
                    print("無効な選択です。")
        else:
            print(f"エラー: {args.code} はmy_stock.csvに存在しません")
    elif args.action == "add_transaction":
        add_transaction(
            args.code, args.trade_type, args.quantity, args.price, args.trade_date
        )
        return  # DBへの追加はCSV保存不要なのでここで終了

    save_codes(df, config.codes_path)


if __name__ == "__main__":
    main()
