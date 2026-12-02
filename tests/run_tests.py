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
    section("長期投資比較：計算邏輯（用答案已知的假資料）")
    import numpy as np
    import backtest as bt

    T = pd.Timestamp
    adj = bt.adjust_dividends_for_splits([(T("2024-01-17"), 3.0), (T("2025-07-21"), 0.36)],
                                         [(T("2025-06-11"), 4.0)])
    check("分割前的配息除以分割比例（0050：3.0 → 0.75），分割後不變",
          abs(adj[0][1] - 0.75) < 1e-9 and abs(adj[1][1] - 0.36) < 1e-9, str(adj))

    days = pd.bdate_range("2013-12-20", periods=10)
    raw = pd.Series([58.7] * 5 + [14.64] * 5, index=days)
    fixed, fixes = bt.repair_split_gaps(raw, [(T("2025-06-11"), 4.0)])
    check("修補分割缺口：分割換算沒做完整的舊股價會自動除以 4",
          len(fixes) == 1 and abs(fixed.iloc[0] - 58.7 / 4) < 1e-9 and abs(fixed.iloc[-1] - 14.64) < 1e-9)
    normal, nofix = bt.repair_split_gaps(pd.Series([10.0, 10.2, 9.9], index=days[:3]), [(T("2025-06-11"), 4.0)])
    check("正常股價不會被誤修", not nofix and list(normal) == [10.0, 10.2, 9.9])

    irr = bt.xirr([(T("2020-01-01"), -100.0), (T("2021-01-01"), 110.0)])
    check("年化報酬（XIRR）：投入 100、一年後 110 → 10%", irr is not None and abs(irr - 0.10) < 0.002, f"{irr}")

    flat = pd.Series(10.0, index=pd.bdate_range("2020-01-01", periods=80))
    one_div = [(flat.index[10], 1.0)]
    zero_cost = dict(fee_rate=0.0, nhi_rate=0.0211, nhi_threshold=20_000)
    r1 = bt.simulate_history(flat, one_div, flat.index[0], lump=1000, reinvest=True, **zero_cost)
    r2 = bt.simulate_history(flat, one_div, flat.index[0], lump=1000, reinvest=False, **zero_cost)
    check("配息再投入：100 股 × 1 元 = 100 元，買回 10 股，最後 1,100 元",
          abs(r1["final"] - 1100) < 1e-6 and r1["cash"] == 0, f"{r1['final']}")
    check("配息領出：股數不變，100 元留在現金，最後同樣 1,100 元",
          abs(r2["final"] - 1100) < 1e-6 and abs(r2["cash"] - 100) < 1e-6)
    r3 = bt.simulate_history(flat, one_div, flat.index[0], lump=300_000, reinvest=True, **zero_cost)
    check("單次配息 30,000 元達門檻，扣二代健保 2.11% = 633 元", abs(r3["nhi"] - 633) < 1e-6, f"{r3['nhi']}")
    r4 = bt.simulate_history(flat, one_div, flat.index[0], lump=100_000, reinvest=True, **zero_cost)
    check("單次配息 10,000 元未達門檻，不扣二代健保", r4["nhi"] == 0)
    r5 = bt.simulate_history(flat, [], flat.index[0], monthly=1000, **zero_cost)
    check("定期定額：每月第一個交易日投入（80 個交易日跨 4 個月 → 4,000 元）", r5["invested"] == 4000, f"{r5['invested']}")

    # ---- 回測起始日以前、股價資料以後的配息都不能算進來 ----
    early = [(T("2015-07-01"), 5.0), (T("2016-07-01"), 5.0), (flat.index[10], 1.0), (T("2030-01-01"), 9.0)]
    r_early = bt.simulate_history(flat, early, flat.index[0], lump=1000, reinvest=True, **zero_cost)
    check("起始日以前、資料範圍以後的配息不算（只領到期間內的 1 元）",
          abs(r_early["gross_dividends"] - 100) < 1e-6 and abs(r_early["final"] - 1100) < 1e-6,
          f"配息 {r_early['gross_dividends']}／最後 {r_early['final']}")
    # 每月配息率 ＝ 當月配息 ÷ 上個月底股價，第一個月沒有「上個月底」，所以期間內的配息放在第二個月
    early_m = [(T("2015-07-01"), 5.0), (flat.index[30], 1.0), (T("2030-01-01"), 9.0)]
    mc = bt.monthly_components(flat, early_m)
    check("推估的每月配息率也不含範圍外的配息（只有 1 元 ÷ 10 元 = 10%）",
          abs(mc["div_yield"].sum() - 0.1) < 1e-9, f"{mc['div_yield'].sum()}")

    # ---- 股利所得稅：合併計稅（抵減 8.5%，上限 8 萬）與 28% 分開計稅取較省的 ----
    check("級距 5%、股利 10 萬：合併計稅 5,000 − 8,500 = 退 3,500",
          abs(bt.dividend_tax(100_000, 0.05) - (-3_500)) < 1e-6, f"{bt.dividend_tax(100_000, 0.05)}")
    check("級距 12%、股利 10 萬：淨稅 3,500（不是 12,000）",
          abs(bt.dividend_tax(100_000, 0.12) - 3_500) < 1e-6)
    check("級距 40%、股利 10 萬：合併 31,500 比分開 28,000 貴，改用分開計稅 28,000",
          abs(bt.dividend_tax(100_000, 0.40) - 28_000) < 1e-6)
    check("股利 200 萬、級距 20%：抵減只到上限 8 萬 → 400,000 − 80,000 = 320,000",
          abs(bt.dividend_tax(2_000_000, 0.20) - 320_000) < 1e-6)
    check("不計稅時稅額為 0", bt.dividend_tax(100_000, None) == 0)

    # ---- 54C：只有股利所得要扣二代健保，門檻也只看 54C 的金額 ----
    r6 = bt.simulate_history(flat, one_div, flat.index[0], lump=300_000, div54_ratio=0.5, **zero_cost)
    check("配息 30,000、54C 只佔一半（15,000）未達 2 萬門檻：不扣二代健保", r6["nhi"] == 0, f"{r6['nhi']}")
    r7 = bt.simulate_history(flat, one_div, flat.index[0], lump=600_000, div54_ratio=0.5, **zero_cost)
    check("配息 60,000、54C 30,000 達門檻：只扣 54C 的 2.11% = 633", abs(r7["nhi"] - 633) < 1e-6, f"{r7['nhi']}")

    # ---- 除息日當天才買的股數領不到配息 ----
    month_days = pd.bdate_range("2021-01-01", "2021-03-31")
    flat2 = pd.Series(10.0, index=month_days)
    feb_first = next(d for d in month_days if d.month == 2)
    r8 = bt.simulate_history(flat2, [(feb_first, 1.0)], month_days[0], monthly=1000, **zero_cost)
    check("2 月第一個交易日除息、同一天定期定額：只有 1 月買的 100 股領配息（100 元，不是 200）",
          abs(r8["gross_dividends"] - 100) < 1e-6, f"{r8['gross_dividends']}")

    # ---- 股利所得稅隔年 5 月結算 ----
    two_years = pd.Series(10.0, index=pd.bdate_range("2021-01-04", "2022-12-30"))
    div_2021 = [(T("2021-07-01"), 1.0)]
    r9 = bt.simulate_history(two_years, div_2021, two_years.index[0], lump=1_000_000, reinvest=False,
                             tax_bracket=0.40, **zero_cost)
    expect_tax = bt.dividend_tax(100_000, 0.40)
    before_may = r9["daily"].loc["2022-04-29", "value"]
    after_may = r9["daily"].loc["2022-05-02", "value"]
    check("2021 年的股利稅在 2022 年 5 月結算，結算前已預先扣除（資產不會在 5 月突然掉一截）",
          abs(r9["tax"] - expect_tax) < 1e-6 and abs(before_may - after_may) < 1e-6,
          f"稅 {r9['tax']:,.0f}／4/29 {before_may:,.0f}／5/2 {after_may:,.0f}")

    # ---- 期末全部賣出的成本 ----
    r10 = bt.simulate_history(flat, [], flat.index[0], lump=1_000_000, sell_cost_rate=0.002425, **zero_cost)
    check("全部賣出後實拿 = 市值 × (1 − 0.2425%)",
          abs(r10["final_after_sell"] - 1_000_000 * (1 - 0.002425)) < 1e-6, f"{r10['final_after_sell']:,.2f}")

    # ---- 循環區塊抽樣：每段是連續 12 個月，抽到尾端接回開頭 ----
    idx = bt.block_indices(30, 200, 36, np.random.default_rng(1), block=12)
    blocks = idx.reshape(200, 3, 12)
    consecutive = ((np.diff(blocks, axis=2) % 30) == 1).all()
    counts = np.bincount(idx.ravel(), minlength=30)
    check("區塊抽樣：每 12 個月是連續的（尾端接回開頭）", bool(consecutive) and idx.shape == (200, 36))
    check("循環抽樣：每個月份被抽到的次數差不多（最後幾個月不會偏少）",
          counts.min() > 0.7 * counts.mean(), f"最少 {counts.min()}／平均 {counts.mean():.0f}")

    comp = pd.DataFrame({"price_ret": [0.01] * 24, "div_yield": [0.0] * 24},
                        index=pd.date_range("2020-01-31", periods=24, freq="30D"))
    fut = bt.simulate_future({"A": comp, "B": comp}, 10, lump=1000, fee_rate=0.0, sims=50)
    expect = 1000 * 1.01 ** 120
    check("推估：每月固定 +1%，10 年後 = 1000 × 1.01^120",
          np.allclose(fut["results"]["A"]["final"], expect), f"{fut['results']['A']['final'][0]:.2f} / {expect:.2f}")

    section("長期投資比較：真實資料與畫面")
    s50, s56 = d.fetch_longterm_series("0050"), d.fetch_longterm_series("0056")
    check("0050、0056 都有資料，配息來自 FinMind", s50 and s56 and s50["div_source"] == "FinMind")
    jumps = (s50["prices"] / s50["prices"].shift(1)).dropna()
    check("0050 修補 2014 年的分割缺口後，沒有單日腰斬或翻倍",
          bool(s50["fixes"]) and ((jumps > 0.5) & (jumps < 2.0)).all(), str(s50["fixes"]))
    import yfinance as yf
    start10 = s50["end"] - pd.DateOffset(years=10)
    adj_close = yf.Ticker("0050.TW").history(period="max", auto_adjust=True)["Close"].dropna()
    adj_close.index = pd.to_datetime(adj_close.index).tz_localize(None).normalize()
    a = adj_close[adj_close.index >= start10]
    p = s50["prices"][s50["prices"].index >= start10]
    tri = bt.total_return_index(p, s50["dividends"])
    span = (p.index[-1] - p.index[0]).days / 365.25
    mine, yahoo = bt.annualized(tri.iloc[0], tri.iloc[-1], span), bt.annualized(a.iloc[0], a.iloc[-1], span)
    check("0050 近 10 年含息年化報酬，與 Yahoo 還原股價相差 0.5% 以內",
          abs(mine - yahoo) < 0.005, f"自己算 {mine:.2%} / Yahoo {yahoo:.2%}")
    # 回測函式本身也要對答案：不扣任何費用、配息當天再投入時，單筆投入的結果必須等於含息指數。
    # （曾經漏了這項檢查：起始日以前的配息被算進第一天，最後資產高估約 20% 卻沒被發現。）
    for code, s in (("0050", s50), ("0056", s56)):
        rr = bt.simulate_history(s["prices"], s["dividends"], start10, lump=1_000_000, reinvest=True,
                                 fee_rate=0.0, nhi_rate=0.0, pay_lag_days=0)
        pp = s["prices"][s["prices"].index >= rr["start"]]
        tri_c = bt.total_return_index(pp, s["dividends"])
        expect_final = 1_000_000 * tri_c.iloc[-1] / tri_c.iloc[0]
        check(f"{code} 回測（不扣費用）＝ 含息指數，誤差 0.01% 以內",
              abs(rr["final"] / expect_final - 1) < 1e-4, f"回測 {rr['final']:,.0f}／含息指數 {expect_final:,.0f}")

    at = new_app()
    login(at, "amy", "0000")
    goto(at, "home")
    check("工具箱有「進入長期投資比較」", "進入長期投資比較" in [b.label for b in at.button])
    next(b for b in at.button if b.label == "進入長期投資比較").click()
    at.run()
    check("點進去是長期投資比較頁、沒有錯誤", at.session_state["page"] == "longterm" and not at.exception, errors(at))
    wins = [s.value for s in at.success]
    check("過去回測有結論（誰的資產最多）", any("最後資產最多" in w for w in wins), wins[0][:60] if wins else "")
    check("未來推估有勝出機率", any("5,000 次模擬中" in w for w in wins))
    tables = [getattr(f.value, "data", f.value) for f in at.dataframe]
    check("回測表與推估表各 2 列", len(tables) == 2 and all(len(t) == 2 for t in tables),
          str([len(t) for t in tables]))
    future_t = tables[1]
    guide = next((i.value for i in at.info if "怎麼看這張表" in i.value), "")
    first_row = future_t.iloc[0]
    check("推估表下方有「怎麼看這張表」，舉例的數字跟表格第一列一致",
          bool(guide) and first_row["悲觀（後 10%）"] in guide and first_row["一般（中位數）"] in guide
          and first_row["樂觀（前 10%）"] in guide, guide[:80])
    notes = " ".join(m for m in md(at) if "一般情況最多" in m)
    check("自動寫出重點：一般情況最多、最兩極、最穩",
          "一般情況最多" in notes and "結果最兩極" in notes and "最穩" in notes, notes[:80])
    check("推估提醒歷史從 2009 年開始、不含 2008 年金融海嘯",
          any("不包含 2008 年金融海嘯" in i.value for i in at.info))
    hist_t = tables[0]
    check("回測表有「全部賣出後實拿」與「股利所得稅」欄",
          {"全部賣出後實拿", "股利所得稅"} <= set(hist_t.columns), str(list(hist_t.columns)))

    def future_mid(row=0):
        t = [getattr(f.value, "data", f.value) for f in at.dataframe][1]
        return float(str(t.iloc[row]["一般（中位數）"]).replace(",", ""))

    mid_nominal = future_mid()
    at.checkbox(key="lt_real").check()
    at.run()
    mid_real = future_mid()
    check("勾選換算成今天的購買力：10 年、通膨 2% → 中位數 ÷ 1.02^10",
          abs(mid_real - mid_nominal / 1.02 ** 10) < 2, f"{mid_nominal:,.0f} → {mid_real:,.0f}")
    at.checkbox(key="lt_real").uncheck()
    at.run()

    def hist_tax(row):
        t = [getattr(f.value, "data", f.value) for f in at.dataframe][0]
        return str(t.iloc[row]["股利所得稅"])

    at.selectbox(key="lt_tax").select("5%")
    at.run()
    check("級距 5%：股利所得稅顯示為退稅", hist_tax(1).startswith("退"), hist_tax(1))
    at.selectbox(key="lt_tax").select("40%")
    at.run()
    tax_full = float(hist_tax(1).replace(",", ""))
    at.number_input(key="lt_54c_0056").set_value(50)
    at.run()
    tax_half = float(hist_tax(1).replace(",", ""))
    check("0056 的 54C 改成 50%，股利所得稅大約減半",
          0.4 < tax_half / tax_full < 0.6 and not at.exception, f"{tax_full:,.0f} → {tax_half:,.0f}")
    at.number_input(key="lt_54c_0056").set_value(100)
    at.selectbox(key="lt_tax").select("不計稅")
    at.run()

    pages_mod = sys.modules["pages"]
    check("賠錢機率：0 → 寫明都沒賠；0.3% → 不到 1%；12% → 12%",
          pages_mod._lose_text(0).startswith("0%") and pages_mod._lose_text(0.003) == "不到 1%"
          and pages_mod._lose_text(0.12) == "12%")
    at.text_input(key="lt_codes").input("0050, 0056, 006208")
    at.run()
    tables = [getattr(f.value, "data", f.value) for f in at.dataframe]
    check("改成 3 檔比較，表格變 3 列，推估改顯示各自成為最高的機率",
          not at.exception and all(len(t) == 3 for t in tables)
          and any("各自成為資產最多的機率" in s.value for s in at.success), errors(at))
    at.text_input(key="lt_codes").input("0050, 00878")
    at.run()
    check("共同歷史不到 10 年時，提醒是哪一檔限制了期間、建議改比上市較久的",
          any("受限於最晚上市" in i.value and "00878" in i.value for i in at.info),
          next((i.value[:60] for i in at.info if "共同歷史" in i.value), "沒有出現"))
    at.text_input(key="lt_codes").input("0050, 0056")
    at.run()
    check("0050、0056（2009 年起有資料）不會出現期間太短的提醒",
          not any("受限於最晚上市" in i.value for i in at.info))
    at.text_input(key="lt_codes").input("0050, 0056, 006208")
    at.run()
    at.selectbox(key="lt_reinvest").select("配息領出（不再投入）")
    at.run()
    check("切換配息領出沒有錯誤，並說明最後資產含配息現金",
          not at.exception and any("配息現金" in c.value for c in at.caption))
    at.text_input(key="lt_codes").input("0050")
    at.run()
    check("只填 1 檔時提示至少要 2 檔", any("至少 2 檔" in i.value for i in at.info))
    at.text_input(key="lt_codes").input("0050, 9999X")
    at.run()
    check("查不到的代號會顯示錯誤", any("9999X" in e.value for e in at.error) and not at.exception)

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
