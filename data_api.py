"""
資料引擎：雲端資料庫（Google Sheets）、報價、配息、財報、本益比河流圖、大盤。
這裡只負責取資料與運算，畫面相關的東西放在 pages.py。
"""

import hashlib
import hmac
import io
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import gspread
import pandas as pd
import requests
import streamlit as st
import yfinance as yf
from fugle_marketdata import RestClient
from google.oauth2.service_account import Credentials

from common import (
    ASSET_CATEGORIES,
    COLUMNS_ORDER,
    DEFAULT_PORTFOLIO_ROWS,
    DIV_PAY_LAG_DAYS,
    FUGLE_VOLUME_IN_SHARES,
    HTTP_TIMEOUT,
    MAX_WORKERS,
    UA_HEADER,
    tw_tz,
)

# =============================================================
# API 金鑰：一律從 Streamlit Secrets 讀取，程式碼裡不留任何金鑰。
#
# .streamlit/secrets.toml（或 Streamlit Cloud 的 Settings → Secrets）格式：
#
#   [finmind]
#   token = "你的 FinMind token"
#
#   [fugle]
#   token = "你的 Fugle token"
#
#   [gcp_service_account]        ← 這個區塊要放最後
#   type = "service_account"
#   ...
#
# TOML 的區塊會一直延伸到下一個標頭，所以把小區塊寫在 gcp 後面會被吃掉。
# =============================================================
def _read_secret(section, key="token"):
    try:
        value = st.secrets.get(section, {}).get(key)
    except Exception:
        value = None
    return str(value).strip() if value else ""


FINMIND_TOKEN = _read_secret("finmind")
FUGLE_TOKEN = _read_secret("fugle")

FINMIND_TOKEN_SOURCE = "Secrets" if FINMIND_TOKEN else "未設定"
FUGLE_TOKEN_SOURCE = "Secrets" if FUGLE_TOKEN else "未設定"


def admin_status(username):
    """
    判斷是不是管理員，回傳 (是否為管理員, 說明文字)。
    管理員名單從 Secrets 的 [admin] users 讀取，例如：
        [admin]
        users = ["你的帳號"]
    每次呼叫都即時讀 Secrets，不存成模組常數：
    模組只在網站啟動時執行一次，存成常數的話，之後改 Secrets 都讀不到。
    """
    username = str(username or "").strip()
    try:
        section = st.secrets.get("admin")
        gcp = st.secrets.get("gcp_service_account") or {}
    except Exception as e:
        return False, f"讀取 Secrets 失敗：{e}"

    if section is None:
        # 常見錯誤：少了 [admin] 這行，users 就被併進上一個區塊
        if "users" in gcp:
            return False, (
                "users 被寫進了 [gcp_service_account] 裡。"
                "請在 users 那行上面加一行 [admin]，並把這兩行移到 [gcp_service_account] 之前"
            )
        return False, "Secrets 中沒有 [admin] 區塊"

    users = section.get("users") if hasattr(section, "get") else None
    if users is None:
        return False, "[admin] 區塊裡沒有 users 設定"
    if isinstance(users, str):
        users = [users]
    names = {str(u).strip() for u in users if str(u).strip()}

    if username in names:
        return True, "有"
    lowered = {n.lower() for n in names}
    if username.lower() in lowered:
        return False, f"大小寫不一致：目前登入的帳號是「{username}」，名單裡的寫法不同"
    return False, f"目前登入的帳號「{username}」不在名單中（名單共 {len(names)} 個帳號）"


def is_admin(username):
    return admin_status(username)[0]

def require_tokens():
    """金鑰檢查。同樣要由主程式每次 rerun 呼叫，不能寫在模組層級。"""
    missing = [
        name
        for name, value in (("finmind", FINMIND_TOKEN), ("fugle", FUGLE_TOKEN))
        if not value
    ]
    if not missing:
        return
    st.error(
        "缺少 API 金鑰設定：" + "、".join(f"[{m}]" for m in missing) + "\n\n"
        "請到 Streamlit Cloud 的 Settings → Secrets 補上，格式為：\n\n"
        "```toml\n[finmind]\ntoken = \"...\"\n\n[fugle]\ntoken = \"...\"\n```"
    )
    st.stop()

client = RestClient(api_key=FUGLE_TOKEN)

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"

# ===================== 雲端資料庫 =====================
def init_connection():
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_dict = st.secrets["gcp_service_account"].to_dict()
    if "private_key" in creds_dict:
        pk = creds_dict["private_key"].replace("\\n", "\n").replace('"', "")
        creds_dict["private_key"] = pk
    creds = Credentials.from_service_account_info(creds_dict, scopes=scope)
    return gspread.authorize(creds)


def ensure_worksheet(spreadsheet, title, header, rows="1000", cols="4"):
    """取得工作表，不存在就建立並寫入表頭。回傳 (worksheet, 是否為本次新建)。"""
    try:
        return spreadsheet.worksheet(title), False
    except Exception:
        ws = spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)
        ws.append_row(header)
        return ws, True


@st.cache_resource(show_spinner=False)
def init_workbook():
    """
    開啟試算表並取得各工作表，整個流程只做一次。
    這段原本寫在模組層級，Streamlit 每次 rerun 都會重跑，等於每點一下就打
    Google API 四次；Sheets 的讀取上限是每分鐘 60 次／使用者，很容易觸發 429。
    """
    conn = init_connection()
    sh = conn.open("streamlit_db")

    # 不再自動建立預設帳號（原本是 admin / 8888，任何人都猜得到）
    users, _ = ensure_worksheet(
        sh, "users", ["username", "password"], rows="500", cols="2"
    )

    portfolios, _ = ensure_worksheet(sh, "portfolios", ["username", "data_json"], cols="2")
    watchlist, _ = ensure_worksheet(sh, "watchlist", ["username", "codes"], cols="2")
    return sh, users, portfolios, watchlist


try:
    sh, user_sheet, portfolio_sheet, watchlist_sheet = init_workbook()
except Exception as e:
    msg = str(e)
    st.error(f"雲端資料庫連線失敗：{msg}")
    if "429" in msg or "Quota exceeded" in msg:
        st.info(
            "這是 Google Sheets 的每分鐘讀取上限（60 次／使用者）。"
            "請等約一分鐘後重新整理頁面即可恢復。"
        )
    st.stop()


def find_user_row(worksheet, username):
    """只在第一欄尋找使用者，避免誤中 JSON 欄位的內容。"""
    try:
        return worksheet.find(str(username), in_column=1)
    except Exception:
        return None


@st.cache_data(ttl=300, show_spinner=False)
def get_cloud_users():
    """使用者清單快取 5 分鐘，避免每次 rerun 都打 Google API。"""
    try:
        # numericise_ignore=["all"]：不要把 "0123" 這類密碼轉成數字 123，否則永遠比對不到
        records = user_sheet.get_all_records(numericise_ignore=["all"])
        return {
            str(row["username"]).strip(): str(row["password"]).strip()
            for row in records
        }
    except Exception as e:
        st.error(f"讀取使用者資料失敗：{e}")
        return {}


# ===================== 密碼 =====================
# 試算表裡只存雜湊值，不存密碼本身。格式：pbkdf2_sha256$次數$鹽$雜湊
# 舊帳號存的是明碼，登入成功時會自動換成雜湊，使用者不需要重設密碼。
PWD_SCHEME = "pbkdf2_sha256"
PWD_ITERATIONS = 600_000        # OWASP 建議值


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PWD_ITERATIONS
    )
    return f"{PWD_SCHEME}${PWD_ITERATIONS}${salt}${digest.hex()}"


def is_hashed(stored):
    return str(stored).startswith(PWD_SCHEME + "$")


def verify_password(password, stored):
    stored = str(stored)
    if is_hashed(stored):
        try:
            _, iterations, salt, expected = stored.split("$")
            digest = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
            )
        except ValueError:
            return False
        return hmac.compare_digest(digest.hex(), expected)
    # 舊帳號：明碼比對（compare_digest 避免用回應時間猜密碼）
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


# ===================== 登入次數限制 =====================
# 同一個帳號連續輸錯 LOGIN_MAX_FAILURES 次，就鎖 LOGIN_LOCK_SECONDS 秒。
# 4 位數密碼只有 1 萬種組合，不限制的話用程式幾個小時就猜得到。
# 用 cache_resource 讓所有使用者共用同一份紀錄：換瀏覽器、開新分頁都繞不過去。
# 網站重新啟動時紀錄會清空，這是可接受的。
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 300


@st.cache_resource(show_spinner=False)
def _login_guard():
    return {"lock": threading.Lock(), "fails": {}, "locked_until": {}}


def login_lock_remaining(username):
    """這個帳號還要鎖幾秒；沒被鎖回傳 0。"""
    guard = _login_guard()
    with guard["lock"]:
        until = guard["locked_until"].get(username, 0)
    return max(0, int(until - time.time() + 0.999))


