"""
端對端測試：用 Streamlit AppTest 實際跑整個網站。

執行方式（在專案根目錄）：
    pip install -r requirements.txt
    python tests/run_tests.py

需要網路：會實際呼叫 FinMind（不帶 token）、yfinance、證交所、櫃買中心。
Google Sheets 與 Fugle 用 tests/fakes.py 的替身，不會碰到正式資料。
全部通過時結束代碼為 0，有失敗為 1。
"""

import os
import re
import sys
import traceback
import warnings
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fakes  # noqa: E402

fakes.install()
warnings.filterwarnings("ignore")

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

d = fakes.patch_data_api()
APP = os.path.join(fakes.REPO_DIR, "testapp.py")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def section(title):
    print(f"\n=== {title} ===", flush=True)


# ---------------- 測試資料 ----------------
d.user_sheet.rows += [
    ["amy", "0000"],        # 舊的明碼密碼，0 開頭
    ["bob", "secret1"],
    ["eason", "1111"],
    ["victim", "pw9999"],   # 專門給登入鎖定測試用
    ["boss", "pw1234"],     # tests/.streamlit/secrets.toml 裡的管理員
]
d.portfolio_sheet.rows.append([
    "amy",
    # 「代碼」是數字 50：模擬以前被 pandas 存壞的資料；2330 分兩列
    '[{"代碼":50,"名稱":"元大台灣50","張數":1,"戰略屬性":""},'
    '{"代碼":"2330","名稱":"台積電","張數":2,"戰略屬性":""},'
    '{"代碼":"2330","名稱":"台積電","張數":3,"戰略屬性":""}]',
])
d.get_cloud_users.clear()


def new_app(secrets=None):
    at = AppTest.from_file(APP, default_timeout=180)
    for k, v in (secrets or {}).items():
        at.secrets[k] = v
    at.run()
    return at


def login(at, user, pw):
    at.text_input(key="l_user").input(user)
    at.text_input(key="l_pw").input(pw)
    next(b for b in at.button if b.label == "確認登入").click()
    at.run()
    return bool(at.session_state["logged_in"])


def goto(at, page):
    at.session_state["page"] = page
    at.run()


def errors(at):
    return "; ".join(str(e.value)[:200] for e in at.exception)


def md(at):
    return [m.value for m in at.markdown]


