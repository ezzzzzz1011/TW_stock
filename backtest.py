"""
長期投資比較：過去回測與未來推估。

這個檔案只做計算、不連網，方便用假資料驗證。資料的取得在 data_api.fetch_longterm_series。

名詞：
  - 含息指數：股價漲跌加上「配息當天就再投入」的累積報酬，不扣任何費用。
    用來算年化報酬與最大跌幅，跟投入方式無關，方便不同標的公平比較。
  - 回測：照使用者的投入方式（單筆／定期定額、配息再投入或領出、手續費、二代健保、稅）
    逐日模擬，算出每天的總資產。
  - 推估：把歷史的「每月股價報酬＋每月配息率」隨機抽樣重組，模擬很多種可能的未來。
"""

from datetime import timedelta

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# 資料整理
# ---------------------------------------------------------------------------
def adjust_dividends_for_splits(dividends, splits):
    """
    把分割前的配息換算成分割後的基準。
    dividends：[(除息日, 每股配息), ...]，FinMind 給的是「當時」的金額
    splits：[(分割日, 比例), ...]，例如 0050 在 2025-06-11 一拆四 → (2025-06-11, 4.0)
    股價來源（yfinance）已經把分割前的股價除以比例，配息也要跟著除，否則會多算好幾倍。
    """
    out = []
    for day, amount in dividends:
        factor = 1.0
        for split_day, ratio in splits:
            if day < split_day and ratio and ratio > 0:
                factor *= ratio
        out.append((day, amount / factor))
    return out


def repair_split_gaps(prices, splits, tolerance=0.08):
    """
    修補「分割換算沒做完整」的股價。
    實際案例：yfinance 的 0050 在 2025-06-11 一拆四，但 2014 年以前的股價沒有除以 4，
    2013-12-31 是 58.70、隔天 2014-01-02 變成 14.64，看起來像單日暴跌 75%。
    不修的話，回測與推估都會被這一天拖垮。
    做法：在分割日之前，若某天的漲跌剛好等於 1／分割比例（誤差 8% 內），
    就把那天以前的股價都除以分割比例。回傳 (修補後的股價, 修補紀錄)。
    """
    prices = prices.astype(float).copy()
    fixes = []
    for split_day, ratio in splits:
        if not ratio or ratio <= 1:
            continue
        split_day = pd.Timestamp(split_day)
        while True:
            change = prices / prices.shift(1)
            target = 1 / ratio
            suspect = change[(change.index < split_day) & ((change - target).abs() <= target * tolerance)]
            if suspect.empty:
                break
            day = suspect.index[-1]
            prices[prices.index < day] = prices[prices.index < day] / ratio
            fixes.append((day, ratio))
    return prices, fixes


def align_dividends(prices, dividends):
    """
    把配息對到交易日：除息日剛好不是交易日（資料缺漏）時，算在下一個交易日。
    回傳 {交易日 Timestamp: 每股配息}。
    """
    index = prices.index
    out = {}
    if len(index) == 0:
        return out
    for day, amount in dividends:
        day = pd.Timestamp(day)
        # 股價範圍以外的配息一律不算。曾經的 bug：回測起始日以前的配息全被對到第一天，
        # 0050 十年回測第一天就多領了十年份的配息（約股價的 24%），最後資產高估約 20%；
        # 推估也一樣，2005～2008 年的配息全擠進 2009 年 1 月，變成一個假的超高配息月。
        if day < index[0] or day > index[-1]:
            continue
        pos = index.searchsorted(day)
        if pos < len(index) and amount > 0:
            key = index[pos]
            out[key] = out.get(key, 0.0) + float(amount)
    return out


def total_return_index(prices, dividends):
    """含息指數（起點為 1）：配息當天以收盤價再投入，不扣費用。"""
    div_map = align_dividends(prices, dividends)
    values = prices.to_numpy(dtype=float)
    idx = np.ones(len(values))
    for i in range(1, len(values)):
        div = div_map.get(prices.index[i], 0.0)
        idx[i] = idx[i - 1] * (values[i] + div) / values[i - 1]
    return pd.Series(idx, index=prices.index)


def max_drawdown(series):
    """最大跌幅（負數，例如 -0.35 代表從高點最多跌了 35%）。"""
    s = pd.Series(series, dtype=float)
    if s.empty:
        return 0.0
    return float((s / s.cummax() - 1).min())


def annualized(start_value, end_value, years):
    if start_value <= 0 or years <= 0:
        return 0.0
    return (end_value / start_value) ** (1 / years) - 1