def _record_login_result(username, ok):
    guard = _login_guard()
    now = time.time()
    with guard["lock"]:
        if ok:
            guard["fails"].pop(username, None)
            return
        recent = [t for t in guard["fails"].get(username, []) if now - t < LOGIN_LOCK_SECONDS]
        recent.append(now)
        if len(recent) >= LOGIN_MAX_FAILURES:
            guard["locked_until"][username] = now + LOGIN_LOCK_SECONDS
            guard["fails"].pop(username, None)
        else:
            guard["fails"][username] = recent
        # 防止有人用大量不存在的帳號名稱把紀錄塞爆
        if len(guard["fails"]) > 10_000:
            guard["fails"].clear()
        if len(guard["locked_until"]) > 10_000:
            guard["locked_until"] = {
                k: v for k, v in guard["locked_until"].items() if v > now
            }


def authenticate(username, password):
    """
    帳密正確回傳 True。舊的明碼帳號登入成功時，順便把密碼換成雜湊。
    帳號被鎖住時一律回傳 False，連密碼都不比對，避免鎖住期間還能繼續猜。
    """
    if login_lock_remaining(username) > 0:
        return False

    stored = get_cloud_users().get(username)
    ok = stored is not None and verify_password(password, stored)
    _record_login_result(username, ok)
    if not ok:
        return False

    if not is_hashed(stored):
        try:
            cell = find_user_row(user_sheet, username)
            if cell:
                user_sheet.update(
                    range_name=f"B{cell.row}",
                    values=[[hash_password(password)]],
                    raw=True,
                )
                get_cloud_users.clear()
        except Exception as e:
            # 換雜湊失敗不影響這次登入，下次登入會再試
            print(f"[authenticate] 密碼升級失敗 {username}: {e}")
    return True


def register_user(username, password):
    user_sheet.append_row([username, hash_password(password)])
    get_cloud_users.clear()


def empty_portfolio():
    return pd.DataFrame(
        [{"代碼": "", "名稱": "", "張數": None, "戰略屬性": ""} for _ in range(DEFAULT_PORTFOLIO_ROWS)]
    )