try:
    # ================================================================
    section("登入與密碼")
    at = new_app()
    check("登入頁沒有程式錯誤", not at.exception, errors(at))
    check("錯誤密碼登不進去", not login(at, "amy", "0001"))
    at = new_app()
    check("0 開頭的舊明碼密碼 0000 可登入", login(at, "amy", "0000"))
    stored = next(r for r in d.user_sheet.rows if r[0] == "amy")[1]
    check("登入後明碼自動換成雜湊", stored.startswith("pbkdf2_sha256$"), stored[:30] + "...")
    pf = at.session_state["portfolio"]
    check("被存壞的代碼 50 讀取後變回 0050", list(pf["代碼"]) == ["0050", "2330", "2330"], str(list(pf["代碼"])))
    at = new_app()
    check("換成雜湊後同一組密碼仍可登入", login(at, "amy", "0000"))
    at = new_app()
    check("換成雜湊後錯誤密碼仍登不進去", not login(at, "amy", "000"))

    at = new_app()
    at.text_input(key="r_user").input("carol")
    at.text_input(key="r_pw").input("0123")
    at.text_input(key="r_confirm").input("0123")
    next(b for b in at.button if b.label == "提交註冊").click()
    at.run()
    carol = next((r for r in d.user_sheet.rows if r[0] == "carol"), None)
    # 不能用「雜湊裡不含 0123」來判斷：雜湊是隨機的十六進位字串，碰巧含有 0123 的機率約 0.1%
    check("新註冊帳號只存雜湊",
          carol is not None and carol[1].startswith("pbkdf2_sha256$") and carol[1] != "0123"
          and d.verify_password("0123", carol[1]) and not d.verify_password("0124", carol[1]))
    at = new_app()
    check("新註冊帳號 carol / 0123 可登入", login(at, "carol", "0123"))

    # ================================================================
    section("登入失敗次數限制")
    for i in range(d.LOGIN_MAX_FAILURES):
        at = new_app()
        login(at, "victim", f"wrong{i}")
    at = new_app()
    ok = login(at, "victim", "pw9999")
    msgs = [e.value for e in at.error]
    check(f"連錯 {d.LOGIN_MAX_FAILURES} 次後，正確密碼也暫時登不進去", not ok)
    check("畫面顯示「失敗次數過多」與等待分鐘數", any("失敗次數過多" in m and "5 分鐘" in m for m in msgs), str(msgs))
    at = new_app()
    check("其他帳號不受影響", login(at, "bob", "secret1"))
    remaining = d.login_lock_remaining("victim")
    check("鎖定時間約 5 分鐘", d.LOGIN_LOCK_SECONDS - 10 <= remaining <= d.LOGIN_LOCK_SECONDS, f"{remaining} 秒")
    # 模擬鎖定時間已過：把到期時間改成 1 秒前（不去動全域時鐘，以免影響 Streamlit 本身）
    guard = d._login_guard()
    with guard["lock"]:
        guard["locked_until"]["victim"] = d.time.time() - 1
    at = new_app()
    check("鎖定時間過後可以正常登入", login(at, "victim", "pw9999"))
    for i in range(d.LOGIN_MAX_FAILURES - 1):
        at = new_app()
        login(at, "bob", f"wrong{i}")
    at = new_app()
    check(f"只錯 {d.LOGIN_MAX_FAILURES - 1} 次不會被鎖", login(at, "bob", "secret1"))

    # ================================================================
    section("管理員權限")
    base = {"finmind": {"token": "x"}, "fugle": {"token": "x"}, "gcp_service_account": {"type": "service_account"}}
    cases = [
        ("沒有設定 [admin]", {}, False, "沒有 [admin]"),
        ("正確設定", {"admin": {"users": ["eason"]}}, True, "有"),
        ("漏寫 [admin] 那一行", {"gcp_service_account": {"type": "service_account", "users": ["eason"]}}, False,
         "被寫進了 [gcp_service_account]"),
        ("大小寫不同", {"admin": {"users": ["Eason"]}}, False, "大小寫不一致"),
        ("名單裡是別人", {"admin": {"users": ["boss"]}}, False, "不在名單中"),
        ("users 寫成單一字串", {"admin": {"users": "eason"}}, True, "有"),
    ]
    for name, extra, want_btn, want_text in cases:
        at = new_app({**base, **extra})
        login(at, "eason", "1111")
        cap = next((c.value for c in at.caption if c.value.startswith("管理員權限")), "（沒有出現）")
        has_btn = "清除全站資料快取" in [b.label for b in at.button]
        check(f"{name}：按鈕{'有' if want_btn else '無'}、說明正確",
              has_btn == want_btn and want_text in cap and not at.exception, cap)

    # ================================================================
    section("每一頁在兩種主題下都能正常顯示")
    at = new_app()
    login(at, "boss", "pw1234")
    for theme in ("dark", "light"):
        at.session_state["theme"] = theme
        for page in list(sys.modules["pages"].PAGES) + ["no_such_page"]:
            goto(at, page)
            check(f"[{theme}] {page}", not at.exception, errors(at))
    goto(at, "no_such_page")
    check("不存在的頁面顯示提示", any("找不到這個頁面" in w.value for w in at.warning))

    # ================================================================
    section("個股分析：本益比河流圖")
    at.session_state["theme"] = "dark"
    goto(at, "stock_query")
    at.text_input[0].input("2330")
    starts = {}
    for years in (3, 5, 10):
        at.selectbox[0].select(years)
        at.run()
        texts = md(at)
        table = next((t for t in texts if "styled-table" in t and "本益比區間" in t), "")
        rows = re.findall(r"<tr style='([^']*)'><td>([^<(]+)", table)
        highlighted = [label.strip() for style, label in rows if "background-color" in style]
        box = next((t for t in texts if "系統判讀" in t), "")
        m = re.search(r"font-weight:bold; color:[^;]+;'>([^<]+)</div>", box)
        verdict = m.group(1) if m else None
        band = d.analyze_pe_band("2330", years)
        price = d.get_stock_info("2330")["price"]
        zone = next((z for z in band.get("zones", []) if z["label"] == verdict), None)
        inside = zone is not None and (zone["price_lo"] is None or price > zone["price_lo"]) and (
            zone["price_hi"] is None or price <= zone["price_hi"])
        cap = next((c.value for c in at.caption if c.value.startswith("取樣 ")), "")
        starts[years] = cap
        check(f"近 {years} 年：沒有錯誤、只標亮一列且與判讀一致",
              not at.exception and highlighted == [verdict], f"判讀={verdict} 標亮={highlighted}")
        check(f"近 {years} 年：股價確實落在「{verdict}」區間", inside)
        check(f"近 {years} 年：實際涵蓋接近 {years} 年", band.get("covered_years", 0) >= years - 0.5, cap)
        date_line = next((t for t in texts if "資料日期：" in t), "")
        check(f"近 {years} 年：資料日期顯示報價的交易日", d.get_stock_info("2330")["date"] in date_line, date_line)
    check("3／5／10 年的取樣起點都不同", len(set(starts.values())) == 3, str(starts))

    orig = d.fetch_quarterly_financials
    fake_q = [{"date": f"{y}-{m:02d}-{dd}", "eps": -0.5, "net_income": -500.0}
              for y in (2024, 2025, 2026) for m, dd in ((3, 31), (6, 30), (9, 30), (12, 31))
              if f"{y}-{m:02d}" <= "2026-06"]
    d.fetch_quarterly_financials = lambda s, days=900: (sorted(fake_q, key=lambda q: q["date"], reverse=True), None)
    d.analyze_pe_band.clear()
    loss = d.analyze_pe_band("2330", 5)
    d.fetch_quarterly_financials = orig
    d.analyze_pe_band.clear()
    check("近四季虧損時不估價並說明原因", not loss["success"] and "虧損" in loss["msg"], loss.get("msg", ""))

    # ================================================================
    section("EPS 備援（FinMind 失效時）")
    table = d.fetch_exchange_pe_table()
    n = {k: sum(v["source"] == k for v in table.values()) for k in ("twse", "tpex")}
    check("證交所（上市）可反推 EPS", n["twse"] > 700, f"{n['twse']} 檔")
    check("櫃買中心（上櫃）可反推 EPS", n["tpex"] > 500, f"{n['tpex']} 檔")
    d.fetch_quarterly_financials = lambda s, days=900: ([], "模擬 FinMind 失效")
    r_tpex, r_twse = d.get_ttm_eps("8069"), d.get_ttm_eps("2330")
    d.fetch_quarterly_financials = orig
    check("上櫃 8069 改用櫃買中心", r_tpex.get("source") == "tpex" and "櫃買中心" in r_tpex.get("method", ""),
          r_tpex.get("method", r_tpex.get("msg")))
    check("上市 2330 改用證交所", r_twse.get("source") == "twse" and "證交所" in r_twse.get("method", ""),
          r_twse.get("method", r_twse.get("msg")))

    # ================================================================
    section("配息")
    tw = d.fetch_dividend_history_super("3045")
    check("台灣大 2026 年配息含公積（4.744 元）",
          any(x["date"].startswith("2026") and abs(x["amount"] - 4.74428) < 0.01 for x in tw), str(tw[:1]))
    tcc = d.fetch_dividend_history_super("1101")
    check("台泥 2026 年只發公積 0.8 元也有算到",
          any(x["date"].startswith("2026") and abs(x["amount"] - 0.8) < 1e-6 for x in tcc), str(tcc[:1]))
    for code, label in (("2330", "季"), ("2412", "年"), ("0050", "半年"), ("00919", "季"), ("00937B", "月")):
        got = d.infer_frequency(d.fetch_dividend_history_super(code))[1]
        check(f"{code} 判斷為{label}配", got == label, got)

    # ================================================================
    section("ETF 頁")
    for code, want in (("00919", "以最近 4 次配息加總"), ("00937B", "平均 × 12 次推估"),
                       ("0050", "以最近 2 次配息加總"), ("2412", "以最新一次配息作為年配息")):
        goto(at, "etf_query")
        at.text_input(key="etf_symbol_input").input(code)
        next(b for b in at.button if b.label == "開始計算").click()
        at.run()
        caps = [c.value for c in at.caption if "預估年配息以" in c.value]
        check(f"{code}：說明「{want}」", bool(caps) and want in caps[0] and not at.exception,
              caps[0] if caps else errors(at) or "沒有出現")

    # ================================================================
    section("我的資產")
    at = new_app()
    login(at, "amy", "0000")
    goto(at, "portfolio")
    next(b for b in at.button if b.label == "開始計算當前市值").click()
    at.run()
    frames = [getattr(f.value, "data", f.value) for f in at.dataframe]
    res = next((f for f in frames if "持有價值" in f.columns), None)
    row = res[res["代碼"] == "2330"] if res is not None else pd.DataFrame()
    check("2330 分兩列（2 張 + 3 張）合計 5 張", len(row) == 1 and float(row["張數"].iloc[0]) == 5.0,
          str(row.to_dict("records")))
    def market_result():
        fs = [getattr(f.value, "data", f.value) for f in at.dataframe]
        return next((f for f in fs if "持有價值" in f.columns), None)

    def calendar_table():
        fs = [getattr(f.value, "data", f.value) for f in at.dataframe]
        return next((f for f in fs if "預估入帳金額" in f.columns), None)

    at.slider[0].set_value(90)
    at.run()
    check("動到領息月曆的滑桿，市值結果不會消失", market_result() is not None)
    next(n for n in at.number_input if n.label == "請輸入總成本").set_value(500_000)
    at.run()
    check("改總成本，市值結果照樣顯示（報酬用新的總成本計算）",
          market_result() is not None and any("500,000" in m for m in md(at)))
    next(b for b in at.button if b.label == "生成我的專屬領息月曆").click()
    at.run()
    check("領息月曆按鈕沒有錯誤", not at.exception, errors(at))
    check("按下領息月曆後，市值結果仍在", market_result() is not None)
    cal_t = calendar_table()
    check("領息月曆有「代碼」與「名稱」兩欄，名稱不是代碼",
          cal_t is not None and {"代碼", "名稱"} <= set(cal_t.columns)
          and (cal_t["名稱"] != cal_t["代碼"]).all(),
          None if cal_t is None else str(list(zip(cal_t["代碼"], cal_t["名稱"]))))
    rows_120 = None if cal_t is None else len(cal_t)
    at.slider[0].set_value(7)
    at.run()
    cal_7 = calendar_table()
    check("拉滑桿只改月曆的顯示範圍，不用重新按",
          cal_t is not None and (cal_7 is None or len(cal_7) <= rows_120) and not at.exception,
          f"90 天 {rows_120} 筆 → 7 天 {0 if cal_7 is None else len(cal_7)} 筆")
    next(b for b in at.button if b.label == "登出系統").click()
    at.run()
    check("登出時清掉市值與月曆的暫存結果",
          "pf_result" not in at.session_state and "pf_calendar" not in at.session_state)
    at = new_app()
    login(at, "amy", "0000")   # 後面的報稅測試要用登入中的畫面
    st.session_state["portfolio"] = pd.DataFrame([{"代碼": "2330", "名稱": "", "張數": 1.0, "戰略屬性": ""}])
    edited = pd.DataFrame([{"代碼": "2330", "名稱": "", "張數": 5.0, "戰略屬性": ""}])
    cal = d.generate_user_calendar(edited)
    amt = d.get_dividend_calendar("2330")["amount"]
    check("月曆依畫面上的 5 張計算，不是儲存的 1 張",
          cal is not None and int(cal["預估入帳金額"].iloc[0]) == int(amt * 5 * 1000))

    # ================================================================
    section("股利報稅")
    goto(at, "tax_calc")
    ni = {n.label: n for n in at.number_input}
    ni["報稅人(爸爸) 薪資"].set_value(1_000_000)
    ni["全年利息所得 (存款、債券利息等，全家加總)"].set_value(300_000)
    ni["一般免稅額人數 (本人/配偶/受扶養親屬)"].set_value(1)
    ni["滿70歲：本人/配偶/受扶養直系尊親屬人數"].set_value(1)
    ni[next(k for k in ni if k.startswith("就讀大專以上子女"))].set_value(2)
    at.run()
    tuition = [n for n in at.number_input if n.label.startswith("第 ") and "學費" in n.label]
    check("填 2 位子女時出現 2 個學費欄位", len(tuition) == 2)
    tuition[0].set_value(30_000)
    tuition[1].set_value(10_000)
    at.run()
    texts = " ".join(md(at))
    cfg = sys.modules["common"].TAX_CONFIG[max(sys.modules["common"].TAX_CONFIG)]
    exemption = cfg["exemption"] + cfg["exemption_70"]
    check("報稅頁沒有錯誤", not at.exception, errors(at))
    check("儲蓄投資扣除額 = min(利息 30 萬, 上限 27 萬)", "儲蓄投資特別扣除額：**270,000**" in texts)
    check("教育學費 = min(3 萬, 2.5 萬) + 1 萬 = 35,000", "<td>35,000</td>" in texts)
    check("綜合所得總額含利息：100 萬 + 30 萬", "1,300,000 元" in texts)
    check(f"免稅額 = 一般 1 人 + 70 歲 1 人 = {exemption:,}", f"<td>{exemption:,}</td>" in texts)

    # ================================================================
    section("大盤")
    amount, change, pct, dt = d.fetch_market_turnover()
    check("成交金額有資料", amount is not None, f"{dt} {amount:,.0f} 億" if amount else "")
    orig_month = d._fetch_turnover_month

    def fake_month(day_obj):
        if day_obj.month == datetime.now(d.tw_tz).month:
            return [(date(2026, 11, 2), 5.0e11)]
        return [(date(2026, 10, 29), 4.0e11), (date(2026, 10, 30), 4.5e11)]

    d._fetch_turnover_month = fake_month
    d.fetch_market_turnover.clear()
    _, c2, p2, d2 = d.fetch_market_turnover()
    d._fetch_turnover_month = orig_month
    d.fetch_market_turnover.clear()
    check("月初只有一筆時，跟上個月最後一天比較", d2 == "11/02" and abs(c2 - 500) < 1e-6 and abs(p2 - 11.111) < 0.01,
          f"{d2} {c2:+.0f} 億 ({p2:+.2f}%)")

    # ================================================================
    section("資料日期")
    today = datetime.now(d.tw_tz).strftime("%Y-%m-%d")
    check("報價是今天：只顯示日期", d.quote_date_text({"date": today}) == today)
    check("報價是之前的交易日：標示最近一個交易日",
          d.quote_date_text({"date": "2026-01-02"}) == "2026-01-02（最近一個交易日）")
    check("沒有報價日期：顯示今天", d.quote_date_text({}) == today and d.quote_date_text(None) == today)
    check("日期格式不對時不採用", d._quote_date("abc") == "" and d._quote_date(1685338200) == "")

    # ================================================================
    section("ETF 殖利率排行")
    rank, rinfo = d.etf_yield_ranking()
    check("排行有資料、上市上櫃都有", len(rank) > 150 and {"0056", "00679B"} <= set(rank["代號"]),
          f"{len(rank)} 檔，錯誤 {rinfo['errors']}")
    check("依近12個月殖利率由高到低排序",
          rank["近12個月殖利率(%)"].is_monotonic_decreasing)
    check("年化殖利率是數值欄（無法推估時顯示空白，不會出現 None）",
          rank["年化殖利率(%)"].dtype.kind == "f")
    row56 = rank[rank["代號"] == "0056"].iloc[0]
    row919 = rank[rank["代號"] == "00919"].iloc[0]
    row50 = rank[rank["代號"] == "0050"].iloc[0]
    check("季配附上除息月份：0056 是 1·4·7·10 月、00919 是 3·6·9·12 月",
          row56["配息頻率"] == "季配（1·4·7·10月）" and row919["配息頻率"] == "季配（3·6·9·12月）",
          f"{row56['配息頻率']} / {row919['配息頻率']}")
    check("非季配不加月份（0050 半年配）", row50["配息頻率"] == "半年配", row50["配息頻率"])
    fm56 = d.fetch_dividend_history_super("0056")
    start = rinfo["start"].strftime("%Y-%m-%d")
    fm_ttm = round(sum(x["amount"] for x in fm56 if x["date"] >= start), 4)
    check("0056 近12個月配息與 FinMind 一致", abs(row56["近12個月配息"] - fm_ttm) < 1e-6,
          f"交易所 {row56['近12個月配息']} / FinMind {fm_ttm}")
    check("0056 殖利率 = 配息 ÷ 收盤價",
          abs(row56["近12個月殖利率(%)"] - round(row56["近12個月配息"] / row56["收盤價"] * 100, 2)) < 1e-9)
    check("類型判斷：00679B 債券型、00981T 平衡型、00981D 債券型",
          d.etf_type("00679B") == "債券型" and d.etf_type("00981T") == "平衡型" and d.etf_type("00981D", "主動中信非投等債") == "債券型")
    check("代碼後綴：6488.TWO→6488、00679B.TWO→00679B、2330.tw→2330（不會殘留 O）",
          d.clean_code("6488.TWO") == "6488" and d.clean_code("00679B.TWO") == "00679B"
          and d.clean_code("2330.tw") == "2330" and d.clean_code(" 0050 ") == "0050")
    check("民國日期三種寫法都能解析",
          d._roc_text_to_date("1151105") == date(2026, 11, 5)
          and d._roc_text_to_date("115年01月22日") == date(2026, 1, 22)
          and d._roc_text_to_date("114/11/10") == date(2025, 11, 10))

    # 櫃買中心連不上：要顯示提示，而且失敗不能被快取（恢復後重新整理就要有資料）
    orig_tpex = d._tpex_exdiv_chunk

    def broken(a, b):
        raise RuntimeError("模擬櫃買中心連線失敗")

    d._tpex_exdiv_chunk = broken
    bad, bad_info = d.etf_yield_ranking()
    d._tpex_exdiv_chunk = orig_tpex
    good, good_info = d.etf_yield_ranking()
    check("櫃買中心失敗時，上市 ETF 照樣列出並標示錯誤",
          "櫃買中心" in bad_info["errors"] and "0056" in set(bad["代號"]) and "00679B" not in set(bad["代號"]))
    check("恢復連線後立刻有上櫃 ETF（失敗沒有被快取）",
          not good_info["errors"] and "00679B" in set(good["代號"]))

    at = new_app()
    login(at, "amy", "0000")
    goto(at, "home")
    check("工具箱有「進入殖利率排行」", "進入殖利率排行" in [b.label for b in at.button])
    next(b for b in at.button if b.label == "進入殖利率排行").click()
    at.run()
    check("點進去是殖利率排行頁", at.session_state["page"] == "etf_rank" and not at.exception, errors(at))

    def rank_table():
        value = next(f.value for f in at.dataframe)
        return getattr(value, "data", value)   # Styler -> DataFrame

    t = rank_table()
    check("預設顯示前 20 名", len(t) == 20 and list(t["排名"]) == list(range(1, 21)))
    check("表格裡沒有空值（無法推估的年化殖利率以 -1 存、顯示成「—」，不會出現 None）",
          t["年化殖利率"].notna().all() and ((t["年化殖利率"] >= 0) | (t["年化殖利率"] == -1)).all())
    at.selectbox(key="etf_rank_size").select("前 50 名")
    at.run()
    check("選前 50 名顯示 50 檔", len(rank_table()) == 50)
    at.selectbox(key="etf_rank_size").select("全部")
    at.run()
    check("選全部顯示所有 ETF", len(rank_table()) == len(good), f"{len(rank_table())} / {len(good)}")
    at.selectbox(key="etf_rank_type").select("債券型")
    at.run()
    t = rank_table()
    check("類型選債券型只剩債券型", len(t) > 50 and set(t["類型"]) == {"債券型"})
    at.selectbox(key="etf_rank_type").select("全部")
    at.selectbox(key="etf_rank_sort").select("年化殖利率（依最新配息推估）")
    at.run()
    t = rank_table()
    check("依年化殖利率排序且沒有空值",
          t["年化殖利率"].notna().all() and t["年化殖利率"].is_monotonic_decreasing)
    at.selectbox(key="etf_rank_size").select("前 20 名")
    at.run()
    first = rank_table().iloc[0]["代號"]
    at.selectbox(key="etf_rank_pick").select(at.selectbox(key="etf_rank_pick").options[0])
    next(b for b in at.button if b.label == "用 ETF 分析檢視").click()
    at.run()
    check("「用 ETF 分析檢視」跳到 ETF 分析並帶入代號",
          at.session_state["page"] == "etf_query" and at.session_state["etf_symbol_input"] == first
          and not at.exception, f"{at.session_state['page']} {at.session_state['etf_symbol_input']} / {first}")

    # ================================================================
    section("存股目標計算機：計算（答案已知）")
    cm = sys.modules["common"]
    check("月配、每月 1 萬：每次 1 萬未達 2 萬門檻，一年只需 12 萬（不扣健保）",
          abs(cm.goal_annual_gross(10_000, 12) - 120_000) < 1e-6)
    check("季配、每月 2 萬：每次 6 萬要扣健保，一年需 240,000 ÷ 0.9789",
          abs(cm.goal_annual_gross(20_000, 4) - 240_000 / (1 - 0.0211)) < 1e-6)
    check("月配每股一年 1.2 元、每月 1 萬 → 剛好 100,000 股（10 張）",
          cm.shares_for_goal(10_000, 1.2, 12) == 100_000)
    sh = cm.shares_for_goal(20_000, 2.0, 4)
    check("季配每股一年 2 元、每月 2 萬 → 122,587 股，扣健保後每次 ≥ 6 萬、少一股就不夠",
          sh == 122_587 and sh * 0.5 * (1 - 0.0211) >= 60_000 > (sh - 1) * 0.5 * (1 - 0.0211), str(sh))
    check("張數顯示：12345 → 12 張 345 股、3000 → 3 張、500 → 500 股",
          (cm.lots_text(12345), cm.lots_text(3000), cm.lots_text(500)) == ("12 張 345 股", "3 張", "500 股"))
    # 股價 10、一年配 1 元（月配）、每月存 1 萬、目標月領 1,000 → 需要 12,000 股
    # 不再投入：每月買 10,000 ÷ (10 × 1.001425) = 998.58 股 → 第 13 個月才超過 12,000 股
    r = cm.months_to_goal(10, 1.0, 12, 10_000, 0, 1_000, reinvest=False)
    check("不再投入：第 13 個月達標、投入本金 13 萬", r["months"] == 13 and r["invested"] == 130_000, str(r["months"]))
    r2 = cm.months_to_goal(10, 1.0, 12, 10_000, 0, 1_000, reinvest=True)
    check("配息再投入會比較快（12 個月）", r2["months"] == 12, str(r2["months"]))
    check("達標當月的每月平均股息 ≥ 目標，前一個月 < 目標",
          r2["income"][-1] >= 1_000 > r2["income"][-2])
    r3 = cm.months_to_goal(10, 1.0, 12, 0, 200_000, 1_000)
    check("本金已經夠：0 個月", r3["months"] == 0)
    r4 = cm.months_to_goal(10, 1.0, 12, 0, 0, 1_000, max_months=24)
    check("沒投入也沒本金：達不到（None）", r4["months"] is None)
    check("持有 10,000 股、季配一年 2 元：每次 5,000 未達門檻，一年 20,000",
          cm.holding_income(10_000, 2.0, 4) == (5_000, 20_000))
    p, y = cm.holding_income(100_000, 2.0, 4)
    check("持有 100,000 股、季配一年 2 元：每次 50,000 扣健保 → 48,945，一年 195,780",
          abs(p - 48_945) < 1e-6 and abs(y - 195_780) < 1e-6, f"{p} {y}")
    check("沒配息的股票：0 元", cm.holding_income(5_000, 0, 1) == (0, 0))

    section("存股目標計算機：畫面")
    at = new_app()       # 舊版 Streamlit 的 AppTest 沿用上一頁的元件狀態換頁會出錯，開新的
    login(at, "amy", "0000")
    goto(at, "home")
    check("工具箱有「進入存股目標計算機」", "進入存股目標計算機" in [b.label for b in at.button])
    next(b for b in at.button if b.label == "進入存股目標計算機").click()
    at.run()
    check("點進去是存股目標頁", at.session_state["page"] == "dividend_goal" and not at.exception, errors(at))

    def goal_table():
        value = at.dataframe[-1].value      # 「手上有這些」模式的輸入表格也算 dataframe，結果表在最後
        return getattr(value, "data", value)

    gm = sys.modules["pages"].GOAL_MODES
    t = goal_table()
    check("預設是「手上有這些」：0056、00878 各 10 張", len(t) == 2 and list(t["持有"]) == ["10 張", "10 張"]
          and not at.exception, f"{list(t.columns)} {errors(at)}")
    i56 = d.get_safe_data_etf("0056")
    per, year = cm.holding_income(10_000, d.annualize(i56["raw_divs"], i56["multiplier"]), i56["multiplier"])
    check("0056 10 張：每月平均與直接計算一致", abs(t.iloc[0]["每月平均(元)"] - year / 12) < 0.01,
          f"{t.iloc[0]['每月平均(元)']:.0f} / {year / 12:.0f}")
    total = t["每月平均(元)"].sum()
    check("結論的每月合計 = 表格加總", any(f"{total:,.0f}" in s.value and "每月平均約可領" in s.value
                                           for s in at.success), f"{total:,.0f}")

    next(b for b in at.button if b.label == "📥 帶入我的資產").click()
    at.run()
    t = goal_table()
    check("帶入我的資產：0050 1 張、2330 兩列合併成 5 張",
          list(t["標的"].str.split().str[0]) == ["0050", "2330"] and list(t["持有"]) == ["1 張", "5 張"]
          and any("已帶入我的資產，共 2 檔" in s.value for s in at.success) and not at.exception,
          f"{list(t['標的'])} {list(t['持有'])} {errors(at)}")
    at.run()
    check("帶入後再操作，表格維持帶入的內容", list(goal_table()["持有"]) == ["1 張", "5 張"])
    next(b for b in at.button if b.label == "登出系統").click()
    at.run()
    login(at, "bob", "secret1")
    goto(at, "dividend_goal")
    t = goal_table()
    check("登出換人後，表格回到預設（看不到上一位的持股）",
          list(t["標的"].str.split().str[0]) == ["0056", "00878"], str(list(t["標的"])))
    next(b for b in at.button if b.label == "📥 帶入我的資產").click()
    at.run()
    check("沒有持股的帳號：提示先去「我的資產」填寫",
          any("還沒有持股" in w.value for w in at.warning) and not at.exception, errors(at))

    at.radio(key="goal_mode").set_value(gm[1])
    at.run()
    t = goal_table()
    check("切到「要買多少」：預設 3 檔都算得出來", len(t) == 3, str(list(t["標的"])))
    check("有一句結論（最省的是…）", any("最省的是" in s.value for s in at.success))
    row = t.iloc[0]
    info = d.get_safe_data_etf("0056")
    dps = d.annualize(info["raw_divs"], info["multiplier"])
    want = cm.shares_for_goal(20_000, dps, info["multiplier"])
    check("0056 需要的股數、金額與直接計算一致",
          row["需要買"] == cm.lots_text(want) and abs(row["需要投入(元)"] - want * info["price"] * 1.001425) < 1,
          f"{row['需要買']} / {cm.lots_text(want)}")
    at.text_input(key="goal_codes").input("0056, 9999X")
    at.run()
    check("查不到的代號會提示並略過", any("9999X" in w.value for w in at.warning) and len(goal_table()) == 1)
    at.text_input(key="goal_codes").input("0056, 00878, 00919, 0050, 2330, 2412")
    at.run()
    check("超過 5 檔也全部列出（不限檔數）", len(goal_table()) == 6, str(len(goal_table())))
    at.text_input(key="goal_codes").input("0056, 00878, 00919")
    at.radio(key="goal_mode").set_value(gm[2])
    at.run()
    t = goal_table()
    check("切到「每月存」：3 列、有需要多久、有圖", len(t) == 3 and "需要多久" in t.columns
          and len(at.get("plotly_chart")) == 1 and not at.exception, errors(at))
    check("每月存 1 萬、月領 2 萬：每檔都在 50 年內達標", all("達不到" not in s for s in t["需要多久"]),
          str(list(t["需要多久"])))
    at.number_input(key="goal_monthly").set_value(0)
    at.run()
    check("每月 0 元、沒有本金：顯示達不到", any("達不到目標" in w.value for w in at.warning) and not at.exception)

    # ================================================================
    section("主題（深色／淺色）")
    import plotly.express as px

    common = sys.modules["common"]
    css_by_theme = {}
    for theme in ("dark", "light"):
        st.session_state["theme"] = theme
        captured = []
        orig_md = common.st.markdown
        common.st.markdown = lambda body, **kw: captured.append(body)
        try:
            common.inject_css()
        finally:
            common.st.markdown = orig_md
        css_by_theme[theme] = captured[0]
    dark_css, light_css = css_by_theme["dark"], css_by_theme["light"]
    captured = []
    orig_md = common.st.markdown
    common.st.markdown = lambda body, **kw: captured.append(body)
    try:
        common.inject_css(hide_stale=True)
    finally:
        common.st.markdown = orig_md
    check("換頁時才藏起上一頁的殘留畫面（同一頁操作不藏）",
          'data-stale="true"' in captured[0] and 'data-stale="true"' not in light_css)
    check("淺色模式的表格會反相成淺色、深色模式不會",
          "invert(1)" in light_css and "invert(1)" not in dark_css)
    for kind in ("Info", "Success", "Warning", "Error"):
        check(f"提示框 {kind} 兩種主題都有設定顏色",
              f"stAlertContent{kind}" in light_css and f"stAlertContent{kind}" in dark_css)
    for sel in ("stSelectbox", "stExpander", "stNumberInputStepUp", "stTextInputRootElement",
                "stBaseButton-secondary", "stBaseLinkButton-secondary", "stCheckbox", "#portal"):
        check(f"CSS 有涵蓋 {sel}", sel in light_css)
    check("文字顏色規則沒有強制 span（否則漲跌的紅綠字會被蓋掉）",
          not re.search(r"(^|[\s,])span\s*,", light_css.split("/* ---------- 輸入框")[0]))

    st.session_state["theme"] = "light"
    lp = common.palette()
    st.session_state["theme"] = "dark"
    dp = common.palette()
    check("淺色主題用較深的漲跌色（白底看得清楚）",
          lp["UP_COLOR"] != dp["UP_COLOR"] and lp["DOWN_COLOR"] != dp["DOWN_COLOR"]
          and lp["WARN_COLOR"] != dp["WARN_COLOR"])

    st.session_state["theme"] = "light"
    fig = px.line(pd.DataFrame({"x": [1, 2], "y": [1, 2]}), x="x", y="y")
    fig.update_layout(margin=dict(t=20))
    common.style_plotly(fig)
    check("圖表跟著淺色主題", fig.layout.template.layout.paper_bgcolor in (None, "white") and
          fig.layout.font.color == lp["TEXT_COLOR"])
    check("圖表自己設的邊距保留，沒設的用緊湊邊距",
          fig.layout.margin.t == 20 and fig.layout.margin.l == 10 and fig.layout.margin.b == 10)
    st.session_state["theme"] = "dark"

except Exception:
    traceback.print_exc()
    check("測試腳本執行完畢", False, "見上方錯誤")

passed = sum(ok for _, ok in results)
print(f"\n共 {len(results)} 項，通過 {passed} 項，失敗 {len(results) - passed} 項")
sys.exit(0 if passed == len(results) else 1)