def xirr(cashflows):
    """
    資金加權年化報酬（考慮每筆錢投入的時間）。
    cashflows：[(日期, 金額), ...]，投入為負、最後的資產為正。用二分法求解，找不到回傳 None。
    """
    if not cashflows:
        return None
    t0 = pd.Timestamp(cashflows[0][0])
    years = np.array([(pd.Timestamp(d) - t0).days / 365.25 for d, _ in cashflows])
    amounts = np.array([a for _, a in cashflows], dtype=float)

    def npv(rate):
        return float(np.sum(amounts / (1 + rate) ** years))

    lo, hi = -0.99, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if np.sign(f_lo) == np.sign(f_hi):
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-6:
            break
        if np.sign(f_mid) == np.sign(f_lo):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return (lo + hi) / 2


# ---------------------------------------------------------------------------
# 稅與二代健保
# ---------------------------------------------------------------------------
# 規則（與報稅頁相同，數值由呼叫端從 common 傳入）：
#   - 只有配息中的「股利所得（54C）」要課稅、扣二代健保；收益平準金、資本利得不用。
#   - 二代健保：單次 54C 金額達 2 萬元，扣 2.11%。
#   - 股利所得稅：每年二擇一，取較省的：
#       合併計稅 ＝ 54C × 級距稅率 − min(54C × 8.5%, 8 萬)（可以是負數＝退稅）
#       分開計稅 ＝ 54C × 28%
#   - 稅在隔年 5 月結算。
def dividend_tax(div54_year, bracket, credit_rate=0.085, credit_cap=80_000, separate_rate=0.28):
    """一年的 54C 股利要繳的稅（負數代表退稅）。bracket 為 None 時不計稅。可傳入 numpy 陣列。"""
    if bracket is None:
        return np.zeros_like(np.asarray(div54_year, dtype=float)) if np.ndim(div54_year) else 0.0
    d = np.asarray(div54_year, dtype=float)
    combined = d * bracket - np.minimum(d * credit_rate, credit_cap)
    separate = d * separate_rate
    out = np.minimum(combined, separate)
    return out if np.ndim(div54_year) else float(out)


def _nhi(div54, rate, threshold):
    """單次配息的二代健保：只看 54C 的金額是否達門檻。"""
    return np.where(div54 >= threshold, div54 * rate, 0.0)


# ---------------------------------------------------------------------------
# 過去回測
# ---------------------------------------------------------------------------
TAX_SETTLE_MONTH = 5     # 股利所得稅在隔年 5 月結算


