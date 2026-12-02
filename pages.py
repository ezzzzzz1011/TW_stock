"""
畫面：登入頁、側邊欄與所有功能頁。
資料一律透過 data_api 取得，這裡只負責呈現。
"""

import base64
import json
import math
import re
from bisect import bisect_left
from datetime import datetime
from urllib.parse import quote_plus

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import common
from common import (
    APP_VERSION, ASSET_CATEGORIES, BASIC_INCOME_CAP, COLUMNS_ORDER,
    DIV_CREDIT_CAP, DIV_CREDIT_RATE, DIV_PAY_LAG_DAYS, DIV_SEPARATE_RATE,
    FEE_RATE, NHI_RATE, NHI_THRESHOLD, TAX_CONFIG,
    HTTP_TIMEOUT, YIELD_CHEAP, YIELD_FAIR, back_button, bottom_columns, go_to,
    greeting, shares_for_goal,
    label_spacer, lookup_bracket, preschool_amount, toggle_theme, tw_tz,
)
from data_api import (
    ETF_TYPES, EXCHANGE_NAMES, FINMIND_TOKEN, FINMIND_TOKEN_SOURCE, FINMIND_URL, FUGLE_TOKEN_SOURCE,
    etf_yield_ranking,
    MARKET_GROUPS, analyze_pe_band, annualize, authenticate, clean_code, empty_portfolio,
    fetch_index_history, fetch_institutional_flow, fetch_many,
    fetch_market_turnover, format_market_value,
    generate_user_calendar, get_asset_category, get_cloud_users,
    admin_status, get_market_data, get_safe_data_etf, get_stock_info, get_ttm_eps,
    quote_date_text,
    load_portfolio_from_cloud, load_watchlist_from_cloud, login_lock_remaining,
    quarter_label, register_user, save_portfolio_to_cloud, save_watchlist_to_cloud,
    sum_lots_by_code,
)
import requests

# 主題顏色一律在函式裡用 common.palette() 取成區域變數。
# 不能寫進模組全域變數：所有使用者共用同一個模組，
# 兩個人同時用不同主題時，顏色會互相蓋掉。


# ===================== 小元件 =====================
def zone_color(label):
    """位階的顏色，跟著目前主題（淺色主題用較深的色，白底才看得清楚）。"""
    p = common.palette()
    return {
        "極便宜": p["DOWN_COLOR"],
        "便宜": p["DOWN_COLOR"],
        "合理": p["WARN_COLOR"],
        "昂貴": p["UP_COLOR"],
        "極昂貴": p["UP_COLOR"],
    }[label]


def judge_pe_level(price, zones):
    """
    依五個位階判斷目前股價落在哪一段。
    zones 由 analyze_pe_band 產生，表格也用同一份，判讀與表格才會一致。
    """
    for zone in zones:
        if zone["price_hi"] is None or price <= zone["price_hi"]:
            return zone["label"], zone_color(zone["label"])
    last = zones[-1]["label"]
    return last, zone_color(last)


def _range_text(lo, hi, unit=""):
    """位階表格的區間文字：上下界任一為 None 代表沒有界限。"""
    if lo is None:
        return f"{hi:.2f}{unit} 以下"
    if hi is None:
        return f"高於 {lo:.2f}{unit}"
    return f"{lo:.2f} ~ {hi:.2f}{unit}"