def _repair_code(value):
    """
    修復被轉成數字、開頭 0 被吃掉的代碼。
    台股沒有 1～3 位數的代碼，這種一定是 ETF 掉了 0：
    50 -> 0050、919 -> 00919。4 位數以上無法分辨（6208 可能是 006208），維持原樣。
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none"):
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if text.isdigit():
        if len(text) <= 2:
            return text.zfill(4)
        if len(text) == 3:
            return text.zfill(5)
    return text


def sum_lots_by_code(df):
    """
    同一檔股票分多列輸入時，張數相加，戰略屬性取第一個有填的。
    回傳 (lots_map, cat_map)，dict 的順序即為代碼首次出現的順序。
    """
    lots_map, cat_map = {}, {}
    for _, row in df.iterrows():
        code = clean_code(row["代碼"])
        lots_map[code] = lots_map.get(code, 0.0) + float(row["張數"])
        cat = row.get("戰略屬性")
        has_cat = not pd.isna(cat) and str(cat).strip() != ""
        if has_cat and code not in cat_map:
            cat_map[code] = cat
    return lots_map, cat_map


def load_portfolio_from_cloud(username):
    try:
        cell = find_user_row(portfolio_sheet, username)
        if cell:
            json_data = portfolio_sheet.cell(cell.row, 2).value
            if json_data:
                # dtype 指定為文字，否則 pandas 會把 "0050" 轉成數字 50
                df = pd.read_json(io.StringIO(json_data), dtype={"代碼": str})
                if "代碼" in df.columns:
                    df["代碼"] = df["代碼"].map(_repair_code)
                for col in COLUMNS_ORDER:
                    if col not in df.columns:
                        df[col] = None if col == "張數" else ""
                return df[COLUMNS_ORDER]
    except Exception as e:
        print(f"[load_portfolio] {e}")
    return empty_portfolio()


def save_portfolio_to_cloud(username, df):
    clean_df = df.copy()
    if "代碼" in clean_df.columns:
        clean_df = clean_df[clean_df["代碼"].astype(str).str.strip() != ""]
        clean_df = clean_df.dropna(subset=["代碼"])
    json_data = clean_df.to_json(orient="records", date_format="iso")
    try:
        cell = find_user_row(portfolio_sheet, username)
        if cell:
            portfolio_sheet.update_cell(cell.row, 2, json_data)
        else:
            portfolio_sheet.append_row([str(username), json_data])
        return True
    except Exception as e:
        st.error(f"雲端儲存失敗：{e}")
        return False


def load_watchlist_from_cloud(username):
    try:
        cell = find_user_row(watchlist_sheet, username)
        if cell:
            raw = watchlist_sheet.cell(cell.row, 2).value or ""
            raw = raw.lstrip("'").strip()
            return [c.strip().upper() for c in raw.split(",") if 0 < len(c.strip()) < 10]
    except Exception as e:
        st.error(f"讀取關注清單失敗：{e}")
    return []


def save_watchlist_to_cloud(username, codes_list):
    # 前置單引號是為了讓 Google Sheets 保留「0050」開頭的 0，不要當成數字。
    codes_str = "'" + ",".join(str(c).strip().upper() for c in codes_list)
    try:
        cell = find_user_row(watchlist_sheet, username)
        if cell:
            watchlist_sheet.update(range_name=f"B{cell.row}", values=[[codes_str]])
        else:
            watchlist_sheet.append_row([str(username), codes_str])
        return True
    except Exception as e:
        st.error(f"雲端儲存失敗：{e}")
        return False

# ===================== 報價與配息 =====================
def clean_code(symbol):
    """
    去掉空白與 .TW／.TWO 後綴，統一成大寫代碼。
    只比對結尾：原本先刪 .TW 再刪 .TWO，6488.TWO 會變成 6488O。
    """
    return re.sub(r"\.TWO?$", "", str(symbol).strip().upper())


def _quote_date(raw):
    """把報價日期整理成 YYYY-MM-DD；格式不符就回傳空字串，畫面會改顯示今天。"""
    text = str(raw or "").strip()[:10]
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else ""


def quote_date_text(info):
    """畫面上的「資料日期」。有報價日期就用報價日期，沒有才用今天。"""
    today = datetime.now(tw_tz).strftime("%Y-%m-%d")
    date = (info or {}).get("date") or ""
    if not date:
        return today
    if date != today:
        return f"{date}（最近一個交易日）"
    return date


@st.cache_data(ttl=60, show_spinner=False)
def get_stock_info(symbol):
    """即時報價。快取 60 秒，避免每次 rerun 都重打 API。"""
    code = clean_code(symbol)
    if not code:
        return None
    try:
        data = client.stock.intraday.quote(symbol=code)
        if not data:
            return None

        price = float(
            data.get("lastPrice")
            or data.get("closePrice")
            or data.get("previousClose")
            or 0.0
        )
        raw_vol = float(data.get("total", {}).get("tradeVolume", 0) or 0)
        # 統一換算成「張」，不再用門檻猜單位
        vol_lots = raw_vol / 1000 if FUGLE_VOLUME_IN_SHARES else raw_vol

        return {
            "name": data.get("name", code),
            "price": price,
            "change": float(data.get("change", 0.0) or 0.0),
            "pct": float(data.get("changePercent", 0.0) or 0.0),
            "high": float(data.get("highPrice") or price),
            "low": float(data.get("lowPrice") or price),
            "open": float(data.get("openPrice") or price),
            "vol_lots": int(vol_lots),
            "full_ticker": code,
            # 報價所屬的交易日（Fugle 官方文件：date，格式 YYYY-MM-DD）。
            # 週末、假日查詢時是上一個交易日，不是今天。
            "date": _quote_date(data.get("date")),
        }
    except Exception as e:
        print(f"[get_stock_info] {code}: {e}")
        return None


def _finmind_dividends(code):
    """引擎 1：FinMind。網域為 api.finmindtrade.com，路徑含 /api。"""
    try:
        res = requests.get(
            FINMIND_URL,
            params={
                "dataset": "TaiwanStockDividend",
                "data_id": code,
                "start_date": "2018-01-01",
                "token": FINMIND_TOKEN,
            },
            timeout=HTTP_TIMEOUT,
        )
        payload = res.json()
        if payload.get("msg") != "success" or not payload.get("data"):
            return []

        out = []
        for item in payload["data"]:
            # 現金股利 = 盈餘分配 + 公積分配。
            # 只算盈餘會漏掉公積配息：台灣大 2026 年實發 4.744 元，只算盈餘是 3.937；
            # 台泥 2026 年全部從公積發 0.8 元，只算盈餘會變成 0、被當成沒配息。
            amount = float(item.get("CashEarningsDistribution") or 0) + float(
                item.get("CashStatutorySurplus") or 0
            )
            date = item.get("CashExDividendTradingDate") or item.get("date")
            if amount > 0 and date:
                out.append({"date": str(date)[:10], "amount": amount})
        return out
    except Exception as e:
        print(f"[finmind] {code}: {e}")
        return []


def _yahoo_dividends(code):
    """引擎 2：Yahoo Finance chart API，一般股與主流 ETF 覆蓋率高。"""
    for suffix in (".TW", ".TWO"):
        try:
            url = (
                f"https://query2.finance.yahoo.com/v8/finance/chart/"
                f"{code}{suffix}?interval=1d&events=div&range=5y"
            )
            res = requests.get(url, headers=UA_HEADER, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                continue
            result = res.json().get("chart", {}).get("result") or [{}]
            events = result[0].get("events", {}).get("dividends", {})
            out = []
            for val in events.values():
                dt = datetime.fromtimestamp(val["date"]).strftime("%Y-%m-%d")
                out.append({"date": dt, "amount": float(val["amount"])})
            if out:
                return out
        except Exception as e:
            print(f"[yahoo] {code}{suffix}: {e}")
    return []


def _histock_dividends(code):
    """引擎 3：HiStock 表格解析，專治債券 ETF。逐列比對，避免跨頁面亂配。"""
    urls = [
        f"https://histock.tw/stock/etfdividend.aspx?no={code}",
        f"https://histock.tw/stock/financial.aspx?no={code}&t=2",
    ]
    headers = dict(UA_HEADER, Referer="https://histock.tw/")

    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                continue

            # 先用 pandas 解析表格（最穩），失敗才退回逐列正則
            try:
                for table in pd.read_html(io.StringIO(res.text)):
                    out = _parse_histock_table(table)
                    if out:
                        return out
            except Exception:
                pass

            out = []
            for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", res.text, re.DOTALL | re.I):
                cells = [
                    re.sub(r"<[^>]+>", "", c).strip()
                    for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.DOTALL | re.I)
                ]
                date = next((c for c in cells if re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", c)), None)
                amount = next(
                    (float(c) for c in cells if re.fullmatch(r"\d+\.\d+", c) and 0 < float(c) < 50),
                    None,
                )
                if date and amount:
                    out.append({"date": date.replace("/", "-"), "amount": amount})
            if out:
                return out
        except Exception as e:
            print(f"[histock] {code}: {e}")
    return []


def _parse_histock_table(table):
    """從 DataFrame 中找出「日期欄 + 金額欄」的組合。"""
    out = []
    cols = [str(c) for c in table.columns]
    date_col = next((c for c in cols if "日" in c), None)
    amt_col = next((c for c in cols if "配" in c or "息" in c or "股利" in c), None)
    if not date_col or not amt_col:
        return []
    for _, row in table.iterrows():
        raw_date = str(row[date_col]).strip()
        if not re.fullmatch(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}", raw_date):
            continue
        try:
            amount = float(str(row[amt_col]).replace(",", ""))
        except (TypeError, ValueError):
            continue
        if amount > 0:
            out.append({"date": raw_date.replace("/", "-"), "amount": amount})
    return out


def _normalize_date(raw):
    """統一成 YYYY-MM-DD，補零。"""
    parts = re.split(r"[-/]", str(raw).strip())
    if len(parts) != 3:
        return None
    try:
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    except ValueError:
        return None


def fetch_dividend_history_super(symbol):
    return _fetch_dividend_history_super(symbol, FINMIND_TOKEN)


@st.cache_data(ttl=86400, show_spinner=False)
def _fetch_dividend_history_super(symbol, token):
    """三引擎備援抓配息歷史，去重後由新到舊排序。快取一天。"""
    code = clean_code(symbol)
    if not code:
        return []

    div_list = []
    for engine in (_finmind_dividends, _yahoo_dividends, _histock_dividends):
        div_list = engine(code)
        if div_list:
            break

    if not div_list:
        return []

    unique = {}
    for item in div_list:
        date = _normalize_date(item["date"])
        if not date:
            continue
        unique[date] = max(unique.get(date, 0), item["amount"])

    return sorted(
        ({"date": k, "amount": v} for k, v in unique.items()),
        key=lambda x: x["date"],
        reverse=True,
    )


def fetch_quarterly_financials(symbol, days=900):
    """
    把 token 一起當成快取鍵，token 換掉時舊的失敗結果才不會被沿用。
    days：往回抓幾天的財報。近四季 EPS 用預設 900 天即可；
    河流圖要涵蓋 N 年股價，必須多抓才夠（見 analyze_pe_band）。
    """
    return _fetch_quarterly_financials(symbol, FINMIND_TOKEN, days)


@st.cache_data(ttl=86400, show_spinner=False)
def _fetch_quarterly_financials(symbol, token, days=900):
    """
    抓綜合損益表的單季 EPS 與稅後淨利，由新到舊排序。快取一天。
    回傳 (資料列表, 錯誤訊息)；成功時錯誤訊息為 None。
    """
    code = clean_code(symbol)
    if not code:
        return [], "沒有代碼"

    start = (datetime.now(tw_tz) - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        res = requests.get(
            FINMIND_URL,
            params={
                "dataset": "TaiwanStockFinancialStatements",
                "data_id": code,
                "start_date": start,
                "token": token,
            },
            timeout=HTTP_TIMEOUT,
        )
        payload = res.json()
    except Exception as e:
        print(f"[financials] {code}: {e}")
        return [], f"FinMind 連線失敗：{e}"

    if payload.get("msg") != "success" or not payload.get("data"):
        reason = str(payload.get("msg") or "無回傳訊息")
        # token 壞掉或過期時，FinMind 會回 token 相關訊息而不是「查無資料」
        if any(k in reason.lower() for k in ("token", "unauthor", "login", "permission")):
            reason = f"FinMind token 無效或已過期（{reason}）"
        print(f"[financials] {code}: {reason}")
        return [], reason

    by_date = {}
    for item in payload["data"]:
        kind = item.get("type")
        if kind not in ("EPS", "IncomeAfterTaxes"):
            continue
        date = str(item.get("date"))[:10]
        try:
            by_date.setdefault(date, {})[kind] = float(item.get("value"))
        except (TypeError, ValueError):
            continue

    rows = [
        {"date": d, "eps": v.get("EPS"), "net_income": v.get("IncomeAfterTaxes")}
        for d, v in by_date.items()
        if v.get("EPS") is not None
    ]
    if not rows:
        return [], "FinMind 有回應但沒有 EPS 欄位"
    return sorted(rows, key=lambda x: x["date"], reverse=True), None


# ---------- 證交所／櫃買中心 OpenAPI 備援（免驗證） ----------
# 兩邊的本益比定義都是「收盤價 ÷ 近四季每股稅後純益」，所以 EPS = 收盤價 ÷ 本益比。
# 每個來源：(代號, 名稱, 本益比網址, 收盤價網址, 代碼欄, 本益比欄, 收盤價欄, 名稱欄, 逾時秒數)
EXCHANGE_PE_SOURCES = [
    (
        "twse", "證交所",
        "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
        "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
        "Code", "PEratio", "ClosingPrice", "Name", HTTP_TIMEOUT,
    ),
    (
        # 上櫃股票。收盤價用 tpex_mainboard_quotes（只有股票，約 0.4MB）；
        # 不用 daily_close_quotes，那支含權證、約 5MB，下載偶爾會中途斷線
        "tpex", "櫃買中心",
        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
        "SecuritiesCompanyCode", "PriceEarningRatio", "Close", "CompanyName", HTTP_TIMEOUT,
    ),
]
EXCHANGE_NAMES = {key: name for key, name, *_ in EXCHANGE_PE_SOURCES}


def _pick_field(row, *candidates):
    """欄位名稱偶爾會調整，容忍大小寫與部分相符。"""
    for key in row:
        flat = str(key).replace("_", "").lower()
        for want in candidates:
            if flat == want.replace("_", "").lower():
                return row[key]
    return None


def _to_float(raw):
    try:
        return float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_exchange_pe_table():
    """
    證交所（上市）＋櫃買中心（上櫃）的每日本益比與收盤價，反推近四季 EPS。
    回傳 {代碼: {eps, pe, close, name, source}}。
    其中一邊連不上時，另一邊照樣可用。
    """
    table = {}
    for key, label, pe_url, price_url, code_f, pe_f, close_f, name_f, timeout in EXCHANGE_PE_SOURCES:
        try:
            pe_rows = requests.get(pe_url, headers=UA_HEADER, timeout=timeout).json()
            price_rows = requests.get(price_url, headers=UA_HEADER, timeout=timeout).json()
        except Exception as e:
            print(f"[{key}_pe] {e}")
            continue

        # 本益比與收盤價必須是同一天，否則反推出的 EPS 會錯
        prices = {}
        for row in price_rows or []:
            code = str(_pick_field(row, code_f) or "").strip()
            close = _to_float(_pick_field(row, close_f))
            if code and close:
                prices[code] = (close, str(_pick_field(row, "Date") or ""))

        for row in pe_rows or []:
            code = str(_pick_field(row, code_f) or "").strip()
            pe = _to_float(_pick_field(row, pe_f))
            if not code or not pe or pe <= 0 or code not in prices:
                continue
            close, price_date = prices[code]
            pe_date = str(_pick_field(row, "Date") or "")
            if pe_date and price_date and pe_date != price_date:
                continue
            if close > 0:
                table[code] = {
                    "eps": round(close / pe, 2),
                    "pe": pe,
                    "close": close,
                    "name": str(_pick_field(row, name_f) or ""),
                    "source": key,
                }
    return table


def quarter_label(date_str):
    """2025-09-30 -> 2025Q3"""
    try:
        year, month, _ = date_str.split("-")
        return f"{year}Q{(int(month) - 1) // 3 + 1}"
    except Exception:
        return date_str


# =============================================================
#  本益比河流圖：用該股「自己的」歷史本益比區間來估價
#
#  做法與財報狗／Goodinfo 的河流圖一致：
#    1. 取歷史每季 EPS，滾動加總成「近四季 EPS」時間序列
#    2. 每個交易日的本益比 = 當日收盤價 ÷ 當時適用的近四季 EPS
#    3. 取歷史本益比的 10 / 30 / 50 / 70 / 90 百分位畫成五條河流線
#    4. 四條分界線（10/30/70/90）切出五個位階，50 百分位為合理價
#  固定用 15 倍去套所有股票是沒有依據的，這才是正確做法。
# =============================================================
# 河流圖的五條線（百分位）
PE_LINE_PCTS = [10, 30, 50, 70, 90]
# 五個位階：(名稱, 下界百分位, 上界百分位)。None 代表沒有界限。
# 判讀、表格、標亮都只看這一份定義，三者才不會對不起來。
PE_ZONES = [
    ("極便宜", None, 10),
    ("便宜", 10, 30),
    ("合理", 30, 70),
    ("昂貴", 70, 90),
    ("極昂貴", 90, None),
]
EPS_UNSTABLE_CV = 0.35          # 近期近四季 EPS 變異係數超過此值視為獲利不穩
EPS_STABILITY_POINTS = 8        # 穩定度只看最近 8 個近四季數值（約兩年），不受取樣年數影響


def _normalize_dates(series):
    """
    統一成 tz-naive 的 datetime64[ns]。
    新版 pandas 會把 Python datetime 物件推成 datetime64[us]，
    而 yfinance 給的是 datetime64[ns]，兩者不一致時 merge_asof 會直接報錯。
    """
    out = pd.to_datetime(series, errors="coerce")
    try:
        if getattr(out.dt, "tz", None) is not None:
            out = out.dt.tz_localize(None)
    except (AttributeError, TypeError):
        pass
    return out.astype("datetime64[ns]")


def report_effective_date(quarter_end):
    """財報實際可被市場看到的日期（依公開資訊觀測站申報期限）。"""
    try:
        dt = datetime.strptime(quarter_end, "%Y-%m-%d")
    except Exception:
        return None
    deadlines = {3: (0, 5, 15), 6: (0, 8, 14), 9: (0, 11, 14), 12: (1, 3, 31)}
    if dt.month in deadlines:
        offset, month, day = deadlines[dt.month]
        return datetime(dt.year + offset, month, day)
    return dt + timedelta(days=75)


def build_ttm_eps_series(quarters):
    """把單季資料滾成「近四季 EPS」序列，回傳 [(生效日, ttm_eps), ...] 由舊到新。"""
    ordered = sorted(
        [q for q in quarters if q.get("eps") is not None],
        key=lambda x: x["date"],
    )
    points = []
    for i in range(3, len(ordered)):
        window = ordered[i - 3 : i + 1]
        latest = window[-1]

        shares = None
        if latest.get("net_income") and abs(latest["eps"]) > 0.01:
            candidate = latest["net_income"] / latest["eps"]
            if candidate > 0:
                shares = candidate

        if shares and all(w.get("net_income") is not None for w in window):
            ttm = sum(w["net_income"] for w in window) / shares
        else:
            ttm = sum(w["eps"] for w in window)

        eff = report_effective_date(latest["date"])
        if eff:
            points.append((eff, round(ttm, 4)))
    return points


@st.cache_data(ttl=86400, show_spinner=False)
def fetch_price_history(symbol, years=5):
    """近 N 年日收盤價。"""
    code = clean_code(symbol)
    for suffix in (".TW", ".TWO"):
        try:
            hist = yf.Ticker(f"{code}{suffix}").history(period=f"{years}y")
            closes = hist["Close"].dropna()
            if len(closes) > 60:
                out = pd.DataFrame(
                    {"date": pd.Series(closes.index), "close": closes.to_numpy()}
                )
                out["date"] = _normalize_dates(out["date"])
                return out.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
        except Exception as e:
            print(f"[price_history] {code}{suffix}: {e}")
    return pd.DataFrame(columns=["date", "close"])


@st.cache_data(ttl=3600, show_spinner=False)
def analyze_pe_band(symbol, years=5):
    """
    算出該股歷史本益比分布與對應的五段位階。
    注意：所有回傳路徑都必須帶 symbol，畫面是靠它判斷要不要顯示，
    漏掉的話失敗訊息會被靜靜吞掉，看起來就像「按了沒反應」。
    """
    code = clean_code(symbol)

    def fail(msg):
        return {"success": False, "symbol": code, "msg": msg}

    # 財報要比股價多抓一段：滾出第一個近四季要先有 4 季，
    # 第 4 季財報又要等到隔年 3/31 才公布，所以多抓 1 年又 4 個多月。
    # 只抓 900 天的話，不管選 3、5、10 年，實際都只剩最近一年多可用。
    quarters, error = fetch_quarterly_financials(symbol, days=years * 365 + 500)
    if len(quarters) < 5:
        detail = f"：{error}" if error else ""
        return fail(
            f"只取得 {len(quarters)} 季財報，需至少 5 季才能滾出近四季序列{detail}"
        )

    points = build_ttm_eps_series(quarters)
    if not points:
        return fail("無法建立近四季 EPS 序列（財報日期格式異常）。")

    prices = fetch_price_history(symbol, years)
    if prices.empty:
        return fail(
            f"查無 {code} 的歷史股價（yfinance 的 .TW 與 .TWO 都抓不到），"
            "無法計算歷史本益比。"
        )

    eps_df = pd.DataFrame(points, columns=["date", "eps"])
    eps_df["date"] = _normalize_dates(eps_df["date"])
    eps_df = eps_df.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    if eps_df.empty:
        return fail("無法建立近四季 EPS 序列（財報日期格式異常）。")

    current_eps = float(eps_df["eps"].iloc[-1])
    if current_eps <= 0:
        # 虧損時本益比沒有意義，算出來的合理價會是負數
        return fail(
            f"最新近四季 EPS 為 {current_eps:.2f} 元（虧損），本益比法無法估價。"
        )

    prices = prices.copy()
    prices["date"] = _normalize_dates(prices["date"])
    prices = prices.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)

    try:
        merged = pd.merge_asof(prices, eps_df, on="date", direction="backward").dropna()
    except Exception as e:
        print(f"[pe_band] merge 失敗 {code}: {e}")
        return fail(f"歷史資料對齊失敗：{e}")
    # 取樣期間內是否曾虧損（只看實際有對到股價的期間）
    has_loss = bool((merged["eps"] <= 0).any())
    merged = merged[merged["eps"] > 0].copy()
    if len(merged) < 120:
        return fail(
            f"可用的歷史本益比樣本只有 {len(merged)} 筆（需至少 120 筆）。"
            "可能近年曾虧損、上市未滿一年，或財報與股價期間重疊不足。"
        )

    merged["pe"] = merged["close"] / merged["eps"]
    # 去掉極端離群值，避免財報空窗期的失真把區間拉爛
    upper_cut = merged["pe"].quantile(0.995)
    merged = merged[(merged["pe"] > 0) & (merged["pe"] <= upper_cut)]

    # 河流圖的五條線
    pe_at = {p: float(merged["pe"].quantile(p / 100)) for p in PE_LINE_PCTS}
    lines = [
        {"pct": p, "pe": pe_at[p], "price": pe_at[p] * current_eps}
        for p in PE_LINE_PCTS
    ]

    # 五個位階，與 PE_ZONES 一一對應
    zones = []
    for label, lo, hi in PE_ZONES:
        zones.append(
            {
                "label": label,
                "pct_lo": lo,
                "pct_hi": hi,
                "pe_lo": pe_at[lo] if lo is not None else None,
                "pe_hi": pe_at[hi] if hi is not None else None,
                "price_lo": pe_at[lo] * current_eps if lo is not None else None,
                "price_hi": pe_at[hi] * current_eps if hi is not None else None,
            }
        )

    current_price = float(prices["close"].iloc[-1])

    # 穩定度只看最近幾個近四季數值；看整段 10 年的話，
    # 穩定成長股（例如台積電）會因為「成長」而被誤判成「不穩」。
    recent = eps_df["eps"].tail(EPS_STABILITY_POINTS)
    eps_cv = float(recent.std() / recent.mean()) if recent.mean() > 0 else 99

    warnings = []
    if has_loss:
        warnings.append("取樣期間內曾出現近四季虧損，本益比法參考性低。")
    if eps_cv > EPS_UNSTABLE_CV:
        warnings.append(
            f"近兩年 EPS 波動偏大（變異係數 {eps_cv:.0%}），可能是景氣循環股或獲利不穩定，"
            "本益比河流圖不適用這類股票。"
        )

    sample_start = merged["date"].iloc[0]
    sample_end = merged["date"].iloc[-1]
    covered_years = (sample_end - sample_start).days / 365.25

    return {
        "success": True,
        "symbol": code,
        "lines": lines,
        "zones": zones,
        "pe_fair": pe_at[50],
        "price_fair": pe_at[50] * current_eps,
        "current_eps": current_eps,
        "current_price": current_price,
        # 給畫面用即時股價重新計算歷史位階，判讀與位階才會用同一個價格
        "pe_values": sorted(merged["pe"].tolist()),
        "sample_days": len(merged),
        "sample_start": sample_start.strftime("%Y-%m"),
        "sample_end": sample_end.strftime("%Y-%m"),
        "covered_years": covered_years,
        "years": years,
        "warnings": warnings,
        "chart": merged[["date", "close", "eps"]].iloc[::5].reset_index(drop=True),
    }


def get_ttm_eps(symbol):
    """
    計算近四季 EPS。

    重點：不能直接把四季 EPS 相加。公司配股／增資後，新財報會把舊季 EPS 追溯
    調整，但 API 給的舊季數值仍是當初的原始值，直接相加會高估。
    依 FinMind 官方建議，改用「四季稅後淨利加總 ÷ 同一個加權平均股數」。
    """
    code = clean_code(symbol)
    rows, error = fetch_quarterly_financials(symbol)

    if not rows or len(rows) < 4:
        # 引擎 2：證交所（上市）／櫃買中心（上櫃）OpenAPI，只給近四季總額，沒有分季明細
        fallback = fetch_exchange_pe_table().get(code)
        if fallback:
            exchange = EXCHANGE_NAMES[fallback["source"]]
            return {
                "success": True,
                "symbol": code,
                "ttm_eps": fallback["eps"],
                "naive_sum": fallback["eps"],
                "adjusted": False,
                "method": (
                    f"{exchange} OpenAPI 備援：收盤價 {fallback['close']:.2f} "
                    f"÷ 本益比 {fallback['pe']:.2f}"
                ),
                "quarters": [],
                "period": f"近四季（{exchange}公告）",
                "source": fallback["source"],
            }

        if rows:
            return {
                "success": False,
                "msg": f"只取得 {len(rows)} 季財報（最新一季可能尚未公布），不足四季無法計算。",
                "quarters": rows,
            }
        detail = f"（{error}）" if error else ""
        return {
            "success": False,
            "msg": (
                f"兩個來源都查不到 {code} 的財報{detail}。"
                "ETF、KY 股與興櫃股票本來就沒有 EPS；若是一般上市櫃股票，"
                "多半是 FinMind token 失效，請更新後再試，或直接手動輸入。"
            ),
        }

    quarters = rows[:4]

    naive_sum = sum(q["eps"] for q in quarters)
    latest = quarters[0]

    # 用最新一季反推加權平均股數（已是追溯調整後的股數）
    shares = None
    if latest.get("net_income") and abs(latest["eps"]) > 0.01:
        candidate = latest["net_income"] / latest["eps"]
        if candidate > 0:
            shares = candidate

    if shares and all(q.get("net_income") is not None for q in quarters):
        ttm_eps = sum(q["net_income"] for q in quarters) / shares
        method = "以四季稅後淨利還原（已處理配股追溯調整）"
    else:
        ttm_eps = naive_sum
        method = "查無稅後淨利，改以四季 EPS 直接加總"

    gap = abs(ttm_eps - naive_sum)
    return {
        "success": True,
        "symbol": clean_code(symbol),
        "ttm_eps": round(ttm_eps, 2),
        "naive_sum": round(naive_sum, 2),
        "adjusted": gap > max(0.02, abs(naive_sum) * 0.01),
        "method": method,
        "quarters": quarters,
        "period": f"{quarter_label(quarters[-1]['date'])} ~ {quarter_label(quarters[0]['date'])}",
        "source": "finmind",
    }


def infer_frequency(data_list):
    """由歷史除息間隔推估配息頻率，回傳 (一年幾次, 中文標籤)。"""
    if len(data_list) >= 2:
        check = min(5, len(data_list))
        dates = [datetime.strptime(d["date"], "%Y-%m-%d") for d in data_list[:check]]
        diffs = [(dates[i] - dates[i + 1]).days for i in range(len(dates) - 1)]
        avg_days = sum(diffs) / len(diffs) if diffs else 365
    else:
        avg_days = 365

    if avg_days <= 45:
        return 12, "月"
    if avg_days <= 110:
        return 4, "季"
    if avg_days <= 200:
        return 2, "半年"
    return 1, "年"


def annualize(divs, multiplier):
    """依配息頻率把手上的期數換算成年配息。"""
    d1, d2, d3, d4 = (list(divs) + [0.0] * 4)[:4]
    if multiplier == 1:
        return round(d1, 4)
    if multiplier == 2:
        return round(d1 + d2, 4)
    if multiplier == 4:
        return round(d1 + d2 + d3 + d4, 4)
    return round((d1 + d2 + d3 + d4) / 4 * multiplier, 4)


@st.cache_data(ttl=60, show_spinner=False)
def get_safe_data_etf(symbol):
    """報價 + 配息的整合結果。報價 60 秒、配息一天，各自獨立快取。"""
    info = get_stock_info(symbol)
    if not info or info["price"] <= 0:
        return {"success": False, "msg": f"找不到代號 {symbol} 或目前無報價"}

    raw_divs = [0.0] * 4
    multiplier, freq_label = 1, "年"

    try:
        data_list = fetch_dividend_history_super(symbol)
        if data_list:
            multiplier, freq_label = infer_frequency(data_list)

            # 判斷最近是否有停發：超過「預期間隔 + 寬限期」就往前補 0
            last_date = datetime.strptime(data_list[0]["date"], "%Y-%m-%d")
            # 用台北時間：雲端伺服器是 UTC，早上 8 點前日期會差一天
            today_tw = datetime.now(tw_tz).replace(tzinfo=None)
            days_since_last = (today_tw - last_date).days
            expected_days = 365 / multiplier
            grace = 100 if multiplier == 1 else 60

            missed = 0
            if days_since_last > (expected_days + grace):
                missed = min(4, int(days_since_last / expected_days))

            for i in range(4):
                if i < missed:
                    raw_divs[i] = 0.0
                elif (i - missed) < len(data_list):
                    raw_divs[i] = data_list[i - missed]["amount"]
    except Exception as e:
        print(f"[get_safe_data_etf] 配息分析失敗 {symbol}: {e}")

    return {
        "success": True,
        "name": info["name"],
        "price": info["price"],
        "change": info["change"],
        "pct": info["pct"],
        "high": info["high"],
        "low": info["low"],
        "open": info["open"],
        "vol_lots": info["vol_lots"],
        "raw_divs": raw_divs,
        "multiplier": multiplier,
        "freq_label": freq_label,
        "last_date": quote_date_text(info),
        "full_ticker": info["full_ticker"],
    }


def get_dividend_calendar(symbol):
    """
    推估「下一次」除息與發放日。
    原本的寫法是拿最近一次已發生的除息日 +28 天，除息後一個月內以外永遠是空的，
    這裡改成用配息頻率往未來推，並標記是否為推估值。
    """
    code = clean_code(symbol)
    data_list = fetch_dividend_history_super(code)
    if not data_list:
        return {"success": False}

    try:
        multiplier, freq_label = infer_frequency(data_list)
        interval = 365 / multiplier
        last_ex = datetime.strptime(data_list[0]["date"], "%Y-%m-%d")
        today = datetime.now(tw_tz).date()

        next_ex = last_ex
        projected = False
        guard = 0
        while next_ex.date() < today and guard < 60:
            next_ex += timedelta(days=interval)
            projected = True
            guard += 1

        return {
            "success": True,
            "symbol": code,
            "ex_date": next_ex.strftime("%Y-%m-%d"),
            "pay_date": (next_ex + timedelta(days=DIV_PAY_LAG_DAYS)).strftime("%Y-%m-%d"),
            "amount": data_list[0]["amount"],
            "freq_label": freq_label,
            "projected": projected,
            "last_actual_ex": data_list[0]["date"],
        }
    except Exception as e:
        print(f"[get_dividend_calendar] {code}: {e}")
        return {"success": False}


def fetch_many(codes, fetcher):
    """並行抓取，避免 20 檔股票排隊等 timeout。"""
    codes = list(codes)
    if not codes:
        return {}
    workers = min(MAX_WORKERS, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(fetcher, codes))
    return dict(zip(codes, results))


def get_asset_category(code, name):
    name_str = str(name)
    if "債" in name_str or "防守" in name_str:
        return ASSET_CATEGORIES[2]
    high_div_keywords = ("高股息", "優息", "精選", "低波")
    high_div_codes = {"0056", "00878", "00919", "00918", "00713", "00915"}
    if any(k in name_str for k in high_div_keywords) or code in high_div_codes:
        return ASSET_CATEGORIES[1]
    return ASSET_CATEGORIES[0]


def generate_user_calendar(portfolio_df):
    """
    依投資組合產生未來領息排程。
    portfolio_df 要傳畫面上正在編輯的表格，跟「計算當前市值」用同一份；
    原本讀的是上次儲存的資料，改了張數還沒儲存時，月曆會用舊的張數算。
    """
    if portfolio_df is None:
        return None

    df = portfolio_df.copy()
    df["張數"] = pd.to_numeric(df["張數"], errors="coerce")
    valid = df.dropna(subset=["代碼", "張數"])
    valid = valid[valid["代碼"].astype(str).str.strip() != ""]
    if valid.empty:
        st.warning("您的投資組合目前是空的。")
        return None

    lots_map, _ = sum_lots_by_code(valid)
    codes = list(lots_map)

    # 名稱優先用投資組合表格裡填的；沒填的再查報價補上
    names = {}
    for _, row in valid.iterrows():
        code = clean_code(row["代碼"])
        name = str(row.get("名稱") or "").strip()
        if name and name.lower() != "nan" and code not in names:
            names[code] = name

    with st.spinner("查詢配息資料中..."):
        div_map = fetch_many(codes, get_dividend_calendar)
        missing = [c for c in codes if c not in names]
        if missing:
            for code, info in fetch_many(missing, get_stock_info).items():
                if info and info.get("name"):
                    names[code] = info["name"]

    rows = []
    for code, info in div_map.items():
        if not info or not info.get("success"):
            continue
        lots = lots_map.get(code, 0)
        rows.append(
            {
                "代碼": code,
                "名稱": names.get(code, code),
                "預計除息日": info["ex_date"],
                "預計發放日 (預估)": info["pay_date"],
                "每股配息": info["amount"],
                "預估入帳金額": int(info["amount"] * lots * 1000),
                "資料性質": "推估" if info["projected"] else "已公告",
            }
        )

    result = pd.DataFrame(rows)
    return result if not result.empty else None

# ===================== ETF 殖利率排行 =====================
# 資料來源：證交所與櫃買中心的「除權除息計算結果表」（一次就能查一整年、全部標的），
# 以及兩邊的每日收盤行情。FinMind 一次查全部標的需要付費會員，所以這裡不用它。
# 已驗證（2026-11）：一年期查詢沒有筆數上限；0056、00878、00919、0050、00929、00679B
# 的配息金額與 FinMind 一致。
TWSE_EXDIV_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
TPEX_EXDIV_URL = "https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ"
ETF_RANK_HISTORY_DAYS = 729     # 抓兩年（含今天剛好兩段各一年）：近一年算殖利率，兩年的除息間隔用來判斷配息頻率


def _roc_text_to_date(raw):
    """民國日期 → date。支援「115年01月22日」與「115/01/22」兩種寫法。"""
    nums = re.findall(r"\d+", str(raw))
    if len(nums) == 1 and len(nums[0]) in (6, 7):      # 1151105（證交所收盤行情）
        t = nums[0]
        nums = [t[:-4], t[-4:-2], t[-2:]]
    if len(nums) != 3:
        return None
    try:
        return datetime(int(nums[0]) + 1911, int(nums[1]), int(nums[2])).date()
    except ValueError:
        return None


def _is_etf_code(code):
    """台灣 ETF 代號都是 00 開頭（例如 0050、00919、00679B）。"""
    return str(code).strip().startswith("00")


def _year_chunks(start, end):
    """把日期區間切成每段不超過一年，避免單次查詢太大。"""
    chunks = []
    cur = start
    while cur <= end:
        nxt = min(end, cur + timedelta(days=364))
        chunks.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    return chunks


# 注意快取方式：每一次請求各自快取，請求失敗就丟出例外。
# Streamlit 不會快取丟出例外的結果，所以偶發的斷線只會影響這一次，重新整理就會重試；
# 如果把整包結果一起快取，斷線那次「缺了一個市場」的結果會被留 6 小時。
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _twse_exdiv_chunk(a, b):
    """證交所：只有「權值+息值」一欄；ETF 只會配息，所以只取「權/息」為「息」的列。"""
    res = requests.get(
        TWSE_EXDIV_URL,
        params={"startDate": a.strftime("%Y%m%d"), "endDate": b.strftime("%Y%m%d"), "response": "json"},
        headers=UA_HEADER, timeout=20,
    )
    payload = res.json()
    if payload.get("stat") != "OK":
        raise RuntimeError(f"證交所回應 {payload.get('stat')}")
    fields = payload.get("fields") or []
    i_date, i_code, i_name = fields.index("資料日期"), fields.index("股票代號"), fields.index("股票名稱")
    i_val, i_kind = fields.index("權值+息值"), fields.index("權/息")
    return [
        (row[i_code], row[i_name], _roc_text_to_date(row[i_date]), _to_float(row[i_val]))
        for row in payload.get("data") or []
        if str(row[i_kind]).strip() == "息"
    ]


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _tpex_exdiv_chunk(a, b):
    """櫃買中心：有獨立的「息值」欄。"""
    res = requests.post(
        TPEX_EXDIV_URL,
        data={"startDate": a.strftime("%Y/%m/%d"), "endDate": b.strftime("%Y/%m/%d"), "response": "json"},
        headers=UA_HEADER, timeout=20,
    )
    payload = res.json()
    if str(payload.get("stat")).lower() != "ok":
        raise RuntimeError(f"櫃買中心回應 {payload.get('stat')}")
    table = (payload.get("tables") or [{}])[0]
    fields = table.get("fields") or []
    i_date, i_code, i_name, i_cash = (
        fields.index("除權息日期"), fields.index("代號"), fields.index("名稱"), fields.index("息值"),
    )
    return [
        (row[i_code], row[i_name], _roc_text_to_date(row[i_date]), _to_float(row[i_cash]))
        for row in table.get("data") or []
    ]


def fetch_etf_cash_dividends(start, end):
    """
    上市、上櫃 ETF 在 [start, end] 期間的每一次現金配息。
    回傳 {代號: {"name": 名稱, "events": [(除息日, 每股配息), ...]}, "_errors": [連不上的來源]}。
    證交所、櫃買中心、每個年度同時查詢；其中一個失敗時，其他的照樣回傳。
    """
    out = {}
    jobs = [(label, fn, a, b) for a, b in _year_chunks(start, end)
            for label, fn in (("證交所", _twse_exdiv_chunk), ("櫃買中心", _tpex_exdiv_chunk))]

    def run(job):
        label, fn, a, b = job
        try:
            return label, fn(a, b), None
        except Exception as e:
            print(f"[etf_rank] {label} {a}~{b}: {e}")
            return label, [], e

    errors = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for label, rows, err in pool.map(run, jobs):
            if err is not None:
                errors.append(label)
            for code, name, day, cash in rows:
                code = str(code).strip()
                if not _is_etf_code(code) or day is None or cash is None or cash <= 0:
                    continue
                item = out.setdefault(code, {"name": str(name).strip(), "events": []})
                item["events"].append((day, cash))

    for item in out.values():
        # 同一天重複的列只算一次；由新到舊排序
        item["events"] = sorted(set(item["events"]), key=lambda x: x[0], reverse=True)
    out["_errors"] = sorted(set(errors))
    return out


ETF_QUOTE_SOURCES = {
    "證交所": ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
              "Code", "Name", "ClosingPrice", "TradeVolume"),
    "櫃買中心": ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                "SecuritiesCompanyCode", "CompanyName", "Close", "TradingShares"),
}


@st.cache_data(ttl=3600, show_spinner=False)
def _etf_quotes_from(label):
    url, code_f, name_f, close_f, vol_f = ETF_QUOTE_SOURCES[label]
    rows = requests.get(url, headers=UA_HEADER, timeout=HTTP_TIMEOUT).json()
    if not rows:
        raise RuntimeError(f"{label} 收盤行情是空的")
    quotes = {}
    for row in rows:
        code = str(row.get(code_f) or "").strip()
        close = _to_float(row.get(close_f))
        if not _is_etf_code(code) or not close or close <= 0:
            continue
        shares = _to_float(row.get(vol_f)) or 0
        quotes[code] = {
            "name": str(row.get(name_f) or "").strip(),
            "close": close,
            "lots": int(shares / 1000),
            "date": _roc_text_to_date(row.get("Date")),
        }
    return quotes


def fetch_etf_quotes():
    """上市、上櫃 ETF 的最新收盤價與成交量（張）。回傳 ({代號: {name, close, lots, date}}, [連不上的來源])。"""
    quotes, errors = {}, []
    for label in ETF_QUOTE_SOURCES:
        try:
            quotes.update(_etf_quotes_from(label))
        except Exception as e:
            print(f"[etf_quotes] {label}: {e}")
            errors.append(label)
    return quotes, errors


ETF_TYPES = ["股票型", "債券型", "平衡型", "期貨型", "槓桿／反向"]


def etf_type(code, name=""):
    """
    依代號結尾與名稱判斷類型（2026-11 依全部上市櫃 ETF 實際代號整理）：
      L、R＝槓桿／反向；U＝期貨型（黃金、原油等）；T 或名稱含「平衡」＝平衡型；
      B、D（主動式債券）或名稱含「債」＝債券型；其餘（數字結尾、A 主動式股票、K 外幣級別）＝股票型。
    """
    code, name = str(code).upper(), str(name)
    if code.endswith(("L", "R")):
        return "槓桿／反向"
    if code.endswith("U"):
        return "期貨型"
    if code.endswith("T") or "平衡" in name:
        return "平衡型"
    if code.endswith(("B", "D")) or "債" in name:
        return "債券型"
    return "股票型"


def etf_yield_ranking(today=None):
    """
    所有近一年有配息的 ETF，計算：
      近12個月殖利率 = 近 365 天現金配息合計 ÷ 最新收盤價
      年化殖利率     = 依配息頻率推估的一年配息 ÷ 最新收盤價（算法與 ETF 分析頁相同）
    回傳 (DataFrame, 說明資訊 dict)。DataFrame 依近12個月殖利率由高到低排序。
    """
    today = today or datetime.now(tw_tz).date()
    divs = fetch_etf_cash_dividends(today - timedelta(days=ETF_RANK_HISTORY_DAYS), today)
    quotes, quote_errors = fetch_etf_quotes()
    errors = sorted(set(divs.get("_errors", [])) | set(quote_errors))
    one_year_ago = today - timedelta(days=365)

    rows = []
    for code, item in divs.items():
        if code == "_errors" or code not in quotes:
            continue
        events = item["events"]
        recent = [(d, v) for d, v in events if d > one_year_ago]
        if not recent:
            continue                     # 近一年沒配息（停發或改為不配息）
        q = quotes[code]
        ttm = sum(v for _, v in recent)

        # 配息頻率：用兩年內的除息間隔判斷；只配過一次就無法判斷
        history = [{"date": d.strftime("%Y-%m-%d"), "amount": v} for d, v in events]
        if len(history) >= 2:
            multiplier, freq = infer_frequency(history)
            annual = annualize([h["amount"] for h in history], multiplier)
            freq_text = f"{freq}配"
            if freq == "季":
                # 季配附上近一年的除息月份，例如「季配（1·4·7·10月）」，不另開欄位以免表格更寬
                months = sorted({d.month for d, _ in recent})
                freq_text += f"（{'·'.join(str(m) for m in months)}月）"
        else:
            multiplier, annual, freq_text = None, None, "未知"

        note = ""
        if multiplier is None:
            note = "目前只配過一次，無法判斷配息頻率，也無法推估年化殖利率"
        elif len(recent) > multiplier:
            note = "近一年配息次數多於頻率（除息日提前，一年內算到兩次），近12個月殖利率會偏高"
        elif len(recent) < multiplier:
            note = "近一年配息次數少於頻率（可能上市未滿一年或曾停發），近12個月殖利率會偏低"
        elif (today - events[0][0]).days > 365 / multiplier + (100 if multiplier == 1 else 60):
            note = "距上次配息已超過預期間隔，可能已停發"
            annual = None

        rows.append({
            "代號": code,
            "名稱": q["name"] or item["name"],
            "類型": etf_type(code, q["name"] or item["name"]),
            "收盤價": q["close"],
            "近12個月配息": round(ttm, 4),
            "近12個月殖利率(%)": round(ttm / q["close"] * 100, 2),
            "年化殖利率(%)": round(annual / q["close"] * 100, 2) if annual else None,
            "配息頻率": freq_text,
            "近一年配息次數": len(recent),
            "最新一次配息": events[0][1],
            "最近除息日": events[0][0].strftime("%Y-%m-%d"),
            "成交量(張)": q["lots"],
            "備註": note,
        })

    df = pd.DataFrame(rows)
    if not df.empty:
        # 無法推估的年化殖利率是 None；轉成數值欄（NaN），表格才會顯示空白而不是「None」
        df["年化殖利率(%)"] = pd.to_numeric(df["年化殖利率(%)"], errors="coerce")
        df = df.sort_values(["近12個月殖利率(%)", "代號"], ascending=[False, True]).reset_index(drop=True)
    price_dates = [q["date"] for q in quotes.values() if q.get("date")]
    info = {
        "count": len(df),
        "start": one_year_ago + timedelta(days=1),
        "end": today,
        "price_date": max(price_dates) if price_dates else None,
        "errors": errors,
    }
    return df, info


# ===================== 長期投資比較 =====================
# 股價用 yfinance（從 2008 年左右開始），配息用 FinMind（0050 從 2005 年起）。
# yfinance 的配息只到 2013 年，太短，所以只在 FinMind 失效時備用。
# 已驗證（2026-12）：自己算的含息年化報酬與 Yahoo 還原股價相差不到 0.05%。
def fetch_longterm_series(symbol):
    """把 token 一起當成快取鍵，token 換掉時舊的失敗結果才不會被沿用。"""
    return _fetch_longterm_series(clean_code(symbol), FINMIND_TOKEN)


@st.cache_data(ttl=12 * 3600, show_spinner=False)
def _fetch_longterm_series(code, token):
    """
    長期回測要用的資料：{prices, dividends, splits, fixes, div_source, start, end}；查不到回傳 None。
      - prices：分割後基準的每日收盤價（已修補分割缺口，見 backtest.repair_split_gaps）
      - dividends：[(除息日, 每股配息)]，已換算成分割後基準
    """
    import backtest as bt

    hist = None
    for suffix in (".TW", ".TWO"):
        try:
            h = yf.Ticker(f"{code}{suffix}").history(period="max", auto_adjust=False)
        except Exception as e:
            print(f"[longterm] {code}{suffix}: {e}")
            continue
        if len(h.dropna(subset=["Close"])) > 60:
            hist = h
            break
    if hist is None:
        return None

    prices = hist["Close"].dropna()
    prices.index = pd.to_datetime(prices.index).tz_localize(None).normalize()
    prices = prices[~prices.index.duplicated(keep="last")].sort_index()
    splits = [
        (pd.Timestamp(d).tz_localize(None).normalize(), float(r))
        for d, r in hist["Stock Splits"].items() if r and r > 0
    ]
    prices, fixes = bt.repair_split_gaps(prices, splits)

    dividends, source = [], "FinMind"
    try:
        res = requests.get(
            FINMIND_URL,
            params={"dataset": "TaiwanStockDividend", "data_id": code,
                    "start_date": "2000-01-01", "token": token},
            timeout=20,
        )
        for item in res.json().get("data") or []:
            day = item.get("CashExDividendTradingDate")
            amount = float(item.get("CashEarningsDistribution") or 0) + float(
                item.get("CashStatutorySurplus") or 0
            )
            if day and amount > 0:
                dividends.append((pd.Timestamp(day), amount))
        dividends = bt.adjust_dividends_for_splits(dividends, splits)
    except Exception as e:
        print(f"[longterm] FinMind {code}: {e}")
        dividends = []
    if not dividends:
        # 備用：yfinance 的配息已經換算成分割後基準，但只有 2013 年以後
        source = "yfinance（2013 年以前的配息可能缺漏）"
        divs = hist["Dividends"]
        dividends = [
            (pd.Timestamp(d).tz_localize(None).normalize(), float(v)) for d, v in divs.items() if v and v > 0
        ]

    return {
        "prices": prices,
        "dividends": sorted(dividends),
        "splits": splits,
        "fixes": fixes,
        "div_source": source,
        "start": prices.index[0],
        "end": prices.index[-1],
    }


# ===================== 大盤 =====================
MARKET_GROUPS = [
    ("台股", [("台股加權", "^TWII")]),
    (
        "美股（前一交易日收盤）",
        [
            ("S&P 500", "^GSPC"),
            ("道瓊工業", "^DJI"),
            ("納斯達克", "^IXIC"),
            ("費城半導體", "^SOX"),
            ("VIX 恐慌指數", "^VIX"),
        ],
    ),
    (
        "匯率與原物料",
        [
            ("美元/台幣", "TWD=X"),
            ("美10年債", "^TNX"),
            ("原油期貨", "CL=F"),
            ("黃金", "GC=F"),
        ],
    ),
]


# yfinance 打的是美國 Yahoo Finance API，台灣的櫃買指數只存在於 Yahoo 奇摩股市，
# 國際版沒有這檔資料，所以拿不到；台股區改以「成交金額」呈現市場熱度。


TWSE_FMTQIK_URLS = [
    "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={d}&response=json",
    "https://www.twse.com.tw/exchangeReport/FMTQIK?date={d}&response=json",
]


def _roc_to_date(raw):
    """民國日期 115/09/16 -> date(2026, 9, 16)"""
    try:
        y, m, d = str(raw).strip().split("/")
        return datetime(int(y) + 1911, int(m), int(d)).date()
    except Exception:
        return None


def _fetch_turnover_month(day_obj):
    """抓某一個月的每日成交金額，回傳 [(date, 元), ...]；失敗回傳空 list。"""
    day = day_obj.strftime("%Y%m%d")
    for template in TWSE_FMTQIK_URLS:
        try:
            res = requests.get(template.format(d=day), headers=UA_HEADER, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                continue
            payload = res.json()
        except Exception as e:
            print(f"[turnover] {day}: {e}")
            continue

        if not isinstance(payload, dict) or payload.get("stat") != "OK":
            continue
        fields = [str(f) for f in (payload.get("fields") or [])]
        try:
            amt_idx = next(i for i, f in enumerate(fields) if "成交金額" in f)
            date_idx = next(i for i, f in enumerate(fields) if "日期" in f)
        except StopIteration:
            continue

        values = []
        for row in payload.get("data") or []:
            if len(row) <= max(amt_idx, date_idx):
                continue
            dt = _roc_to_date(row[date_idx])
            try:
                val = float(str(row[amt_idx]).replace(",", ""))
            except (TypeError, ValueError):
                continue
            if dt is not None:
                values.append((dt, val))
        if values:
            return values
    return []


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_market_turnover():
    """
    證交所每日市場成交資訊。
    回傳 (今日成交金額億元, 較前一日變化億元, 變化百分比, 日期)。

    證交所一次只回一個月的資料，所以本月和上個月都要抓：
    每月第一個交易日，本月只有一筆，前一個交易日在上個月。
    """
    today = datetime.now(tw_tz).date()
    last_month = today.replace(day=1) - timedelta(days=1)

    by_date = {}
    for day_obj in (today, last_month):
        for dt, val in _fetch_turnover_month(day_obj):
            by_date[dt] = val
    if not by_date:
        return None, None, None, ""

    # 不能假設證交所的回傳順序，自己依日期排序後再取最新兩筆
    values = sorted(by_date.items())
    last_date, last_val = values[-1]
    prev_val = values[-2][1] if len(values) >= 2 else None

    amount = last_val / 1e8                      # 元 -> 億元
    if prev_val:
        change = (last_val - prev_val) / 1e8
        pct = (last_val / prev_val - 1) * 100
    else:
        change, pct = 0.0, 0.0

    return amount, change, pct, last_date.strftime("%m/%d")


def _fetch_quote(ticker):
    """先用 fast_info，失敗再退回近五日收盤價。回傳 (現價, 前收) 或 (None, None)。"""
    try:
        fast = yf.Ticker(ticker).fast_info
        current_p = float(fast["last_price"])
        prev_p = float(fast["previous_close"])
        if current_p > 0 and prev_p > 0:
            return current_p, prev_p
    except Exception as e:
        print(f"[market:fast] {ticker}: {e}")

    try:
        hist = yf.Ticker(ticker).history(period="5d")
        closes = hist["Close"].dropna()
        if len(closes) >= 2:
            return float(closes.iloc[-1]), float(closes.iloc[-2])
    except Exception as e:
        print(f"[market:hist] {ticker}: {e}")

    return None, None


@st.cache_data(ttl=300, show_spinner=False)
def get_market_data(ticker):
    current_p, prev_p = _fetch_quote(ticker)
    if current_p is None:
        return None, None, None

    # ^TNX 在部分 yfinance 版本回傳 42.5 (需 /10)，部分回傳 4.25，這裡自動判斷。
    if ticker == "^TNX" and current_p > 20:
        current_p /= 10
        prev_p /= 10

    change = current_p - prev_p
    pct = (change / prev_p) * 100 if prev_p else 0
    return current_p, change, pct


def format_market_value(ticker_code, p, c):
    if ticker_code == "^TNX":
        return f"{p:.3f}%", f"{c:+.3f}"
    if ticker_code == "TWD=X":
        return f"{p:,.3f}", f"{c:+.3f}"
    return f"{p:,.2f}", f"{c:+.2f}"
TWSE_BFI82U_URLS = [
    "https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&dayDate={d}&response=json",
    "https://www.twse.com.tw/exchangeReport/BFI82U?type=day&dayDate={d}&response=json",
]


def _bfi_rows(payload):
    """同時相容 fields+data 陣列格式與 list-of-dict 格式。"""
    if isinstance(payload, list):
        return [
            (
                str(_pick_field(r, "Name", "單位名稱", "name") or ""),
                _pick_field(r, "DifferenceAmount", "買賣差額", "差額"),
            )
            for r in payload
        ]

    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return []

    fields = [str(f) for f in (payload.get("fields") or [])]
    data = payload.get("data") or []
    try:
        name_idx = next(i for i, f in enumerate(fields) if "單位" in f or "類別" in f)
        diff_idx = next(i for i, f in enumerate(fields) if "差額" in f or "買賣超" in f)
    except StopIteration:
        return []

    out = []
    for row in data:
        if len(row) > max(name_idx, diff_idx):
            out.append((str(row[name_idx]), row[diff_idx]))
    return out


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_institutional_flow():
    """
    證交所三大法人買賣金額。回傳各項買賣超（億元）。

    注意：證交所註明「外資自營商買賣金額已計入自營商」，
    故不納入合計，外資那欄也不該再加一次，否則會重複計算。
    """
    today = datetime.now(tw_tz).date()

    for back in range(0, 7):          # 假日與盤中未結算時往前找
        day = (today - timedelta(days=back)).strftime("%Y%m%d")
        for template in TWSE_BFI82U_URLS:
            try:
                res = requests.get(
                    template.format(d=day), headers=UA_HEADER, timeout=HTTP_TIMEOUT
                )
                if res.status_code != 200:
                    continue
                rows = _bfi_rows(res.json())
            except Exception as e:
                print(f"[institutional] {day}: {e}")
                continue

            if not rows:
                continue

            buckets = {"外資": 0.0, "投信": 0.0, "自營商": 0.0}
            official_total = None

            for name, raw in rows:
                try:
                    diff = float(str(raw).replace(",", ""))
                except (TypeError, ValueError):
                    continue

                flat = str(name).replace(" ", "").replace("　", "")
                if "合計" in flat or "總計" in flat:
                    official_total = diff      # 直接採用證交所公告的合計
                    continue
                # 「外資及陸資(不含外資自營商)」字串裡也含有「外資自營商」，
                # 所以必須用開頭比對，不能用包含比對，否則外資那列會被誤刪。
                if flat.startswith("外資自營商"):
                    continue      # 已計入自營商，跳過避免重複計算
                if "外資" in flat or "陸資" in flat:
                    buckets["外資"] += diff
                elif "投信" in flat:
                    buckets["投信"] += diff
                elif "自營" in flat:
                    buckets["自營商"] += diff

            if not any(buckets.values()):
                continue

            result = {k: v / 1e8 for k, v in buckets.items()}
            result["合計"] = (
                official_total / 1e8 if official_total is not None else sum(result.values())
            )
            result["date"] = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            return result

    return None


# 不同區間本來就會有不同的資料筆數，門檻寫死 30 會讓「近一月」永遠取不到
MIN_BARS_BY_PERIOD = {"5d": 3, "1mo": 5, "3mo": 15, "6mo": 20}


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_index_history(ticker, period="1y"):
    """指數歷史收盤，給走勢圖用。"""
    min_bars = MIN_BARS_BY_PERIOD.get(period, 30)
    try:
        hist = yf.Ticker(ticker).history(period=period)
        closes = hist["Close"].dropna()
        if len(closes) < min_bars:
            print(f"[index_history] {ticker} {period}: 只有 {len(closes)} 筆，低於門檻 {min_bars}")
            return pd.DataFrame(columns=["date", "close"])
        out = pd.DataFrame(
            {
                "date": pd.Series(closes.index),
                "close": closes.to_numpy(),
                # 區間最高／最低要看盤中價，只用收盤價會低估
                "high": hist["High"].reindex(closes.index).to_numpy(),
                "low": hist["Low"].reindex(closes.index).to_numpy(),
            }
        )
        out["date"] = _normalize_dates(out["date"])
        return out.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    except Exception as e:
        print(f"[index_history] {ticker}: {e}")
        return pd.DataFrame(columns=["date", "close"])