def simulate_history(
    prices, dividends, start, *, lump=0.0, monthly=0.0, reinvest=True,
    fee_rate=0.001425, nhi_rate=0.0211, nhi_threshold=20_000,
    div54_ratio=1.0, tax_bracket=None, credit_rate=0.085, credit_cap=80_000, separate_rate=0.28,
    sell_cost_rate=0.0, pay_lag_days=28,
):
    """
    逐日模擬實際投資。每一天依序：
      1. 除息：用「前一天收盤時」持有的股數領配息（除息日當天才買的股票領不到）。
         配息中 div54_ratio 的部分算股利所得：只對這部分判斷二代健保門檻、扣 2.11%，並累計當年度 54C。
      2. 買進：第一個交易日投入單筆；每個月第一個交易日投入定期定額（第一個月也算）。扣手續費，可買零股。
      3. 配息入帳：除息後 pay_lag_days 天入帳；再投入就用當天收盤價買進，否則放著當現金。
      4. 稅：每年 5 月的第一個交易日結算前一年的股利所得稅；要繳就從資產扣（再投入時賣出等值股數），
         退稅就加回（再投入時買進）。
    每日總資產 ＝ 股票市值 ＋ 現金 ＋ 已除息未入帳的配息 − 還沒結算的稅。
    期末另外計算「全部賣出後實拿」：扣掉 sell_cost_rate（賣出手續費＋證交稅），年化報酬用這個數字算。
    """
    prices = prices[prices.index >= pd.Timestamp(start)]
    if prices.empty:
        return None
    div_map = align_dividends(prices, dividends)
    tax_kw = dict(credit_rate=credit_rate, credit_cap=credit_cap, separate_rate=separate_rate)

    shares = cash = invested = 0.0
    gross_total = net_total = nhi_total = tax_total = div54_total = 0.0
    div54_by_year = {}    # 還沒結算的年度 → 54C 合計
    pending = []          # [(入帳日, 實領金額)]
    flows = []            # 給 XIRR：投入為負
    rows = []
    prev_month = None

    def adjust_holdings(amount, price):
        """把錢加進（正）或扣出（負）資產：再投入模式用買賣股數，領出模式用現金。"""
        nonlocal shares, cash
        if reinvest:
            shares += (amount * (1 - fee_rate) if amount > 0 else amount) / price
        else:
            cash += amount

    for day, price in prices.items():
        price = float(price)

        # 1. 除息（先處理，今天買的股數不算）
        div = div_map.get(day, 0.0)
        if div > 0 and shares > 0:
            gross = shares * div
            div54 = gross * div54_ratio
            nhi = float(_nhi(div54, nhi_rate, nhi_threshold))
            net = gross - nhi
            gross_total += gross
            nhi_total += nhi
            net_total += net
            div54_total += div54
            div54_by_year[day.year] = div54_by_year.get(day.year, 0.0) + div54
            pending.append((day + timedelta(days=pay_lag_days), net))

        # 2. 買進
        if prev_month is None and lump > 0:
            shares += lump * (1 - fee_rate) / price
            invested += lump
            flows.append((day, -lump))
        if monthly > 0 and (prev_month is None or day.month != prev_month):
            shares += monthly * (1 - fee_rate) / price
            invested += monthly
            flows.append((day, -monthly))
        new_month = prev_month is not None and day.month != prev_month
        prev_month = day.month

        # 3. 配息入帳
        still = []
        for pay_day, amount in pending:
            if pay_day <= day:
                adjust_holdings(amount, price)
            else:
                still.append((pay_day, amount))
        pending = still

        # 4. 每年 5 月結算前一年的稅
        if new_month and day.month == TAX_SETTLE_MONTH:
            for year in [y for y in div54_by_year if y < day.year]:
                tax = dividend_tax(div54_by_year.pop(year), tax_bracket, **tax_kw)
                tax_total += tax
                adjust_holdings(-tax, price)

        accrued_tax = sum(dividend_tax(v, tax_bracket, **tax_kw) for v in div54_by_year.values())
        value = shares * price + cash + sum(a for _, a in pending) - accrued_tax
        rows.append((day, value, invested, net_total))

    daily = pd.DataFrame(rows, columns=["date", "value", "invested", "dividends_net"]).set_index("date")
    final = float(daily["value"].iloc[-1])
    last_price = float(prices.iloc[-1])
    sell_cost = shares * last_price * sell_cost_rate
    final_cash_out = final - sell_cost
    accrued_tax = sum(dividend_tax(v, tax_bracket, **tax_kw) for v in div54_by_year.values())
    flows.append((daily.index[-1], final_cash_out))
    return {
        "daily": daily,
        "final": final,
        "final_after_sell": final_cash_out,
        "sell_cost": sell_cost,
        "invested": invested,
        "gross_dividends": gross_total,
        "net_dividends": net_total,      # 已扣二代健保；稅另計在 tax
        "div54": div54_total,
        "nhi": nhi_total,
        "tax": tax_total + accrued_tax,  # 已結算＋尚未結算（負數＝退稅）
        "cash": cash,
        "irr": xirr(flows),
        "start": daily.index[0],
        "end": daily.index[-1],
    }


# ---------------------------------------------------------------------------
# 未來推估
# ---------------------------------------------------------------------------
BLOCK_MONTHS = 12     # 一次抽連續 12 個月，保留連續下跌（或上漲）的走勢


def _resample_month(series):
    """月底分組。pandas 2.2 起改用 "ME"，舊版只認得 "M"。"""
    try:
        return series.resample("ME")
    except ValueError:
        return series.resample("M")


def monthly_components(prices, dividends):
    """
    每月的「股價報酬」與「配息率」（該月配息 ÷ 上個月底股價）。
    推估時兩者一起抽樣，配息才能分開處理（扣二代健保、稅，或選擇不再投入）。
    """
    month_end = _resample_month(prices).last().dropna()
    div_map = align_dividends(prices, dividends)
    div_series = pd.Series(div_map, dtype=float)
    div_by_month = _resample_month(div_series).sum() if not div_series.empty else pd.Series(dtype=float)
    out = pd.DataFrame({"close": month_end})
    out["price_ret"] = out["close"].pct_change()
    out["div"] = div_by_month.reindex(out.index).fillna(0.0)
    out["div_yield"] = out["div"] / out["close"].shift(1)
    return out.dropna(subset=["price_ret", "div_yield"])[["price_ret", "div_yield"]]