def draw_compact_metric(label, ticker_code):
    _, TEXT_COLOR, _, _, UP_COLOR, DOWN_COLOR, _, _ = _colors()
    p, c, pct = get_market_data(ticker_code)
    if p is None:
        st.markdown(
            f"<div style='text-align:center; opacity:0.5; padding:12px 0;'>{label}<br>暫無資料</div>",
            unsafe_allow_html=True,
        )
        return

    color = UP_COLOR if c >= 0 else DOWN_COLOR
    arrow = "▲" if c >= 0 else "▼"
    val_str, c_str = format_market_value(ticker_code, p, c)

    st.markdown(
        f"""
        <div style="text-align:center; padding:2px 0;">
            <div style="font-size:0.85rem; opacity:0.6; margin-bottom:2px;">{label}</div>
            <div style="font-size:1.6rem; font-weight:bold; margin-bottom:8px;
                        color:{TEXT_COLOR};">{val_str}</div>
            <div style="display:inline-block; background:{color}22; color:{color};
                        padding:2px 10px; border-radius:12px; font-size:0.8rem; font-weight:500;">
                {arrow} 日漲跌 {c_str} ({pct:+.2f}%)
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

def draw_turnover_card():
    """成交金額卡片，樣式與其他指數卡一致。"""
    _, TEXT_COLOR, _, _, UP_COLOR, DOWN_COLOR, _, _ = _colors()
    amount, change, pct, date_txt = fetch_market_turnover()
    if amount is None:
        st.markdown(
            "<div style='text-align:center; opacity:0.5; padding:12px 0;'>"
            "成交金額<br>暫無資料</div>",
            unsafe_allow_html=True,
        )
        return

    color = UP_COLOR if change >= 0 else DOWN_COLOR
    arrow = "▲" if change >= 0 else "▼"
    st.markdown(
        f"""
        <div style="text-align:center; padding:2px 0;">
            <div style="font-size:0.85rem; opacity:0.6; margin-bottom:2px;">
                成交金額（億元）
            </div>
            <div style="font-size:1.6rem; font-weight:bold; margin-bottom:8px;
                        color:{TEXT_COLOR};">{amount:,.0f}</div>
            <div style="display:inline-block; background:{color}22; color:{color};
                        padding:2px 10px; border-radius:12px; font-size:0.8rem; font-weight:500;">
                {arrow} 較前日 {change:+,.0f} ({pct:+.1f}%)
            </div>
            <div style="font-size:0.7rem; opacity:0.5; margin-top:4px;">
                {date_txt}　含鉅額與盤後
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

# ===================== 登入頁 =====================
def describe_finmind_token():
    """
    解出 FinMind token 裡的身分資訊，用來確認 Secrets 放的是哪一把。
    只顯示 user_id 與 token_version，不顯示 token 本身。
    """
    if not FINMIND_TOKEN:
        return "未設定"
    try:
        payload = FINMIND_TOKEN.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        info = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return "⚠️ 格式損毀，解不出內容（這把一定會被拒絕）"

    user = info.get("user_id") or info.get("usersid") or "?"
    version = info.get("token_version")
    version_txt = "未知（舊格式）" if version is None else str(version)
    return f"user_id={user}，token_version={version_txt}"


def login_ui():
    SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, _, _, _, _, _ = _colors()
    st.markdown(
        f"""
        <div style="max-width: 400px; margin: 40px auto 20px auto; padding: 25px;
                    background-color: {SECONDARY_BG}; border-radius: 15px;
                    border: 1px solid {BORDER_COLOR};
                    box-shadow: 0 4px 12px rgba(0,0,0,0.1); text-align: center;">
            <h2 style="margin: 0; color: {TEXT_COLOR} !important; font-size: 24px;">台股個股/ETF查詢</h2>
            <p style="color: {TEXT_COLOR} !important; opacity: 0.7; margin-top: 8px;
                      margin-bottom: 0; font-size: 14px;">Ez開發 - 投資助手系統</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    _, col_theme, _ = st.columns([1, 1.2, 1])
    with col_theme:
        btn_label = "切換淺色模式" if common.current_theme() == "dark" else "切換深色模式"
        if st.button(btn_label, width="stretch", key="login_theme_toggle"):
            toggle_theme()
            st.rerun()

    _, col2, _ = st.columns([1, 1.2, 1])
    with col2:
        user_db = get_cloud_users()
        tab_login, tab_reg = st.tabs(["帳號登入", "新用戶註冊"])

        with tab_login:
            # 包成 form，在密碼欄按 Enter 就能直接登入
            with st.form("login_form"):
                u_id = st.text_input("帳號名稱", key="l_user", placeholder="請輸入帳號")
                u_pw = st.text_input("存取密碼", type="password", key="l_pw", placeholder="請輸入密碼")
                login_submitted = st.form_submit_button(
                    "確認登入", width="stretch", type="primary"
                )

            if login_submitted:
                if authenticate(u_id.strip(), u_pw):
                    st.session_state.logged_in = True
                    st.session_state.current_user = u_id.strip()
                    st.session_state.portfolio = load_portfolio_from_cloud(u_id.strip())
                    st.session_state.watchlist = None
                    st.session_state.page = "welcome"
                    st.rerun()
                else:
                    remaining = login_lock_remaining(u_id.strip())
                    if remaining > 0:
                        st.error(
                            f"這個帳號登入失敗次數過多，請 {math.ceil(remaining / 60)} 分鐘後再試。"
                        )
                    else:
                        st.error("帳號或密碼不正確")

        with tab_reg:
            st.info("註冊資料將儲存於雲端，重啟系統不會遺失。")
            with st.form("register_form"):
                new_u = st.text_input("設定帳號", key="r_user").strip()
                new_p = st.text_input("設定密碼", type="password", key="r_pw")
                confirm_p = st.text_input("確認密碼", type="password", key="r_confirm")
                reg_submitted = st.form_submit_button("提交註冊", width="stretch")

            if reg_submitted:
                if new_u in user_db:
                    st.warning("帳號已存在")
                elif new_p != confirm_p:
                    st.error("密碼不一致")
                elif len(new_u) < 2 or len(new_p) < 4:
                    st.error("長度不足 (帳號需2字元, 密碼需4字元)")
                else:
                    try:
                        register_user(new_u, new_p)   # 只存雜湊，並清掉帳號快取
                        save_portfolio_to_cloud(new_u, empty_portfolio())
                        st.success("註冊成功！請切換至登入分頁。")
                    except Exception as e:
                        st.error(f"註冊失敗：{e}")


# ===================== 側邊欄與路由 =====================
def _colors():
    """
    目前主題的顏色。每個畫面函式開頭取成區域變數，不能放模組全域（多人同時使用會互相蓋掉）。
    回傳：(次要底色, 文字, 框線, 圓環軌道, 上漲紅, 下跌綠, 警示琥珀, 強調藍)
    """
    p = common.palette()
    return (
        p["SECONDARY_BG"], p["TEXT_COLOR"], p["BORDER_COLOR"], p["TRACK_COLOR"],
        p["UP_COLOR"], p["DOWN_COLOR"], p["WARN_COLOR"], p["ACCENT_COLOR"],
    )


def render():
    """每次 rerun 由 testapp.py 呼叫：先畫側邊欄，再依 st.session_state.page 畫對應的頁面。"""
    page = st.session_state.page
    render_sidebar(page)

    # 記下這次畫的是哪一頁；下一次執行時 testapp 用它判斷是不是「換頁」（見 common.inject_css）
    st.session_state["_last_rendered_page"] = page
    PAGES.get(page, page_not_found)()


def render_sidebar(page):
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    TOOLBOX_PAGES = {"home", "stock_query", "etf_query", "pk_tool", "portfolio", "market_index", "etf_rank",
                     "dividend_goal"}
    with st.sidebar:
        st.write(f"👤 當前使用者: **{st.session_state.current_user}**")

        nav_items = [
            ("⭐ 我的關注清單", "watchlist", {"watchlist"}),
            ("🚀 台股查詢", "home", TOOLBOX_PAGES),
            ("📝 股利報稅", "tax_calc", {"tax_calc"}),
        ]
        for label, target, active_pages in nav_items:
            is_active = page in active_pages
            if st.button(
                label,
                width="stretch",
                type="primary" if is_active else "secondary",
                key=f"nav_{target}",
            ):
                go_to(target)

        st.markdown(f"<hr style='margin:10px 0; border-color:{BORDER_COLOR};'>", unsafe_allow_html=True)

        theme_btn_label = "切換淺色模式" if common.current_theme() == "dark" else "切換深色模式"
        if st.button(theme_btn_label, width="stretch"):
            toggle_theme()
            st.rerun()

        st.markdown(f"<hr style='margin:10px 0; border-color:{BORDER_COLOR};'>", unsafe_allow_html=True)

        if st.button("登出系統", width="stretch"):
            for k in ("logged_in", "current_user", "portfolio", "watchlist", "data"):
                st.session_state[k] = False if k == "logged_in" else None
            # 一併清掉殘留的元件狀態，避免下一位使用者看到上一位的資料
            for k in ("etf_symbol_input", "portfolio_editor", "pf_result", "pf_calendar",
                      "goal_base", "goal_load_msg"):
                st.session_state.pop(k, None)
            # 存股目標的持股表格換新 key，下一位使用者看到的是預設內容，不是上一位帶入的持股
            for k in [k for k in st.session_state if str(k).startswith("goal_holdings_")]:
                st.session_state.pop(k, None)
            st.session_state.goal_editor_ver = st.session_state.get("goal_editor_ver", 0) + 1
            st.session_state.page = "welcome"
            st.rerun()

        st.markdown("<br>", unsafe_allow_html=True)

        with st.expander("資料來源診斷", expanded=False):
            st.caption(f"程式版本：{APP_VERSION}")
            st.caption(
                f"FinMind token：{FINMIND_TOKEN_SOURCE}"
                f"　|　Fugle token：{FUGLE_TOKEN_SOURCE}"
            )
            st.caption(f"FinMind 身分：{describe_finmind_token()}")
            if st.button("測試 FinMind 連線", width="stretch", key="diag_finmind"):
                try:
                    res = requests.get(
                        FINMIND_URL,
                        params={
                            "dataset": "TaiwanStockFinancialStatements",
                            "data_id": "2330",
                            "start_date": "2025-01-01",
                            "token": FINMIND_TOKEN,
                        },
                        timeout=HTTP_TIMEOUT,
                    )
                    payload = res.json()
                    if payload.get("msg") == "success" and payload.get("data"):
                        st.success(f"連線正常，取得 {len(payload['data'])} 筆資料")
                    else:
                        st.error(f"{payload.get('msg') or '無回傳訊息'}")
                except Exception as e:
                    st.error(f"{e}")

            # 這會清掉「所有使用者」共用的快取，只開放給 Secrets 裡設定的管理員
            admin_ok, admin_reason = admin_status(st.session_state.current_user)
            st.caption(f"管理員權限：{admin_reason}")
            if admin_ok:
                if st.button("清除全站資料快取", width="stretch", key="diag_clear"):
                    st.cache_data.clear()
                    st.success("已清除，請重新查詢一次。")

        st.markdown("<br>", unsafe_allow_html=True)
        st.caption("本系統數據僅供參考，不構成投資建議，投資人請審慎評估風險並自負盈虧。")


def page_welcome():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    user = st.session_state.current_user
    st.markdown(f"## {greeting()}，{user}")
    st.caption(datetime.now(tw_tz).strftime("台北時間 %Y-%m-%d %H:%M"))
    st.divider()

    st.markdown("#### 市場快照")
    snapshot = [("台股加權", "^TWII"), ("S&P 500", "^GSPC"), ("美元/台幣", "TWD=X")]
    for col, (label, ticker) in zip(st.columns(3), snapshot):
        with col:
            with st.container(border=True):
                draw_compact_metric(label, ticker)

    st.markdown("#### 關注清單")
    if st.session_state.watchlist is None:
        st.session_state.watchlist = load_watchlist_from_cloud(user)

    preview = st.session_state.watchlist[:5]
    if not preview:
        st.caption("還沒有關注任何標的。")
    else:
        with st.spinner("讀取關注清單報價..."):
            quotes = fetch_many(preview, get_stock_info)
        for col, code in zip(st.columns(len(preview)), preview):
            info = quotes.get(code)
            with col:
                if info:
                    color = UP_COLOR if info["change"] >= 0 else DOWN_COLOR
                    body = (
                        f"<div class='dash-value' style='color:{color};'>{info['price']:.2f}</div>"
                        f"<div style='color:{color}; font-size:0.85rem;'>"
                        f"{info['change']:+.2f} ({info['pct']:+.2f}%)</div>"
                    )
                    label_text = f"{code}　{info['name']}"
                else:
                    body = "<div class='dash-value' style='opacity:0.4;'>－</div>"
                    label_text = code
                st.markdown(
                    f"<div class='dash-card'><div class='dash-label'>{label_text}</div>{body}</div>",
                    unsafe_allow_html=True,
                )
        if len(st.session_state.watchlist) > len(preview):
            st.caption(f"僅顯示前 {len(preview)} 檔，共 {len(st.session_state.watchlist)} 檔。")

    st.divider()
    st.markdown("#### 快速前往")
    shortcuts = [
        ("📈 個股分析", "stock_query"),
        ("📊 ETF 分析", "etf_query"),
        ("💼 我的資產", "portfolio"),
        ("📝 股利報稅", "tax_calc"),
    ]
    for col, (label, target) in zip(st.columns(4), shortcuts):
        with col:
            if st.button(label, width="stretch", key=f"quick_{target}"):
                go_to(target)

# ------------------------------------------------------------------
# 工具箱
# ------------------------------------------------------------------


def page_home():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("<h3 style='opacity:0.7;'>請選擇功能進入：</h3>", unsafe_allow_html=True)
    st.divider()

    features = [
        ("📈 個股分析", "個股查詢與估價", "進入個股分析", "stock_query"),
        ("📊 ETF 分析", "ETF 試算與規劃", "進入 ETF 分析", "etf_query"),
        ("⚔️ ETF 對比", "ETF 對比工具", "進入對比工具", "pk_tool"),
        ("💼 我的資產", "個人投資組合", "進入我的資產", "portfolio"),
        ("🌐 大盤指數", "市場整體趨勢與氣氛", "進入大盤指數", "market_index"),
        ("💹 殖利率排行", "全部 ETF 殖利率排名", "進入殖利率排行", "etf_rank"),
        ("🎯 存股目標", "月領多少要買幾張、存幾年", "進入存股目標計算機", "dividend_goal"),
    ]

    # 每列 3 張卡片：6 張擠在一列會太窄
    for row_start in range(0, len(features), 3):
        for col, (title, desc, btn, target) in zip(st.columns(3), features[row_start:row_start + 3]):
            with col:
                st.markdown(
                    f'<div class="feature-card"><div class="feature-title">{title}</div>'
                    f'<div class="feature-desc">{desc}</div></div>',
                    unsafe_allow_html=True,
                )
                if st.button(btn, width="stretch", type="primary", key=f"btn_{target}"):
                    go_to(target)

# ------------------------------------------------------------------
# 關注清單
# ------------------------------------------------------------------


def page_watchlist():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    st.title("我的關注清單")

    if st.session_state.watchlist is None:
        st.session_state.watchlist = load_watchlist_from_cloud(st.session_state.current_user)

    col_add, col_btn, col_refresh = st.columns([3, 1, 1])
    with col_add:
        new_code = st.text_input(
            "新增代碼", placeholder="例如：2330 或 00919", label_visibility="collapsed"
        )
    with col_btn:
        add_clicked = st.button("加入", width="stretch", type="primary")
    with col_refresh:
        refresh_clicked = st.button("更新報價", width="stretch")

    if add_clicked:
        code = clean_code(new_code)
        if not code:
            st.warning("請先輸入代碼。")
        elif code in st.session_state.watchlist:
            st.info(f"{code} 已經在清單中了。")
        elif get_stock_info(code) is None:
            st.error(f"查無 {code} 的報價，請確認代碼。")
        else:
            st.session_state.watchlist.append(code)
            save_watchlist_to_cloud(st.session_state.current_user, st.session_state.watchlist)
            st.rerun()

    if refresh_clicked:
        get_stock_info.clear()
        st.rerun()

    st.divider()

    if not st.session_state.watchlist:
        st.info("清單目前是空的，從上方加入第一檔股票吧。")
    else:
        with st.spinner("同步最新報價中..."):
            quotes = fetch_many(st.session_state.watchlist, get_stock_info)

        header = st.columns([2, 3, 2, 2, 1, 1])
        for col, text in zip(header, ["代碼", "名稱", "現價", "漲跌", "", ""]):
            col.markdown(f"**{text}**")

        removed = None
        for code in st.session_state.watchlist:
            info = quotes.get(code)
            c1, c2, c3, c4, c5, c6 = st.columns([2, 3, 2, 2, 1, 1])
            c1.write(code)
            if info:
                color = UP_COLOR if info["change"] >= 0 else DOWN_COLOR
                c2.write(info["name"])
                c3.markdown(
                    f"<span style='color:{color}; font-weight:bold;'>{info['price']:.2f}</span>",
                    unsafe_allow_html=True,
                )
                c4.markdown(
                    f"<span style='color:{color};'>{info['change']:+.2f} ({info['pct']:+.2f}%)</span>",
                    unsafe_allow_html=True,
                )
            else:
                c2.write("－")
                c3.write("查無報價")
                c4.write("－")
            if c5.button("📈", key=f"ana_{code}", help=f"以 ETF 分析檢視 {code}"):
                st.session_state.etf_symbol_input = code
                with st.spinner(f"分析 {code} 中..."):
                    st.session_state.data = get_safe_data_etf(code)
                go_to("etf_query")
            if c6.button("🗑️", key=f"del_{code}", help=f"移除 {code}"):
                removed = code

        if removed:
            st.session_state.watchlist = [c for c in st.session_state.watchlist if c != removed]
            save_watchlist_to_cloud(st.session_state.current_user, st.session_state.watchlist)
            st.rerun()

        st.caption(f"共 {len(st.session_state.watchlist)} 檔")

# ------------------------------------------------------------------
# 個股分析
# ------------------------------------------------------------------


def page_stock_query():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()
    st.title("台股自動估價系統 (個股)")

    main_col, side_col = st.columns([8, 4])

    with main_col:
        (c_code, c_years), _ = bottom_columns([3, 1])
        with c_code:
            stock_code = st.text_input("請輸入台股代碼 (例如: 2330)")
        with c_years:
            band_years = st.selectbox("歷史取樣年數", [3, 5, 10], index=1)

        if stock_code:
            info = get_stock_info(stock_code)

            if info is None:
                st.error("查無此代碼的報價，請確認輸入是否正確。")
            else:
                current_price = info["price"]

                # ---------- 報價區 ----------
                (col_title, col_btn), _ = bottom_columns([3, 1])
                with col_title:
                    st.markdown(f"## {info['name']}")
                with col_btn:
                    st.link_button(
                        "找公司官網",
                        # 名稱要編碼，含 & 或空白等符號時連結才不會壞掉
                        "https://www.google.com/search?q="
                        + quote_plus(f"{info['name']} 公司官網"),
                        width="stretch",
                    )

                st.markdown(
                    f"<div class='date-text'>資料日期：{quote_date_text(info)}</div>",
                    unsafe_allow_html=True,
                )

                cp1, cp2 = st.columns([2, 1])
                with cp1:
                    color = (
                        UP_COLOR if info["change"] > 0
                        else DOWN_COLOR if info["change"] < 0
                        else TEXT_COLOR
                    )
                    st.markdown(
                        f"<div class='metric-val' style='color:{color}'>{current_price:.2f}</div>",
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        f"<span style='color:{color}; font-weight:bold; font-size:1.5rem;'>"
                        f"{info['change']:+.2f} ({info['pct']:+.2f}%)</span>",
                        unsafe_allow_html=True,
                    )
                with cp2:
                    st.caption("今日行情細節")
                    st.write(f"最高: {info['high']:.2f} / 最低: {info['low']:.2f}")
                    st.write(f"開盤: {info['open']:.2f} / 總量: {info['vol_lots']:,} 張")

                st.divider()

                # ---------- 估值位階（主要結論） ----------
                st.subheader("估值位階參考")

                with st.spinner("分析歷史本益比中..."):
                    try:
                        band = analyze_pe_band(stock_code, band_years)
                    except Exception as e:
                        band = {
                            "success": False,
                            "symbol": clean_code(stock_code),
                            "msg": f"分析過程發生錯誤：{e}",
                        }

                if not band.get("success"):
                    st.warning(f"無法自動估價：{band.get('msg', '原因不明')}")
                else:
                    for msg in band["warnings"]:
                        st.warning(f"{msg}")

                    eps_now = band["current_eps"]
                    zones = band["zones"]
                    price_fair = band["price_fair"]
                    # 判讀、本益比、歷史位階都用同一個即時股價計算
                    rec, rec_color = judge_pe_level(current_price, zones)
                    current_pe = current_price / eps_now
                    pe_values = band["pe_values"]
                    percentile = bisect_left(pe_values, current_pe) / len(pe_values) * 100

                    st.markdown(
                        f"""
                        <div class='calc-box' style='display:flex; flex-wrap:wrap;
                             align-items:center; justify-content:space-between; gap:12px;'>
                            <div>
                                <div style='opacity:0.7; font-size:0.9rem;'>系統判讀</div>
                                <div style='font-size:1.8rem; font-weight:bold; color:{rec_color};'>{rec}</div>
                                <div style='opacity:0.6; font-size:0.85rem;'>
                                    歷史位階 {percentile:.0f}%（越低越便宜）
                                </div>
                            </div>
                            <div style='text-align:right;'>
                                <div style='opacity:0.7; font-size:0.9rem;'>
                                    合理價（中位數 {band['pe_fair']:.1f} 倍）
                                </div>
                                <div class='highlight-val'>{price_fair:.2f}</div>
                            </div>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )

                    rows_html = ""
                    for zone in zones:
                        lo, hi = zone["pct_lo"], zone["pct_hi"]
                        if lo is None:
                            pct_txt = f"歷史 {hi}% 以下"
                        elif hi is None:
                            pct_txt = f"歷史 {lo}% 以上"
                        else:
                            pct_txt = f"歷史 {lo}~{hi}%"
                        pe_txt = _range_text(zone["pe_lo"], zone["pe_hi"], " 倍")
                        price_txt = _range_text(zone["price_lo"], zone["price_hi"])

                        # 用完全相等比對；endswith 會讓「極便宜」同時標亮「便宜」
                        hit = (
                            "background-color: rgba(255,188,75,0.15);"
                            if rec == zone["label"] else ""
                        )
                        rows_html += (
                            f"<tr style='{hit}'><td>{zone['label']} ({pct_txt})</td>"
                            f"<td>{pe_txt}</td><td>{price_txt}</td></tr>"
                        )

                    st.markdown(
                        f"""
                        <table class="styled-table">
                            <thead><tr><th>估值位階</th><th>本益比區間</th><th>股價區間</th></tr></thead>
                            <tbody>{rows_html}</tbody>
                        </table>
                        """,
                        unsafe_allow_html=True,
                    )

                    stat1, stat2, stat3 = st.columns(3)
                    stat1.metric("近四季 EPS", f"{eps_now:.2f}")
                    stat2.metric("目前本益比", f"{current_pe:.1f} 倍")
                    stat3.metric(
                        "距合理價",
                        f"{(price_fair / current_price - 1) * 100:+.1f}%"
                        if current_price > 0 else "－",
                    )

                    # EPS 明細
                    eps_detail = get_ttm_eps(stock_code)
                    if eps_detail.get("success"):
                        source_tag = (
                            f"{EXCHANGE_NAMES[eps_detail['source']]} OpenAPI"
                            if eps_detail.get("source") in EXCHANGE_NAMES else "FinMind 財報"
                        )
                        with st.expander(f"EPS 來源：{source_tag}（{eps_detail['period']}）"):
                            st.caption(eps_detail["method"])
                            if eps_detail["quarters"]:
                                st.dataframe(
                                    pd.DataFrame(
                                        [
                                            {
                                                "季別": quarter_label(q["date"]),
                                                "財報日期": q["date"],
                                                "單季 EPS": round(q["eps"], 2),
                                                "稅後淨利 (千元)": (
                                                    f"{q['net_income']:,.0f}"
                                                    if q.get("net_income") is not None
                                                    else "－"
                                                ),
                                            }
                                            for q in eps_detail["quarters"]
                                        ]
                                    ),
                                    width="stretch",
                                    hide_index=True,
                                )
                            if eps_detail.get("adjusted"):
                                st.info(
                                    f"期間內有配股／增資。四季 EPS 直接相加為 "
                                    f"**{eps_detail['naive_sum']:.2f}**，還原加權平均股數後為 "
                                    f"**{eps_detail['ttm_eps']:.2f}**，系統採用後者。"
                                )

                    # ---------- 河流圖 ----------
                    st.divider()
                    st.subheader("本益比河流圖")

                    chart_df = band["chart"].copy()
                    for line in band["lines"]:
                        chart_df[f"{line['pct']}% 線 {line['pe']:.1f}x"] = chart_df["eps"] * line["pe"]
                    chart_df = chart_df.rename(columns={"close": "股價"}).drop(columns=["eps"])

                    fig = px.line(
                        chart_df,
                        x="date",
                        y=[c for c in chart_df.columns if c != "date"],
                        color_discrete_sequence=[
                            TEXT_COLOR,      # 股價
                            "#1a9850",       # 10% 線（極便宜／便宜分界）
                            "#91cf60",       # 30% 線（便宜／合理分界）
                            "#ffbc4b",       # 50% 線（合理價）
                            "#fc8d59",       # 70% 線（合理／昂貴分界）
                            "#d73027",       # 90% 線（昂貴／極昂貴分界）
                        ],
                    )
                    fig.update_layout(
                        paper_bgcolor="rgba(0,0,0,0)",
                        plot_bgcolor="rgba(0,0,0,0)",
                        font_color=TEXT_COLOR,
                        legend_title_text="",
                        legend=dict(orientation="h", y=-0.2),
                        xaxis_title="",
                        yaxis_title="股價",
                        margin=dict(t=20),
                    )
                    st.plotly_chart(common.style_plotly(fig), width="stretch", theme=None, key="pe_river")

                    st.caption(
                        f"取樣 {band['sample_start']} ~ {band['sample_end']}"
                        f" · {band['sample_days']} 個交易日"
                    )
                    # 上市未滿 N 年或早年財報缺漏時，實際涵蓋期間會比選的短，要讓使用者知道
                    if band["covered_years"] < band["years"] - 0.5:
                        st.caption(
                            f"※ 選擇近 {band['years']} 年，但可用資料只涵蓋約 "
                            f"{band['covered_years']:.1f} 年（上市時間較短或早年財報缺漏）。"
                        )

                # ---------- 進階：手動試算 ----------
                st.divider()
                with st.expander("自訂本益比試算", expanded=not band.get("success")):
                    default_eps = float(band["current_eps"]) if band.get("success") else 10.0
                    default_pe = float(round(band["pe_fair"], 1)) if band.get("success") else 15.0

                    m_col1, m_col2 = st.columns(2)
                    with m_col1:
                        manual_eps = st.number_input(
                            "EPS (近4季累積)", min_value=0.01, step=0.1, value=max(0.01, default_eps)
                        )
                    with m_col2:
                        manual_pe = st.number_input(
                            "自訂本益比 (PE)", min_value=0.1, step=0.5, value=default_pe
                        )

                    manual_price = manual_eps * manual_pe
                    st.markdown(
                        f"<div class='calc-box'>換算股價："
                        f"<span class='highlight-val'>{manual_price:.2f}</span></div>",
                        unsafe_allow_html=True,
                    )
                    if current_price <= manual_price:
                        st.success(f"目前股價 {current_price:.2f} 低於此假設下的參考價")
                    else:
                        st.warning(f"目前股價 {current_price:.2f} 高於此假設下的參考價")

    with side_col:
        st.write("### 說明")
        st.caption("輸入代碼即可，系統自動抓取近四季 EPS 與歷史本益比。")
        st.divider()
        st.warning("不適用景氣循環股（航運、鋼鐵、記憶體）與獲利不穩的公司。")


def page_etf_query():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    st.title("ETF 專用")
    main_col, side_col = st.columns([8, 4])

    with main_col:
        st.markdown("### 查詢設定")
        if "etf_symbol_input" not in st.session_state:
            st.session_state.etf_symbol_input = ""

        # 包成 form，在代號欄按 Enter 就會直接查詢
        with st.form("etf_query_form"):
            (input_c1, input_c2), need_spacer = bottom_columns([3, 1])
            with input_c1:
                st.text_input("ETF 代號", key="etf_symbol_input", placeholder="例如: 00919")
            with input_c2:
                if need_spacer:
                    label_spacer()
                etf_submitted = st.form_submit_button(
                    "開始計算", type="primary", width="stretch"
                )

        if etf_submitted:
            symbol_input = clean_code(st.session_state.etf_symbol_input)
            if symbol_input:
                with st.spinner("抓取數據中..."):
                    st.session_state.data = get_safe_data_etf(symbol_input)
            else:
                st.warning("請先輸入 ETF 代號。")

        if st.session_state.data:
            if not st.session_state.data.get("success"):
                st.error(f"查詢失敗：{st.session_state.data.get('msg')}")
            else:
                d = st.session_state.data
                m_color = UP_COLOR if d["change"] >= 0 else DOWN_COLOR

                st.markdown(
                    f"## {d['name']} <small style='font-size:1rem; opacity:0.6;'>"
                    f"(偵測為{d['freq_label']}配息)</small>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"<div class='date-text'>資料日期：{d.get('last_date')}</div>",
                    unsafe_allow_html=True,
                )

                info_c1, info_c2 = st.columns([2, 1])
                with info_c1:
                    st.markdown(
                        f"<div class='metric-val' style='color:{m_color}'>{d['price']:.2f}</div>",
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        f"<span style='color:{m_color}; font-weight:bold; font-size:1.5rem;'>"
                        f"{d['change']:+.2f} ({d['pct']:+.2f}%)</span>",
                        unsafe_allow_html=True,
                    )
                with info_c2:
                    st.caption("今日行情細節")
                    st.write(f"最高: {d['high']:.2f} / 最低: {d['low']:.2f}")
                    st.write(f"開盤: {d['open']:.2f} / 總量: {d['vol_lots']:,} 張")

                st.divider()
                st.subheader("歷史配息參考")

                freq_map = {"月配": 12, "季配": 4, "半年配": 2, "年配": 1}
                sys_freq_name = f"{d['freq_label']}配"
                sys_index = list(freq_map).index(sys_freq_name) if sys_freq_name in freq_map else 3

                user_freq = st.selectbox("自訂/修正配息頻率：", list(freq_map), index=sys_index)
                # 只用區域變數，不去改動快取回來的字典
                multiplier = freq_map[user_freq]
                freq_label = user_freq.replace("配", "")

                e_cols = st.columns(4)
                labels = ["最新", "前一", "前二", "前三"]
                # 刻意不指定 key：換一檔 ETF 時，輸入框才會跟著帶入新的配息值
                divs = [
                    e_cols[i].number_input(labels[i], value=float(d["raw_divs"][i]), format="%.3f")
                    for i in range(4)
                ]
                d1 = divs[0]

                avg_annual = annualize(divs, multiplier)
                real_yield = (avg_annual / d["price"]) * 100 if d["price"] > 0 else 0

                stat_c1, stat_c2 = st.columns(2)
                with stat_c1:
                    st.caption(f"預估年配息 (系統以{freq_label}配計算)")
                    st.markdown(f"<div class='highlight-val'>{avg_annual:.2f}</div>", unsafe_allow_html=True)
                with stat_c2:
                    st.caption("實質殖利率")
                    st.markdown(f"<div class='highlight-val'>{real_yield:.2f}%</div>", unsafe_allow_html=True)
                # 說明年配息是怎麼推估的（與 annualize 的算法一致），避免誤認為去年實際配發金額
                method_txt = {
                    1: "以最新一次配息作為年配息",
                    2: "以最近 2 次配息加總",
                    4: "以最近 4 次配息加總",
                }.get(multiplier, f"以最近 4 次配息的平均 × {multiplier} 次推估")
                st.caption(
                    f"※ 預估年配息{method_txt}，反映最近的配息水準，"
                    "可能與過去一年實際領到的金額不同。"
                )

                st.divider()
                st.subheader("估值位階參考")

                p_cheap = avg_annual / YIELD_CHEAP if avg_annual > 0 else 0
                p_fair = avg_annual / YIELD_FAIR if avg_annual > 0 else 0

                if avg_annual <= 0:
                    rec = "無配息資料，無法評估"
                elif d["price"] <= p_cheap:
                    rec = "便宜買入"
                elif d["price"] <= p_fair:
                    rec = "合理持有"
                else:
                    rec = "昂貴不建議"

                st.markdown(f"<div class='calc-box'>系統建議：<b>{rec}</b></div>", unsafe_allow_html=True)

                # 三段區間彼此連續，與上方建議使用同一組門檻
                st.markdown(
                    f"""
                    <table class="styled-table">
                        <thead><tr><th>估值位階</th><th>建議價格參考</th></tr></thead>
                        <tbody>
                            <tr><td>便宜價 (殖利率 10%)</td><td>{p_cheap:.2f} 以下</td></tr>
                            <tr><td>合理價 (殖利率 7%)</td><td>{p_cheap:.2f} ~ {p_fair:.2f}</td></tr>
                            <tr><td>昂貴價</td><td>高於 {p_fair:.2f}</td></tr>
                        </tbody>
                    </table>
                    """,
                    unsafe_allow_html=True,
                )

                st.divider()
                st.subheader("持有張數試算 (含稅費)")
                ratio_54c = st.slider("54C 股利佔比 (%)", 0, 100, 40)
                calc_c1, _ = st.columns([1, 2])
                with calc_c1:
                    hold_lots = st.number_input("持有張數", min_value=0, value=10, step=1)

                total_shares = hold_lots * 1000
                total_raw = total_shares * d1
                div_54c_part = total_raw * (ratio_54c / 100)
                nhi_amt = div_54c_part * NHI_RATE if div_54c_part >= NHI_THRESHOLD else 0
                net_per_period = total_raw - nhi_amt

                st.markdown(
                    f"""
                    <div class="calc-box">
                        預估總投入: {total_shares * d['price'] * (1 + FEE_RATE):,.0f} 元<br>
                        每{freq_label}總配息: {total_raw:,.0f} 元<br>
                        <span style="color:{UP_COLOR};">└ 二代健保扣費: -{nhi_amt:,.0f} 元</span><br>
                        <b>每{freq_label}實領金額: {net_per_period:,.0f} 元</b>
                        <hr style="border:0.5px solid {BORDER_COLOR};">
                        一年累計實領: {net_per_period * multiplier:,.0f} 元
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                st.caption(f"※ 二代健保：費率 {NHI_RATE:.2%}，單次給付達 {NHI_THRESHOLD:,} 元起扣")

                st.divider()
                st.subheader("存股未來財富試算")

                f_col0, f_col1, f_col2, f_col3 = st.columns(4)
                with f_col0:
                    custom_initial = st.number_input("初始投入總金額 (元)", min_value=0, value=3_000_000, step=100_000)
                with f_col1:
                    custom_monthly = st.number_input("每月預計投入 (元)", min_value=0, value=0, step=1000)
                with f_col2:
                    custom_withdraw = st.number_input("每月預計領出 (元)", min_value=0, value=0, step=1000)
                with f_col3:
                    custom_yield = st.number_input("自訂年化殖利率 (%)", value=round(real_yield, 2), step=0.1)

                st.write("")
                custom_years = st.slider("目標投入年數", 1, 40, 10)

                r = (custom_yield / 100) / 12
                n = custom_years * 12
                net_monthly = custom_monthly - custom_withdraw

                if r > 0:
                    fv = custom_initial * ((1 + r) ** n) + net_monthly * (((1 + r) ** n - 1) / r) * (1 + r)
                else:
                    fv = custom_initial + net_monthly * n
                fv = max(0, fv)

                total_invested = custom_initial + custom_monthly * n
                total_withdrawn = custom_withdraw * n
                growth_ratio = (fv + total_withdrawn) / total_invested if total_invested > 0 else 0
                monthly_passive = (fv * (custom_yield / 100)) / 12

                st.markdown(
                    f"""
                    <div class="calc-box" style="border:2px solid {BORDER_COLOR}; padding:25px;">
                        <div style="font-size:3.2rem; font-weight:bold; color:{TEXT_COLOR};">
                            $ {fv:,.0f} <small style="font-size:1.2rem;">元</small>
                        </div>
                        <hr style="border:0.5px solid {BORDER_COLOR};">
                        <p style="font-size:1rem; color:{TEXT_COLOR}; line-height:1.8;">
                            累積投入本金: <b>{total_invested:,.0f}</b> 元 |
                            期間累計領出: <b style="color:{UP_COLOR};">{total_withdrawn:,.0f}</b> 元 |
                            整體資產成長: <b>{growth_ratio:.2f}</b> 倍<br>
                            <span style="color:{DOWN_COLOR}; font-weight:bold;">
                                期滿後每月預計被動收入 (不扣本金): {monthly_passive:,.0f} 元
                            </span>
                        </p>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

    with side_col:
        st.write("### 說明")
        st.caption("輸入代號後點擊開始計算，配息欄位可手動修改。")

# ------------------------------------------------------------------
# ETF 對比
# ------------------------------------------------------------------


def page_pk_tool():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    st.title("ETF 對比工具")

    col_in1, col_in2 = st.columns(2)
    with col_in1:
        code1 = clean_code(st.text_input("輸入代碼 A", value="00919"))
    with col_in2:
        code2 = clean_code(st.text_input("輸入代碼 B", value="00918"))

    if st.button("開始對比"):
        with st.spinner("抓取對比數據中..."):
            fetched = fetch_many([code1, code2], get_safe_data_etf)
            r1, r2 = fetched.get(code1), fetched.get(code2)

        if r1 and r2 and r1["success"] and r2["success"]:
            st.divider()
            analysis = []
            for r in (r1, r2):
                avg_annual = annualize(r["raw_divs"], r["multiplier"])
                real_yield = (avg_annual / r["price"]) * 100 if r["price"] > 0 else 0
                analysis.append({"annual_div": avg_annual, "yield": real_yield})

            for col, r in zip(st.columns(2), (r1, r2)):
                with col:
                    color = UP_COLOR if r["change"] >= 0 else DOWN_COLOR
                    st.markdown(
                        f"""
                        <div class="pk-card">
                            <h3>{r['name']}</h3>
                            <h2 style="color:{color}">{r['price']:.2f}</h2>
                            <p>{r['change']:+.2f} ({r['pct']:+.2f}%)</p>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )

            st.table(
                pd.DataFrame(
                    {
                        "指標項目": ["目前價格", "當前漲幅", "配息頻率", "預估年配息", "實質殖利率"],
                        code1: [
                            f"{r1['price']:.2f}",
                            f"{r1['pct']:.2f}%",
                            r1["freq_label"],
                            f"{analysis[0]['annual_div']:.2f}",
                            f"{analysis[0]['yield']:.2f}%",
                        ],
                        code2: [
                            f"{r2['price']:.2f}",
                            f"{r2['pct']:.2f}%",
                            r2["freq_label"],
                            f"{analysis[1]['annual_div']:.2f}",
                            f"{analysis[1]['yield']:.2f}%",
                        ],
                    }
                )
            )
        else:
            st.error("查無資料，請確認代碼是否輸入正確。")

# ------------------------------------------------------------------
# 我的資產
# ------------------------------------------------------------------


def page_portfolio():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    st.title(f"{st.session_state.current_user} 的投資組合")

    # --- 資料校準 ---
    if st.session_state.portfolio is not None:
        df = st.session_state.portfolio.copy()
        for col in COLUMNS_ORDER:
            if col not in df.columns:
                df[col] = None if col == "張數" else ""
        df["張數"] = pd.to_numeric(df["張數"], errors="coerce")
        st.session_state.portfolio = df[COLUMNS_ORDER]

    if st.session_state.portfolio is None or len(st.session_state.portfolio) == 0:
        st.session_state.portfolio = empty_portfolio()

    st.markdown("### 編輯投資清單")
    edited_df = st.data_editor(
        st.session_state.portfolio[COLUMNS_ORDER],
        column_config={
            "代碼": st.column_config.TextColumn("代碼"),
            "名稱": st.column_config.TextColumn("名稱"),
            "張數": st.column_config.NumberColumn("張數", format="%.3f"),
            "戰略屬性": st.column_config.SelectboxColumn("戰略屬性", options=ASSET_CATEGORIES),
        },
        num_rows="dynamic",
        width="stretch",
        key="portfolio_editor",
    )

    col_edit1, col_edit2 = st.columns(2)
    with col_edit1:
        if st.button("自動帶入資訊", width="stretch"):
            temp_df = edited_df.copy()
            codes = [
                clean_code(c)
                for c in temp_df["代碼"]
                if str(c).strip() and str(c).strip().lower() != "nan"
            ]
            with st.spinner("正在查詢市場資訊..."):
                info_map = fetch_many(codes, get_stock_info)

            for i, row in temp_df.iterrows():
                code = clean_code(row["代碼"])
                info = info_map.get(code)
                if info and info.get("name"):
                    temp_df.at[i, "名稱"] = info["name"]
                    current_cat = row.get("戰略屬性")
                    if pd.isna(current_cat) or not str(current_cat).strip():
                        temp_df.at[i, "戰略屬性"] = get_asset_category(code, info["name"])

            temp_df["張數"] = pd.to_numeric(temp_df["張數"], errors="coerce")
            st.session_state.portfolio = temp_df[COLUMNS_ORDER]
            st.rerun()

    with col_edit2:
        if st.button("儲存變更至資料庫", type="primary", width="stretch"):
            save_df = edited_df[COLUMNS_ORDER].copy()
            save_df["張數"] = pd.to_numeric(save_df["張數"], errors="coerce")
            st.session_state.portfolio = save_df
            if save_portfolio_to_cloud(st.session_state.current_user, save_df):
                st.success("資料庫已同步更新")

    st.divider()
    st.markdown("### 資產市值與配置分析")
    total_cost_input = st.number_input("請輸入總成本", min_value=0.0, value=0.0, step=10000.0)

    calc_prep = edited_df.copy()
    calc_prep["張數"] = pd.to_numeric(calc_prep["張數"], errors="coerce")
    valid_df = calc_prep.dropna(subset=["代碼", "張數"])
    valid_df = valid_df[valid_df["代碼"].astype(str).str.strip() != ""]

    if valid_df.empty:
        st.info("請先在上方表格輸入股票代碼與持有張數。")
    else:
        # 同一檔分多列輸入時張數相加，不會只算到最後一列
        lots_map, cat_map = sum_lots_by_code(valid_df)
        # 目前持股的「指紋」：代碼、張數、戰略屬性。計算結果會記住當時的指紋，
        # 持股改了就提示重新計算，不會把舊的數字當成新的顯示。
        holdings_sig = tuple(
            sorted((code, round(lots, 6), str(cat_map.get(code, ""))) for code, lots in lots_map.items())
        )

        if st.button("開始計算當前市值", type="primary", width="stretch"):
            codes = list(lots_map)
            with st.spinner("同步市場最新價格中..."):
                data_map = fetch_many(codes, get_safe_data_etf)

            results = []
            for code, data in data_map.items():
                if not data or not data.get("success"):
                    continue
                shares = lots_map.get(code, 0) * 1000
                avg_annual = annualize(data["raw_divs"], data["multiplier"])
                category = cat_map.get(code)
                if pd.isna(category) or not str(category).strip():
                    category = get_asset_category(code, data["name"])
                results.append(
                    {
                        "名稱": data["name"],
                        "代碼": code,
                        "張數": lots_map.get(code, 0),
                        "現價": data["price"],
                        "持有價值": data["price"] * shares,
                        "預估年領股息": avg_annual * shares,
                        "戰略屬性": category,
                    }
                )
            # 存起來：之後動到滑桿、總成本等其他元件，畫面重跑時結果才不會消失
            st.session_state["pf_result"] = {"sig": holdings_sig, "results": results}

        saved = st.session_state.get("pf_result")
        if saved and saved["sig"] != holdings_sig:
            st.info("投資清單已變更，請重新按「開始計算當前市值」。")
            saved = None

        if saved and not saved["results"]:
            st.error("沒有任何一檔取得到報價，請確認代碼。")
        elif saved:
            res_df = pd.DataFrame(saved["results"])
            total_market_val = float(res_df["持有價值"].sum())
            total_annual_div = float(res_df["預估年領股息"].sum())
            res_df["戰略屬性"] = pd.Categorical(
                res_df["戰略屬性"], categories=ASSET_CATEGORIES, ordered=True
            )
            res_df = res_df.sort_values(by=["戰略屬性", "持有價值"], ascending=[True, False])

            # 報酬用畫面上目前輸入的總成本計算：改總成本不用重新抓報價
            return_amt = total_market_val - total_cost_input
            return_pct = (return_amt / total_cost_input * 100) if total_cost_input > 0 else 0
            ret_color = UP_COLOR if return_amt > 0 else DOWN_COLOR if return_amt < 0 else TEXT_COLOR
            circle_pct = min(abs(return_pct), 100)

            st.markdown(
                f"""
                <div style="display:flex; flex-wrap:wrap; align-items:center; justify-content:space-around;
                            background-color:{SECONDARY_BG}; padding:25px; border-radius:15px;
                            border:1px solid {BORDER_COLOR}; margin-bottom:20px;">
                    <div style="position:relative; width:160px; height:160px; border-radius:50%;
                                background: conic-gradient({ret_color} {circle_pct}%, {TRACK_COLOR} 0);
                                display:flex; align-items:center; justify-content:center;
                                box-shadow:0 0 15px rgba(0,0,0,0.3);">
                        <div style="position:absolute; width:125px; height:125px; background-color:{SECONDARY_BG};
                                    border-radius:50%; display:flex; flex-direction:column;
                                    align-items:center; justify-content:center;">
                            <span style="color:{TEXT_COLOR}; opacity:0.7; font-size:16px;">股票報酬</span>
                            <span style="color:{ret_color}; font-size:22px; font-weight:bold;">{return_pct:+.2f}%</span>
                        </div>
                    </div>
                    <div style="min-width:280px; margin-top:10px;">
                        <div style="display:flex; justify-content:space-between; border-bottom:1px solid {BORDER_COLOR};
                                    padding-bottom:8px; margin-bottom:8px;">
                            <span style="color:{TEXT_COLOR}; opacity:0.8; font-size:18px;">總成本：</span>
                            <span style="color:{TEXT_COLOR}; font-size:22px; font-weight:bold;
                                         font-family:'Consolas';">{total_cost_input:,.0f}</span>
                        </div>
                        <div style="display:flex; justify-content:space-between; border-bottom:1px solid {BORDER_COLOR};
                                    padding-bottom:8px; margin-bottom:15px;">
                            <span style="color:{TEXT_COLOR}; opacity:0.8; font-size:18px;">股票市值：</span>
                            <span style="color:{TEXT_COLOR}; font-size:22px; font-weight:bold;
                                         font-family:'Consolas';">{total_market_val:,.0f}</span>
                        </div>
                        <div style="display:flex; justify-content:space-between;">
                            <span style="color:{TEXT_COLOR}; opacity:0.8; font-size:18px;">總報酬：</span>
                            <span style="color:{ret_color}; font-size:26px; font-weight:bold;
                                         font-family:'Consolas';">{return_amt:+,.0f}</span>
                        </div>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

            m1, m2 = st.columns(2)
            m1.metric("預估年領股息", f"${total_annual_div:,.0f}")
            avg_yield = (total_annual_div / total_market_val * 100) if total_market_val > 0 else 0
            m2.metric("組合平均殖利率", f"{avg_yield:.2f}%")

            st.markdown("### 戰略資產佈局")
            cat_df = res_df.groupby("戰略屬性", observed=True)["持有價值"].sum().reset_index()
            col_pie1, col_pie2, col_table = st.columns([1, 1, 1.5])

            with col_pie1:
                fig1 = px.pie(
                    res_df, values="持有價值", names="名稱", title="個股配置 (名稱顯示)",
                    hole=0.3, color_discrete_sequence=px.colors.qualitative.Pastel,
                )
                fig1.update_layout(paper_bgcolor="rgba(0,0,0,0)", font_color=TEXT_COLOR, showlegend=False)
                fig1.update_traces(textposition="inside", textinfo="label+percent")
                st.plotly_chart(common.style_plotly(fig1), width="stretch", theme=None, key="portfolio_pie_individual")

            with col_pie2:
                fig2 = px.pie(
                    cat_df, values="持有價值", names="戰略屬性", title="戰略佔比", hole=0.4,
                    color_discrete_sequence=["#ff4b4b", "#f1c40f", "#3498db"],
                )
                fig2.update_layout(
                    paper_bgcolor="rgba(0,0,0,0)", font_color=TEXT_COLOR,
                    legend=dict(orientation="h", y=-0.2),
                )
                st.plotly_chart(common.style_plotly(fig2), width="stretch", theme=None, key="portfolio_pie_category")

            with col_table:
                st.write("#### 詳細數據")
                st.dataframe(
                    res_df.style.format(
                        {
                            "張數": "{:,.3f}",
                            "現價": "{:,.2f}",
                            "持有價值": "{:,.0f}",
                            "預估年領股息": "{:,.0f}",
                        }
                    ),
                    width="stretch",
                    hide_index=True,
                )

        st.divider()
        st.subheader("自動化領息排程月曆")
        horizon_days = st.slider("顯示未來幾天內的配息", 7, 120, DIV_PAY_LAG_DAYS * 2, step=7)

        if st.button("生成我的專屬領息月曆", width="stretch", type="primary"):
            # 抓到的月曆存起來；拉滑桿只改顯示範圍，不用重新抓
            st.session_state["pf_calendar"] = {"sig": holdings_sig, "df": generate_user_calendar(edited_df)}

        saved_cal = st.session_state.get("pf_calendar")
        if saved_cal and saved_cal["sig"] != holdings_sig:
            st.info("投資清單已變更，請重新按「生成我的專屬領息月曆」。")
            saved_cal = None

        if saved_cal:
            cal_df = saved_cal["df"]
            if cal_df is None or cal_df.empty:
                st.info("目前沒有可用的配息預估資料。")
            else:
                cal_df = cal_df.copy()
                cal_df["_pay"] = pd.to_datetime(cal_df["預計發放日 (預估)"])
                cutoff = pd.Timestamp(datetime.now(tw_tz).date()) + pd.Timedelta(days=horizon_days)
                filtered = cal_df[cal_df["_pay"] <= cutoff].sort_values("_pay")

                if filtered.empty:
                    st.warning(f"未來 {horizon_days} 天內暫無預計領息資料。")
                else:
                    display_df = filtered.drop(columns=["_pay"]).copy()
                    display_df["每股配息"] = display_df["每股配息"].map(lambda v: f"${v:.3f}")
                    display_df["預估入帳金額"] = display_df["預估入帳金額"].map(lambda v: f"{v:,.0f}")
                    st.dataframe(display_df, width="stretch", hide_index=True)

                    st.success(
                        f"這一波領息預計總入帳： **${filtered['預估入帳金額'].sum():,.0f}** 元"
                    )
                    st.caption(f"※ 發放日以除息日加 {DIV_PAY_LAG_DAYS} 天推估，實際日期請以公告為準。")

# ------------------------------------------------------------------
# 大盤指數
# ------------------------------------------------------------------


def page_market_index():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    col_head, col_refresh = st.columns([4, 1])
    with col_head:
        st.markdown("### 大盤指數")
    with col_refresh:
        if st.button("重新整理", width="stretch"):
            get_market_data.clear()
            fetch_institutional_flow.clear()
            fetch_index_history.clear()
            fetch_market_turnover.clear()
            st.rerun()
    st.caption(f"最後更新：{datetime.now(tw_tz).strftime('%Y-%m-%d %H:%M')}")
    st.divider()

    for group_name, tickers in MARKET_GROUPS:
        st.markdown(f"##### {group_name}")

        if group_name == "台股":
            tw_cols = st.columns(2)
            with tw_cols[0]:
                with st.container(border=True):
                    draw_compact_metric("台股加權", "^TWII")
            with tw_cols[1]:
                with st.container(border=True):
                    draw_turnover_card()
            st.write("")
            continue

        for row_start in range(0, len(tickers), 3):
            chunk = tickers[row_start : row_start + 3]
            cols = st.columns(3)
            for col, (label, ticker) in zip(cols, chunk):
                with col:
                    with st.container(border=True):
                        draw_compact_metric(label, ticker)
        st.write("")

    # ---------- 三大法人買賣超 ----------
    st.markdown("##### 三大法人買賣超")
    flow = fetch_institutional_flow()

    if not flow:
        st.caption("暫時取不到證交所法人資料。")
    else:
        f_cols = st.columns(4)
        for col, key in zip(f_cols, ("外資", "投信", "自營商", "合計")):
            value = flow.get(key, 0.0)
            color = UP_COLOR if value >= 0 else DOWN_COLOR
            arrow = "買超" if value >= 0 else "賣超"
            with col:
                with st.container(border=True):
                    st.markdown(
                        f"""
                        <div style="text-align:center; padding:2px 0;">
                            <div style="font-size:0.85rem; opacity:0.6; margin-bottom:2px;">{key}</div>
                            <div style="font-size:1.6rem; font-weight:bold; color:{color};">
                                {value:+,.1f}
                            </div>
                            <div style="font-size:0.8rem; opacity:0.6;">{arrow} 億元</div>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )
        if flow.get("date"):
            st.caption(f"資料日期：{flow['date']}（證交所每日收盤後更新）")

    # ---------- 加權指數走勢 ----------
    st.divider()
    st.markdown("##### 台股加權指數走勢")

    trend_period = st.selectbox(
        "區間", ["1mo", "6mo", "1y", "5y"], index=2,
        format_func=lambda p: {
            "1mo": "近一月", "6mo": "近半年", "1y": "近一年", "5y": "近五年"
        }[p],
    )
    twii = fetch_index_history("^TWII", trend_period)

    if twii.empty:
        st.caption("暫時取不到加權指數歷史資料。")
    else:
        fig_twii = px.area(twii, x="date", y="close")
        fig_twii.update_traces(line_color=UP_COLOR, fillcolor="rgba(255,75,75,0.12)")
        fig_twii.update_layout(
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            font_color=TEXT_COLOR,
            xaxis_title="",
            yaxis_title="",
            margin=dict(t=10, b=10),
            height=300,
        )
        st.plotly_chart(common.style_plotly(fig_twii), width="stretch", theme=None, key="twii_trend")

        first, last = float(twii["close"].iloc[0]), float(twii["close"].iloc[-1])
        change_pct = (last / first - 1) * 100 if first else 0
        high = float(twii["high"].max()) if "high" in twii else float(twii["close"].max())
        low = float(twii["low"].min()) if "low" in twii else float(twii["close"].min())

        t1, t2, t3 = st.columns(3)
        t1.metric("區間漲跌", f"{change_pct:+.2f}%")
        t2.metric("區間最高", f"{high:,.0f}")
        t3.metric("區間最低", f"{low:,.0f}")
        st.caption("最高／最低為盤中價，走勢線為收盤價。")


def page_tax_calc():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()

    st.title("股利報稅與綜合所得稅試算")

    years = sorted(TAX_CONFIG.keys(), reverse=True)
    tax_year = st.selectbox(
        "申報年度", years, index=0, format_func=lambda y: TAX_CONFIG[y]["label"]
    )
    cfg = TAX_CONFIG[tax_year]

    st.info(
        f"目前套用 **{cfg['label']}** 稅制。具備「薪資精準防呆」與「排富條款自動判定」功能。"
    )
    if not cfg.get("basic_living_confirmed", True):
        st.caption(
            f"※ {tax_year} 年度每人基本生活費尚待財政部公告，暫以 {cfg['basic_living']:,} 元計算。"
        )

    # ------------------------- 輸入區 -------------------------
    with st.expander("展開填寫：所得與家庭扣除額資料", expanded=True):
        st.markdown("#### 第一部分：所得資料 (精準薪資防呆)")
        st.caption(
            f"若有打工族，請務必分開填寫薪資！系統會自動判斷「實領薪資」與"
            f"「{cfg['salary_cap'] / 10000:.1f}萬上限」取低值扣除。股利則直接填寫全家總和即可。"
        )

        c_inc = st.columns(4)
        sal_1 = c_inc[0].number_input("報稅人(爸爸) 薪資", min_value=0, value=0, step=10000)
        sal_2 = c_inc[1].number_input("配偶(媽媽) 薪資", min_value=0, value=0, step=10000)
        sal_3 = c_inc[2].number_input("扶養親屬1 薪資", min_value=0, value=0, step=10000)
        sal_4 = c_inc[3].number_input("扶養親屬2 薪資", min_value=0, value=0, step=10000)

        st.write("")
        c_div, c_int = st.columns(2)
        with c_div:
            div_total = st.number_input(
                "全年股利及盈餘合計金額 (全家加總)", min_value=0, value=0, step=1000
            )
        with c_int:
            # 儲蓄投資特別扣除額只能扣「已申報的利息所得」，所以利息必須先算進所得
            interest_income = st.number_input(
                "全年利息所得 (存款、債券利息等，全家加總)", min_value=0, value=0, step=1000
            )
        st.caption(
            "※ 郵局存簿儲金利息免稅，請勿填入；短期票券、附條件交易利息採 10% 分離課稅，也不要填入。"
        )

        st.divider()
        st.markdown("#### 第二部分：家庭與一般扣除額")
        c1, c2, c3 = st.columns(3)
        with c1:
            marital_options = [
                f"單身 ({cfg['standard_single'] / 10000:.1f}萬)",
                f"夫妻合併申報 ({cfg['standard_couple'] / 10000:.1f}萬)",
            ]
            marital_status = st.selectbox("婚姻狀態 (決定標準扣除額)", marital_options)
            standard_deduction = (
                cfg["standard_single"] if "單身" in marital_status else cfg["standard_couple"]
            )
        # 免稅額 1.5 倍只適用於「年滿 70 歲的本人、配偶、受扶養直系尊親屬」。
        # 原本寫「滿70歲以上扶養人數」，70 歲以上的報稅人會誤填到一般欄位而少算免稅額；
        # 反過來，70 歲以上但不是直系尊親屬的受扶養親屬（例如兄姊）只適用一般免稅額。
        with c2:
            dependents_normal = st.number_input(
                "一般免稅額人數 (本人/配偶/受扶養親屬)", min_value=0, value=0, step=1,
                help="不屬於右側 70 歲加成資格的人都算這裡，"
                "包括 70 歲以上但不是直系尊親屬的受扶養親屬（例如兄姊）。",
            )
        with c3:
            dependents_70plus = st.number_input(
                "滿70歲：本人/配偶/受扶養直系尊親屬人數", min_value=0, value=0, step=1,
                help="年滿 70 歲的本人、配偶，以及受扶養的父母、祖父母等直系尊親屬，"
                "免稅額為一般的 1.5 倍。同一人不要在兩邊重複填寫。",
            )

        c_item1, c_item2 = st.columns([1, 2])
        with c_item1:
            itemized_deduction = st.number_input(
                "列舉扣除額總計 (如醫藥/保險/捐贈)", min_value=0, value=0, step=10000
            )
        with c_item2:
            st.write("")
            st.info("系統會自動比較「標準」與「列舉」，採用金額較高者。")

        st.divider()
        st.markdown("#### 第三部分：特別扣除額")
        st.caption("身障、幼兒、長照請輸入符合資格的【人數】，系統自動乘上對應額度。")
        c4, c5, c6 = st.columns(3)
        with c4:
            # 儲蓄投資特別扣除額 = 利息所得，上限 27 萬，不能超過實際利息
            saving_deduction = min(interest_income, cfg["saving_cap"])
            st.markdown(
                f"儲蓄投資特別扣除額：**{saving_deduction:,.0f}** 元  \n"
                f"<span style='opacity:0.6; font-size:0.85rem;'>"
                f"依上方利息所得自動計算，上限 {cfg['saving_cap'] / 10000:.0f} 萬</span>",
                unsafe_allow_html=True,
            )
            disability_count = st.number_input(
                f"身心障礙【人數】 (每人{cfg['disability_per_person'] / 10000:.1f}萬)",
                min_value=0, value=0, step=1,
            )
        with c5:
            edu_count = st.number_input(
                f"就讀大專以上子女【人數】 (學費每人上限{cfg['edu_per_person'] / 10000:.1f}萬)",
                min_value=0, max_value=10, value=0, step=1,
            )
            # 教育學費扣除額是「實際繳納的學費」，每人上限 2.5 萬，不是人數 × 2.5 萬
            edu_tuitions = [
                st.number_input(
                    f"第 {i + 1} 位實際繳納學費 (已扣除政府補助)",
                    min_value=0, value=0, step=1000, key=f"edu_tuition_{i}",
                )
                for i in range(int(edu_count))
            ]
            if edu_count:
                st.caption("空中大學、專校及五專前三年不適用。")
            preschool_count = st.number_input(
                f"幼兒學前【人數】 (第1名{cfg['preschool_first'] / 10000:.0f}萬/"
                f"第2名起每人{cfg['preschool_rest'] / 10000:.1f}萬)",
                min_value=0, value=0, step=1,
            )
        with c6:
            ltc_count = st.number_input(
                f"長期照顧【人數】 (每人{cfg['ltc_per_person'] / 10000:.0f}萬)",
                min_value=0, value=0, step=1,
            )
            rent_deduction_input = st.number_input(
                f"房屋租金支出金額 (上限{cfg['rent_cap'] / 10000:.0f}萬)",
                min_value=0, max_value=cfg["rent_cap"], value=0, step=1000,
            )

        basic_income_over_cap = st.checkbox(
            f"基本所得額超過 {BASIC_INCOME_CAP / 10000:.0f} 萬元（勾選後長照與租金扣除額一律排富）",
            value=False,
        )

    # ------------------------- 共用運算 -------------------------
    salary = sal_1 + sal_2 + sal_3 + sal_4
    salary_deduction = sum(min(s, cfg["salary_cap"]) for s in (sal_1, sal_2, sal_3, sal_4))

    general_deduction = max(standard_deduction, itemized_deduction)
    deduction_type_str = "列舉" if itemized_deduction > standard_deduction else "標準"

    disability_deduction = disability_count * cfg["disability_per_person"]
    edu_deduction = sum(min(t, cfg["edu_per_person"]) for t in edu_tuitions)
    # 幼兒學前特別扣除額自 113 年度起已刪除排富規定，兩個方案都完整適用
    preschool_deduction = preschool_amount(preschool_count, cfg)
    ltc_full = ltc_count * cfg["ltc_per_person"]
    rent_full = rent_deduction_input

    total_people = dependents_normal + dependents_70plus
    total_exemption = dependents_normal * cfg["exemption"] + dependents_70plus * cfg["exemption_70"]
    basic_expense_unit = cfg["basic_living"]
    total_basic_living = basic_expense_unit * total_people

    rich_threshold = cfg["brackets"][1][0]   # 12% 級距上限，超過即適用 20% 以上

    def build_tax_case(ltc_amt, rent_amt, include_dividend):
        """回傳一組完整的計算結果，方案 A / B 共用。"""
        comparison_sum = (
            total_exemption + general_deduction + saving_deduction + disability_deduction
            + edu_deduction + preschool_deduction + ltc_amt + rent_amt
        )
        basic_diff = max(0, total_basic_living - comparison_sum)
        # 利息屬於綜合所得，兩個方案都要計入；股利只有方案 A 併入
        total_income = salary + interest_income + (div_total if include_dividend else 0)
        total_deductions = comparison_sum + salary_deduction
        net = max(0, total_income - total_deductions - basic_diff)
        rate, prog = lookup_bracket(net, cfg)
        return {
            "comparison_sum": comparison_sum,
            "basic_diff": basic_diff,
            "total_income": total_income,
            "total_deductions": total_deductions,
            "net": net,
            "rate": rate,
            "prog": prog,
            "base_tax": max(0, net * rate - prog),
            "ltc": ltc_amt,
            "rent": rent_amt,
        }

    tax_table_data = pd.DataFrame(
        {
            "所得淨額": [
                f"0 ~ {cfg['brackets'][0][0]:,}",
                f"{cfg['brackets'][0][0] + 1:,} ~ {cfg['brackets'][1][0]:,}",
                f"{cfg['brackets'][1][0] + 1:,} ~ {cfg['brackets'][2][0]:,}",
                f"{cfg['brackets'][2][0] + 1:,} ~ {cfg['brackets'][3][0]:,}",
                f"{cfg['brackets'][3][0] + 1:,} 以上",
            ],
            "稅率": [f"{int(b[1] * 100)}%" for b in cfg["brackets"]],
            "累進差額": [f"{b[2]:,}" for b in cfg["brackets"]],
        }
    )

    def render_deduction_table(case, muted_note):
        """扣除額明細表。muted_note 有值代表長照／租金被排富歸零。"""
        muted_cls = ' class="muted"' if muted_note else ""
        note_html = (
            f'<br><span style="font-size:12px; color:{UP_COLOR};">{muted_note}</span>'
            if muted_note else ""
        )
        return f"""
        <table class="tax-table">
            <tr>
                <th>每人基本生活費</th><th class="operator">乘</th><th>總申報人數</th><th class="operator">減</th>
                <th>全部免稅額</th><th class="operator">減</th><th>一般扣除額</th><th class="operator">減</th>
                <th>儲蓄投資扣除額</th><th class="operator">減</th>
            </tr>
            <tr>
                <td>{basic_expense_unit:,}</td><td class="operator">✕</td><td>{total_people}</td>
                <td class="operator">－</td><td>{total_exemption:,}</td><td class="operator">－</td>
                <td style="font-weight:bold;">{general_deduction:,}<br>
                    <span style="font-size:12px; font-weight:normal;">({deduction_type_str})</span></td>
                <td class="operator">－</td><td>{saving_deduction:,}</td><td class="operator">－</td>
            </tr>
            <tr>
                <th>身心障礙扣除額</th><th class="operator">減</th><th>教育學費扣除額</th><th class="operator">減</th>
                <th>幼兒學前扣除額</th><th class="operator">減</th><th>長期照顧扣除額</th><th class="operator">減</th>
                <th>房屋租金扣除額</th><th class="operator">等於</th>
            </tr>
            <tr>
                <td>{disability_deduction:,}</td><td class="operator">－</td>
                <td>{edu_deduction:,}</td><td class="operator">－</td>
                <td>{preschool_deduction:,}</td><td class="operator">－</td>
                <td{muted_cls}>{case['ltc']:,}{note_html}</td><td class="operator">－</td>
                <td{muted_cls}>{case['rent']:,}{note_html}</td><td class="operator">＝</td>
            </tr>
            <tr><th colspan="10" style="text-align:left; padding-left:20px;">基本生活費差額</th></tr>
            <tr><td colspan="10" style="text-align:left; padding-left:20px; font-weight:bold;
                     font-size:18px; color:{UP_COLOR};">{case['basic_diff']:,}</td></tr>
        </table>
        """

    tab1, tab2 = st.tabs(["方案 A：一般合併申報", "方案 B：股利 28% 分開計稅"])

    # ---------------- 方案 A ----------------
    with tab1:
        # 第一階段：先假設可以扣長照與租金，算出稅率
        trial = build_tax_case(ltc_full, rent_full, include_dividend=True)
        is_rich_a = trial["net"] > rich_threshold or basic_income_over_cap

        if is_rich_a:
            case_a = build_tax_case(0, 0, include_dividend=True)
            muted_note_a = "(排富取消)"
        else:
            case_a = trial
            muted_note_a = ""

        div_credit_a = min(DIV_CREDIT_CAP, div_total * DIV_CREDIT_RATE)
        final_tax_a = case_a["base_tax"] - div_credit_a

        if is_rich_a:
            reason = "基本所得額超過門檻" if basic_income_over_cap else "課稅級距達 20% 以上"
            st.warning(
                f"**系統偵測：{reason}，已自動觸發排富條款！**\n\n"
                "長期照顧與房屋租金特別扣除額已自動歸零；"
                "幼兒學前特別扣除額自 113 年度起已取消排富，故仍可全額適用。"
            )

        st.markdown("### 扣除額與抵減稅額明細 (方案 A)")
        st.markdown(render_deduction_table(case_a, muted_note_a), unsafe_allow_html=True)

        st.markdown("**股利及盈餘可抵減稅額：**")
        st.markdown(
            f"""
            <table class="tax-table">
                <tr><th style="width:40%;">股利及盈餘合計金額</th><th class="operator">乘</th>
                    <th style="width:20%;">抵減率</th><th class="operator">等於</th>
                    <th style="width:40%;">可抵減稅額</th></tr>
                <tr><td>{div_total:,}</td><td class="operator">✕</td>
                    <td>{DIV_CREDIT_RATE:.1%}</td><td class="operator">＝</td>
                    <td style="font-weight:bold; font-size:18px; color:{DOWN_COLOR};">
                        {div_credit_a:,.0f}
                        <span style="font-size:12px; font-weight:normal;">
                            (上限{DIV_CREDIT_CAP / 10000:.0f}萬)</span></td></tr>
            </table>
            """,
            unsafe_allow_html=True,
        )

        st.divider()
        col_chart_a, col_result_a = st.columns([1.2, 1])
        with col_chart_a:
            st.markdown(f"### {tax_year}年度綜合所得稅級距表")
            st.table(tax_table_data)

        with col_result_a:
            st.markdown("### 結算單 (方案 A)")
            with st.container(border=True):
                st.markdown(
                    f"**綜合所得總額 (薪資＋利息＋股利)：** "
                    f"<span style='float:right;'>{case_a['total_income']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"<div style='opacity:0.6; font-size:13px; margin-top:-10px; margin-bottom:5px;'>"
                    f"└ 包含精準核算之薪資特別扣除額: {salary_deduction:,.0f} 元</div>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"**全部扣除額及免稅額合計：** "
                    f"<span style='float:right; color:{WARN_COLOR};'>- {case_a['total_deductions']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"**基本生活費差額：** "
                    f"<span style='float:right; color:{WARN_COLOR};'>- {case_a['basic_diff']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown("---")
                st.markdown(
                    f"<h4 style='color:{ACCENT_COLOR}; margin-top:0;'>➤ 綜合所得淨額： "
                    f"<span style='float:right;'>{case_a['net']:,.0f} 元</span></h4>",
                    unsafe_allow_html=True,
                )
                st.caption(
                    f"套用稅率 {int(case_a['rate'] * 100)}% 減去累進差額 {case_a['prog']:,.0f} "
                    f"= 應納稅額 {case_a['base_tax']:,.0f} 元"
                )
                st.markdown(
                    f"**股利 {DIV_CREDIT_RATE:.1%} 可抵減稅額：** "
                    f"<span style='float:right; color:{DOWN_COLOR};'>- {div_credit_a:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown("---")
                fc_a = UP_COLOR if final_tax_a > 0 else DOWN_COLOR
                st.markdown(
                    "<div style='text-align:center; opacity:0.6; font-size:16px;'>"
                    "方案 A 最終實繳 / 退稅金額</div>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"<div style='text-align:center; font-size:38px; font-weight:bold; color:{fc_a};'>"
                    f"{final_tax_a:,.0f} <span style='font-size:16px;'>元</span></div>",
                    unsafe_allow_html=True,
                )

    # ---------------- 方案 B ----------------
    with tab2:
        case_b = build_tax_case(0, 0, include_dividend=False)
        div_tax_b = div_total * DIV_SEPARATE_RATE
        final_tax_b = case_b["base_tax"] + div_tax_b

        st.warning(
            "**方案 B 預設：凡選擇股利 28% 分開計稅，即自動觸發排富條款！**\n\n"
            "長期照顧與房屋租金特別扣除額已自動歸零；幼兒學前特別扣除額不受排富限制，仍可適用。"
        )

        st.markdown("### 扣除額明細 (方案 B：排富沒收版)")
        st.markdown(render_deduction_table(case_b, "(28%排富取消)"), unsafe_allow_html=True)

        st.markdown("**股利及盈餘分開計稅：**")
        st.markdown(
            f"""
            <table class="tax-table">
                <tr><th style="width:40%;">股利及盈餘合計金額</th><th class="operator">乘</th>
                    <th style="width:20%;">單一稅率</th><th class="operator">等於</th>
                    <th style="width:40%;">股利應納稅額</th></tr>
                <tr><td>{div_total:,}</td><td class="operator">✕</td>
                    <td>{DIV_SEPARATE_RATE:.0%}</td><td class="operator">＝</td>
                    <td style="font-weight:bold; font-size:18px; color:{WARN_COLOR};">{div_tax_b:,.0f}</td></tr>
            </table>
            """,
            unsafe_allow_html=True,
        )

        st.divider()
        col_chart_b, col_result_b = st.columns([1.2, 1])
        with col_chart_b:
            st.markdown(f"### {tax_year}年度綜合所得稅級距表")
            st.table(tax_table_data)

        with col_result_b:
            st.markdown("### 結算單 (方案 B)")
            with st.container(border=True):
                st.markdown(
                    f"**綜合所得總額 (薪資＋利息，不含股利)：** "
                    f"<span style='float:right;'>{case_b['total_income']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"<div style='opacity:0.6; font-size:13px; margin-top:-10px; margin-bottom:5px;'>"
                    f"└ 包含精準核算之薪資特別扣除額: {salary_deduction:,.0f} 元</div>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"**全部扣除額及免稅額合計：** "
                    f"<span style='float:right; color:{WARN_COLOR};'>- {case_b['total_deductions']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"**基本生活費差額：** "
                    f"<span style='float:right; color:{WARN_COLOR};'>- {case_b['basic_diff']:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown("---")
                st.markdown(
                    f"<h4 style='color:{ACCENT_COLOR}; margin-top:0;'>➤ 本薪綜合所得淨額： "
                    f"<span style='float:right;'>{case_b['net']:,.0f} 元</span></h4>",
                    unsafe_allow_html=True,
                )
                st.caption(
                    f"套用稅率 {int(case_b['rate'] * 100)}% 減去累進差額 {case_b['prog']:,.0f} "
                    f"= 薪資應納稅額 {case_b['base_tax']:,.0f} 元"
                )
                st.markdown(
                    f"**股利 {DIV_SEPARATE_RATE:.0%} 分開計稅額：** "
                    f"<span style='float:right; color:{WARN_COLOR};'>+ {div_tax_b:,.0f} 元</span>",
                    unsafe_allow_html=True,
                )
                st.markdown("---")
                fc_b = UP_COLOR if final_tax_b > 0 else DOWN_COLOR
                st.markdown(
                    "<div style='text-align:center; opacity:0.6; font-size:16px;'>方案 B 最終實繳金額</div>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    f"<div style='text-align:center; font-size:38px; font-weight:bold; color:{fc_b};'>"
                    f"{final_tax_b:,.0f} <span style='font-size:16px;'>元</span></div>",
                    unsafe_allow_html=True,
                )

    # ---------------- 方案比較 ----------------
    st.divider()
    better = "方案 A（合併計稅）" if final_tax_a <= final_tax_b else "方案 B（28% 分開計稅）"
    diff = abs(final_tax_a - final_tax_b)
    st.success(
        f"以目前輸入的資料，**{better}** 較有利，兩者相差約 **{diff:,.0f}** 元。"
        "（實際申報請以財政部電子申報系統試算結果為準。）"
    )


# ------------------------------------------------------------------
# ETF 殖利率排行
# ------------------------------------------------------------------
RANK_SIZES = {"前 20 名": 20, "前 50 名": 50, "全部": None}
RANK_SORTS = {
    "近 12 個月殖利率": "近12個月殖利率(%)",
    "年化殖利率（依最新配息推估）": "年化殖利率(%)",
}


def page_etf_rank():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    back_button()
    st.title("ETF 殖利率排行")
    st.caption("自動抓取全部上市、上櫃 ETF 近一年的現金配息，依殖利率由高到低排名。")

    c_size, c_sort, c_type = st.columns([1, 1.4, 1])
    with c_size:
        size_label = st.selectbox("顯示名次", list(RANK_SIZES), key="etf_rank_size")
    with c_sort:
        sort_label = st.selectbox("排序依據", list(RANK_SORTS), key="etf_rank_sort")
    with c_type:
        type_label = st.selectbox("類型", ["全部"] + ETF_TYPES, key="etf_rank_type")

    with st.spinner("抓取全部 ETF 的配息與收盤價中..."):
        df, info = etf_yield_ranking()

    if info["errors"]:
        st.warning(f"{'、'.join(info['errors'])}暫時連不上，以下排行不含該市場的 ETF，請稍後再試。")
    if df.empty:
        st.info("目前取不到 ETF 配息資料，請稍後再試。")
        return

    sort_col = RANK_SORTS[sort_label]
    view = df if type_label == "全部" else df[df["類型"] == type_label]
    # 年化殖利率排序時，只配過一次（無法推估）的 ETF 不列入
    view = view.dropna(subset=[sort_col]).sort_values([sort_col, "代號"], ascending=[False, True])
    matched = len(view)
    size = RANK_SIZES[size_label]
    if size:
        view = view.head(size)
    view = view.reset_index(drop=True)
    view.insert(0, "排名", range(1, len(view) + 1))

    price_date = info["price_date"].strftime("%Y-%m-%d") if info["price_date"] else "－"
    st.caption(
        f"共 {matched} 檔符合條件，顯示 {len(view)} 檔　｜　"
        f"配息期間 {info['start']:%Y-%m-%d} ~ {info['end']:%Y-%m-%d}　｜　收盤價日期 {price_date}"
    )

    if view.empty:
        st.info("這個類型目前沒有符合條件的 ETF。")
        return

    # 數字格式用 Styler 處理。
    # 無法推估年化殖利率（只配過一次）的 ETF：Streamlit 表格會無視 Styler 的 na_rep，
    # 一律把空值顯示成英文「None」。所以先把空值換成 -1、再顯示成「—」；
    # 欄位仍是數字，點欄位標題排序時 -1 會排在最後。
    # 注意：這些欄位不能再設 column_config 的 NumberColumn，否則會蓋掉 Styler 的顯示文字。
    view = view.rename(columns={"近12個月殖利率(%)": "近12個月殖利率", "年化殖利率(%)": "年化殖利率"})
    view["年化殖利率"] = view["年化殖利率"].fillna(-1)
    styled = view.style.format(
        {
            "收盤價": "{:.2f}",
            "近12個月配息": "{:.3f}",
            "近12個月殖利率": "{:.2f}%",
            "年化殖利率": lambda v: "—" if v < 0 else f"{v:.2f}%",
            "最新一次配息": "{:.3f}",
            "成交量(張)": "{:,.0f}",
        },
    )
    st.dataframe(
        styled,
        hide_index=True,
        width="stretch",
        # 20、50 名直接全部展開；「全部」最多顯示約 25 列高度，其餘捲動
        height=min(len(view), 25) * 35 + 38,
        column_config={
            "備註": st.column_config.TextColumn("備註", width="large"),
        },
    )

    # 直接跳到 ETF 分析頁看詳細資料
    (c_pick, c_go), need_spacer = bottom_columns([3, 1])
    with c_pick:
        options = [f"{r['代號']}　{r['名稱']}" for _, r in view.iterrows()]
        picked = st.selectbox("選一檔查看詳細分析", options, key="etf_rank_pick")
    with c_go:
        if need_spacer:
            label_spacer()
        if st.button("用 ETF 分析檢視", type="primary", width="stretch", key="etf_rank_go"):
            code = picked.split("　")[0]
            st.session_state.etf_symbol_input = code
            with st.spinner(f"分析 {code} 中..."):
                st.session_state.data = get_safe_data_etf(code)
            go_to("etf_query")

    with st.expander("計算方式與注意事項"):
        st.markdown(
            """
- **近 12 個月殖利率** ＝ 近 365 天的現金配息合計 ÷ 最近一個交易日的收盤價。
- **年化殖利率** ＝ 依配息頻率推估的一年配息 ÷ 收盤價，算法與「ETF 分析」頁相同：
  年配取最新一次、半年配取最近 2 次、季配取最近 4 次加總，月配以最近 4 次平均 × 12。
  上市未滿一年的 ETF，近 12 個月的配息次數較少，看這一欄比較準。
- **高殖利率不等於高報酬**：配息可能來自資本利得或收益平準金；股價下跌也會讓殖利率變高。
  請搭配「ETF 分析」與「ETF 對比」一起評估。
- **配息頻率**為季配的 ETF，括號內是近一年的**除息月份**，例如「季配（1·4·7·10月）」。
- **備註**欄會標示需要留意的情況，例如上市未滿一年、可能停發，或除息日提前導致一年內算到兩次。
- 資料來源：證交所與櫃買中心的除權除息計算結果表、每日收盤行情。配息資料每 6 小時更新一次。
            """
        )


# ------------------------------------------------------------------
# 存股目標計算機
# ------------------------------------------------------------------
GOAL_MODES = [
    "我手上有這些，每月能領多少",
    "要買多少，才能每月領到目標",
    "每月存一筆錢，幾年後能達到目標",
]
GOAL_MAX_YEARS = 50
GOAL_DEFAULT_HOLDINGS = pd.DataFrame({"代碼": ["0056", "00878"], "張數": [10.0, 10.0]})


def _goal_codes(text):
    """把輸入的代號整理成不重複的清單（逗號、空白、頓號都可以分隔，不限檔數）。"""
    codes = []
    for part in re.split(r"[,\s、，]+", text or ""):
        code = clean_code(part.strip().upper())
        if code and code not in codes:
            codes.append(code)
    return codes


def _years_text(months):
    years, rest = divmod(int(months), 12)
    if years and rest:
        return f"{years} 年 {rest} 個月"
    if years:
        return f"{years} 年"
    return f"{rest} 個月"


def _goal_fetch(codes):
    """
    查每檔的股價與推估的一年配息。
    回傳 (items, missing)：items 依輸入順序、沒配息的 dps 為 0；missing 是查不到報價的代號。
    """
    with st.spinner("查詢股價與配息中..."):
        data = fetch_many(codes, get_safe_data_etf)
    items, missing = [], []
    for code in codes:
        d = data.get(code) or {}
        if not d.get("success"):
            missing.append(code)
            continue
        times = d["multiplier"]
        name = d["name"] if d["name"] and d["name"] != code else ""
        items.append({
            "code": code, "name": name, "label": f"{code} {name}".strip(),
            "price": d["price"], "times": times, "freq": f"{d['freq_label']}配",
            "dps": annualize(d["raw_divs"], times),
        })
    return items, missing


def _goal_holdings_codes(df):
    """表格內容 → {代碼: 股數}；同一檔填兩列會加總，空白、0 張的列略過。"""
    shares = {}
    for _, row in df.iterrows():
        code = clean_code(str(row.get("代碼") or "").strip().upper())
        lots = pd.to_numeric(row.get("張數"), errors="coerce")
        if not code or code.lower() == "nan" or pd.isna(lots) or lots <= 0:
            continue
        shares[code] = shares.get(code, 0) + int(round(lots * 1000))
    return shares


def _goal_load_portfolio():
    """
    把「我的資產」的持股換成 (代碼, 張數) 表格；同一檔多列會加總。沒有持股回傳 None。
    用畫面上目前的清單（登入時已從雲端載入，包含在「我的資產」頁的最新修改）。
    """
    df = st.session_state.get("portfolio")
    if df is None:
        df = load_portfolio_from_cloud(st.session_state.current_user)
    holdings = _goal_holdings_codes(df)
    if not holdings:
        return None
    return pd.DataFrame({"代碼": list(holdings), "張數": [s / 1000 for s in holdings.values()]})


def _goal_from_holdings():
    c_tip, c_load = st.columns([3, 1])
    with c_tip:
        st.caption("在表格裡填代碼和張數，表格下方的 ＋ 可以新增一列。零股用小數，例如 1.5 張 = 1,500 股。")
    with c_load:
        if st.button("📥 帶入我的資產", width="stretch", key="goal_load_portfolio"):
            loaded = _goal_load_portfolio()
            if loaded is None:
                st.session_state.goal_load_msg = ("warning", "「我的資產」裡還沒有持股，請先到「我的資產」填寫並儲存。")
            else:
                st.session_state.goal_base = loaded
                # 換一個 key，表格才會丟掉之前的編輯、改用帶入的內容
                st.session_state.goal_editor_ver = st.session_state.get("goal_editor_ver", 0) + 1
                st.session_state.goal_load_msg = ("success", f"已帶入我的資產，共 {len(loaded)} 檔。")
    msg = st.session_state.pop("goal_load_msg", None)
    if msg:
        (st.success if msg[0] == "success" else st.warning)(msg[1])

    edited = st.data_editor(
        st.session_state.get("goal_base", GOAL_DEFAULT_HOLDINGS),
        column_config={
            "代碼": st.column_config.TextColumn("代碼", help="股票或 ETF 代碼，例如 2330、0056"),
            "張數": st.column_config.NumberColumn("張數", min_value=0.0, step=0.001, format="%.3f"),
        },
        num_rows="dynamic", hide_index=True, width="stretch",
        key=f"goal_holdings_{st.session_state.get('goal_editor_ver', 0)}",
    )
    holdings = _goal_holdings_codes(edited)
    if not holdings:
        st.info("請在表格裡填入至少一檔的代碼和張數。")
        return

    items, missing = _goal_fetch(list(holdings))
    if missing:
        st.warning("以下代碼查不到報價，已略過：" + "、".join(missing))
    if not items:
        return

    rows, total_month, total_year, total_value = [], 0.0, 0.0, 0.0
    no_div = []
    for it in items:
        shares = holdings[it["code"]]
        per_net, year_net = common.holding_income(shares, it["dps"], it["times"])
        value = shares * it["price"]
        if it["dps"] <= 0:
            no_div.append(it["label"])
        total_year += year_net
        total_month += year_net / 12
        total_value += value
        rows.append({
            "標的": it["label"],
            "持有": common.lots_text(shares),
            "股價": it["price"],
            "一年配息(每股)": it["dps"],
            "配息頻率": it["freq"] if it["dps"] > 0 else "—",
            "每次領到(元)": per_net,
            "一年領到(元)": year_net,
            "每月平均(元)": year_net / 12,
            "市值(元)": value,
        })

    overall = total_year / total_value * 100 if total_value else 0
    st.success(
        f"每月平均約可領 **{total_month:,.0f}** 元，一年約 **{total_year:,.0f}** 元"
        f"（已扣二代健保）。目前市值約 {total_value:,.0f} 元，整體殖利率約 {overall:.2f}%。"
    )
    if no_div:
        st.caption("※ " + "、".join(no_div) + " 近期沒有配息，以 0 元計算。")
    styled = pd.DataFrame(rows).style.format({
        "股價": "{:,.2f}", "一年配息(每股)": "{:.3f}",
        "每次領到(元)": "{:,.0f}", "一年領到(元)": "{:,.0f}", "每月平均(元)": "{:,.0f}", "市值(元)": "{:,.0f}",
    })
    st.dataframe(styled, hide_index=True, width="stretch", column_config={
        "一年配息(每股)": st.column_config.Column(help="依配息頻率推估的一年配息，算法與「ETF 分析」頁相同。"),
        "每次領到(元)": st.column_config.Column(help="每一次配息實際入帳的金額。單次達 2 萬元已扣 2.11% 二代健保。"),
        "每月平均(元)": st.column_config.Column(help="一年領到的 ÷ 12。季配、年配實際上是幾個月領一次。"),
    })


def _goal_from_codes(mode):
    codes_text = st.text_input(
        "要比較的標的（用逗號分隔，股票或 ETF 都可以）",
        value="0056, 00878, 00919", key="goal_codes",
    )
    c1, c2, c3 = st.columns(3)
    with c1:
        target = st.number_input("目標：每月平均領到（元）", min_value=1_000, value=20_000,
                                 step=1_000, key="goal_target",
                                 help="一年領到的股息 ÷ 12，已扣二代健保。")
    if mode == GOAL_MODES[2]:
        with c2:
            monthly = st.number_input("每月投入（元）", min_value=0, value=10_000, step=1_000,
                                      key="goal_monthly")
        with c3:
            initial = st.number_input("一開始已有的本金（元）", min_value=0, value=0, step=10_000,
                                      key="goal_initial")
        reinvest = st.checkbox("領到的股息全部再買回去（複利）", value=True, key="goal_reinvest")

    codes = _goal_codes(codes_text)
    if not codes:
        st.info("請輸入至少一個代號，例如 0056。")
        return

    fetched, missing = _goal_fetch(codes)
    problems = [f"{c}（查不到報價）" for c in missing]
    items = []
    for it in fetched:
        if it["dps"] > 0:
            items.append(it)
        else:
            problems.append(f"{it['label']}（近期沒有配息）")
    if problems:
        st.warning("以下標的無法計算，已略過：" + "、".join(problems))
    if not items:
        return

    rows = []
    if mode == GOAL_MODES[1]:
        for it in items:
            shares = shares_for_goal(target, it["dps"], it["times"])
            cost = shares * it["price"] * (1 + FEE_RATE)
            rows.append({
                "標的": it["label"],
                "股價": it["price"],
                "一年配息(每股)": it["dps"],
                "殖利率": it["dps"] / it["price"] * 100,
                "配息頻率": it["freq"],
                "需要買": common.lots_text(shares),
                "需要投入(元)": cost,
                "每次約領到(元)": shares * it["dps"] / it["times"],
            })
        best = min(rows, key=lambda r: r["需要投入(元)"])
        st.success(
            f"想每月平均領 **{target:,.0f}** 元，以目前的股價與配息，"
            f"最省的是 **{best['標的']}**：買 {best['需要買']}，約需投入 **{best['需要投入(元)']:,.0f}** 元。"
        )
        styled = pd.DataFrame(rows).style.format({
            "股價": "{:,.2f}", "一年配息(每股)": "{:.3f}", "殖利率": "{:.2f}%",
            "需要投入(元)": "{:,.0f}", "每次約領到(元)": "{:,.0f}",
        })
        st.dataframe(styled, hide_index=True, width="stretch", column_config={
            "一年配息(每股)": st.column_config.Column(help="依配息頻率推估的一年配息，算法與「ETF 分析」頁相同。"),
            "需要投入(元)": st.column_config.Column(help="股數 × 股價，含買進手續費 0.1425%。"),
            "每次約領到(元)": st.column_config.Column(
                help="扣二代健保前。單次達 2 萬元會扣 2.11%，需要的股數已經多算補回。"),
        })
        return

    max_months = GOAL_MAX_YEARS * 12
    results = {}
    for it in items:
        r = common.months_to_goal(it["price"], it["dps"], it["times"], monthly, initial, target,
                                  reinvest=reinvest, max_months=max_months)
        results[it["code"]] = r
        ok = r["months"] is not None
        rows.append({
            "標的": it["label"],
            "殖利率": it["dps"] / it["price"] * 100,
            "配息頻率": it["freq"],
            "需要多久": _years_text(r["months"]) if ok else f"{GOAL_MAX_YEARS} 年內達不到",
            "累計投入本金(元)": r["invested"] if ok else -1,
            "到時持有": common.lots_text(r["shares"]) if ok else "—",
            "_m": r["months"] if ok else None,
        })
    reached = [r for r in rows if r["_m"] is not None]
    if reached:
        best = min(reached, key=lambda r: r["_m"])
        st.success(
            f"每月投入 **{monthly:,.0f}** 元，最快達到「每月平均領 {target:,.0f} 元」的是 "
            f"**{best['標的']}**：約 **{best['需要多久']}**，累計投入本金 {best['累計投入本金(元)']:,.0f} 元。"
        )
    else:
        st.warning(f"以目前的設定，{GOAL_MAX_YEARS} 年內都達不到目標。可以提高每月投入，或降低目標。")
    styled = pd.DataFrame(rows).drop(columns="_m").style.format({
        "殖利率": "{:.2f}%",
        "累計投入本金(元)": lambda v: "—" if v < 0 else f"{v:,.0f}",
    })
    st.dataframe(styled, hide_index=True, width="stretch", column_config={
        "累計投入本金(元)": st.column_config.Column(help="自己拿出來的錢，不含股息再買回的部分。"),
        "到時持有": st.column_config.Column(help="可以買零股，所以不一定是整張。"),
    })

    # 每月平均可領股息的成長曲線；畫到最慢達標的那一檔為止
    TEXT_COLOR = _colors()[1]
    fig = go.Figure()
    colors = px.colors.qualitative.Plotly
    span = max([r["_m"] for r in reached], default=max_months) or 12
    for i, it in enumerate(items):
        income = results[it["code"]]["income"][: span + 1]
        fig.add_trace(go.Scatter(
            x=[m / 12 for m in range(len(income))], y=income, name=it["label"],
            line=dict(color=colors[i % len(colors)], width=2),
            hovertemplate="%{x:.1f} 年：每月約 %{y:,.0f} 元<extra></extra>",
        ))
    fig.add_hline(y=target, line=dict(color=TEXT_COLOR, dash="dot", width=1),
                  annotation_text=f"目標 {target:,.0f}", annotation_position="top left")
    fig.update_layout(
        height=400, xaxis_title="", yaxis_title="每月平均可領股息（元）",
        xaxis=dict(ticksuffix=" 年"),
        legend=dict(orientation="h", y=-0.12, yanchor="top"),
        hovermode="x unified",
    )
    st.plotly_chart(common.style_plotly(fig), width="stretch", theme=None, key="goal_chart")


def page_dividend_goal():
    back_button()
    st.title("存股目標計算機")
    st.caption("用目前的股價與配息，算出手上的股票每月能領多少，或想月領多少要買多少、存幾年。")

    mode = st.radio("想算什麼", GOAL_MODES, horizontal=True, key="goal_mode")
    if mode == GOAL_MODES[0]:
        _goal_from_holdings()
    else:
        _goal_from_codes(mode)

    with st.expander("計算方式與注意事項"):
        st.markdown(
            """
- **假設股價和配息都維持現在的水準**，不考慮漲跌、配息增減與通膨。實際結果一定會有落差，請當成「大概的量級」參考。
- **一年配息**依配息頻率推估，算法與「ETF 分析」頁相同：年配取最新一次、半年配取最近 2 次、季配取最近 4 次加總，月配以最近 4 次平均 × 12。
- **每月平均領到** ＝ 一年領到的股息 ÷ 12。季配、年配實際上是幾個月領一次。
- **二代健保**：單次配息達 2 萬元會扣 2.11%，計算時已經扣掉（反推要買多少時，需要的股數會多算一點補回來）。
- **沒有扣股利所得稅**：要繳多少看個人的所得級距，可以到「稅務計算」試算。
- 投入金額含買進手續費 0.1425%；可以買零股。
- 「每月存」的算法：每月初投入；配息在每一期結束時發放，勾選複利時全部買回。
- **殖利率高不代表比較好**：配息可能來自資本利得或收益平準金，股價下跌也會讓殖利率變高。
            """
        )


def page_not_found():
    (SECONDARY_BG, TEXT_COLOR, BORDER_COLOR, TRACK_COLOR,
     UP_COLOR, DOWN_COLOR, WARN_COLOR, ACCENT_COLOR) = _colors()
    st.warning("找不到這個頁面，請從左側選單重新選擇。")
    if st.button("回到首頁"):
        go_to("welcome")


# 頁面名稱 -> 畫面函式
PAGES = {
    "welcome": page_welcome,
    "home": page_home,
    "watchlist": page_watchlist,
    "stock_query": page_stock_query,
    "etf_query": page_etf_query,
    "pk_tool": page_pk_tool,
    "portfolio": page_portfolio,
    "market_index": page_market_index,
    "etf_rank": page_etf_rank,
    "dividend_goal": page_dividend_goal,
    "tax_calc": page_tax_calc,
}