def block_indices(n_hist, sims, months, rng, block=BLOCK_MONTHS):
    """
    循環區塊抽樣：每次隨機選一個起始月，往後連續取 block 個月；抽到資料尾端就接回開頭。
    「循環」是為了讓每個歷史月份被抽到的機率相同；不循環的話，最近幾個月只能出現在
    少數區塊裡，被抽到的次數偏少（實測會讓中位數明顯偏低）。
    """
    n_blocks = -(-months // block)
    starts = rng.integers(0, n_hist, size=(sims, n_blocks))
    idx = (starts[:, :, None] + np.arange(block)) % n_hist
    return idx.reshape(sims, n_blocks * block)[:, :months]


def simulate_future(
    components, years, *, lump=0.0, monthly=0.0, reinvest=True, fee_rate=0.001425,
    nhi_rate=0.0211, nhi_threshold=20_000, div54_ratio=None, tax_bracket=None,
    credit_rate=0.085, credit_cap=80_000, separate_rate=0.28, sell_cost_rate=None,
    sims=5000, seed=7, block=BLOCK_MONTHS,
):
    """
    components：{代號: monthly_components 的結果}，會先取所有標的共同的月份。
    每一次模擬，所有標的抽「同一批歷史月份」（循環區塊抽樣）：保留它們之間同漲同跌的關係。
    每個月依序：領配息（用月初的持股）→ 投入定期定額 → 股價漲跌 → 配息入帳（54C 扣二代健保）；
    每年 5 月結算前一年的股利所得稅；期末扣掉尚未結算的稅，另算全部賣出後實拿。
    div54_ratio、sell_cost_rate：{代號: 比例}，沒給的用 1.0 與 0。
    回傳 dict：months、period、invested_total、results{代號: {final, final_after_sell, paths}}、win。
    """
    codes = list(components)
    div54_ratio = div54_ratio or {}
    sell_cost_rate = sell_cost_rate or {}
    common = None
    for code in codes:
        idx = components[code].index
        common = idx if common is None else common.intersection(idx)
    if common is None or len(common) == 0:
        return None
    hist = {code: components[code].loc[common] for code in codes}

    months = int(years * 12)
    rng = np.random.default_rng(seed)
    pick = block_indices(len(common), sims, months, rng, block)
    tax_kw = dict(credit_rate=credit_rate, credit_cap=credit_cap, separate_rate=separate_rate)

    finals, finals_sell, paths = {}, {}, {}
    for code in codes:
        pr = hist[code]["price_ret"].to_numpy()[pick]
        dy = hist[code]["div_yield"].to_numpy()[pick]
        ratio = float(div54_ratio.get(code, 1.0))
        value = np.full(sims, lump * (1 - fee_rate), dtype=float)
        cash = np.zeros(sims)
        this_year = np.zeros(sims)     # 今年累計 54C
        last_year = np.zeros(sims)     # 去年的 54C，等 5 月結算
        track = np.empty((months, sims))

        def add(amount):
            nonlocal value, cash
            if reinvest:
                value = value + np.where(amount > 0, amount * (1 - fee_rate), amount)
            else:
                cash = cash + amount

        for m in range(months):
            gross = value * dy[:, m]          # 用月初持股領配息（這個月新投入的錢領不到）
            if monthly > 0:
                value = value + monthly * (1 - fee_rate)
            value = value * (1 + pr[:, m])
            div54 = gross * ratio
            add(gross - _nhi(div54, nhi_rate, nhi_threshold))
            this_year = this_year + div54
            if m % 12 == 11:                  # 年底：今年的 54C 移到「待結算」
                last_year, this_year = last_year + this_year, np.zeros(sims)
            if m % 12 == TAX_SETTLE_MONTH - 1 and m >= 12:   # 隔年 5 月結算
                add(-dividend_tax(last_year, tax_bracket, **tax_kw))
                last_year = np.zeros(sims)
            accrued = dividend_tax(last_year, tax_bracket, **tax_kw) + dividend_tax(this_year, tax_bracket, **tax_kw)
            track[m] = value + cash - accrued

        finals[code] = track[-1]
        finals_sell[code] = track[-1] - value * float(sell_cost_rate.get(code, 0.0))
        paths[code] = {p: np.percentile(track, p, axis=1) for p in (10, 50, 90)}

    # 勝負用「全部賣出後實拿」比較：這才是最後真正拿到手的錢
    if len(codes) == 2:
        a, b = codes
        win = {a: float(np.mean(finals_sell[a] > finals_sell[b])), b: float(np.mean(finals_sell[b] > finals_sell[a]))}
    else:
        stacked = np.vstack([finals_sell[c] for c in codes])
        best = np.argmax(stacked, axis=0)
        win = {c: float(np.mean(best == i)) for i, c in enumerate(codes)}

    return {
        "months": len(common),
        "period": (common[0], common[-1]),
        "invested_total": lump + monthly * months,
        "results": {
            c: {"final": finals[c], "final_after_sell": finals_sell[c], "paths": paths[c]} for c in codes
        },
        "win": win,
    }
