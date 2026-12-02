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
    for day, amount in dividends:
        pos = index.searchsorted(pd.Timestamp(day))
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
# 過去回測
# ---------------------------------------------------------------------------
def simulate_history(
    prices, dividends, start, *, lump=0.0, monthly=0.0, reinvest=True,
    fee_rate=0.001425, nhi_rate=0.0211, nhi_threshold=20_000, tax_rate=0.0, pay_lag_days=28,
):
    """
    逐日模擬實際投資。
      - 第一個交易日投入單筆；每個月第一個交易日投入定期定額（第一個月也算）。
      - 買進扣手續費，可買零股（股數不取整數）。
      - 除息日：配息 ＝ 持有股數 × 每股配息；單次達二代健保門檻就扣補充保費，再扣自訂稅負。
      - 配息在除息日後 pay_lag_days 天入帳：再投入就用當天收盤價買進，否則放著當現金。
      - 尚未入帳的配息也算在總資產裡（已經確定會拿到），除息日資產才不會突然掉一截。
    回傳 dict：daily（每日資產表）與各項統計。
    """
    prices = prices[prices.index >= pd.Timestamp(start)]
    if prices.empty:
        return None
    div_map = align_dividends(prices, dividends)

    shares = cash = invested = 0.0
    gross_total = net_total = nhi_total = tax_total = 0.0
    pending = []          # [(入帳日, 實領金額)]
    flows = []            # 給 XIRR：投入為負
    rows = []
    prev_month = None

    for day, price in prices.items():
        price = float(price)
        if prev_month is None:
            if lump > 0:
                shares += lump * (1 - fee_rate) / price
                invested += lump
                flows.append((day, -lump))
        if monthly > 0 and (prev_month is None or day.month != prev_month):
            shares += monthly * (1 - fee_rate) / price
            invested += monthly
            flows.append((day, -monthly))
        prev_month = day.month

        div = div_map.get(day, 0.0)
        if div > 0 and shares > 0:
            gross = shares * div
            nhi = gross * nhi_rate if gross >= nhi_threshold else 0.0
            tax = gross * tax_rate
            net = gross - nhi - tax
            gross_total += gross
            nhi_total += nhi
            tax_total += tax
            net_total += net
            pending.append((day + timedelta(days=pay_lag_days), net))

        still = []
        for pay_day, amount in pending:
            if pay_day <= day:
                if reinvest:
                    shares += amount * (1 - fee_rate) / price
                else:
                    cash += amount
            else:
                still.append((pay_day, amount))
        pending = still

        value = shares * price + cash + sum(a for _, a in pending)
        rows.append((day, value, invested, net_total))

    daily = pd.DataFrame(rows, columns=["date", "value", "invested", "dividends_net"]).set_index("date")
    final = float(daily["value"].iloc[-1])
    flows.append((daily.index[-1], final))
    return {
        "daily": daily,
        "final": final,
        "invested": invested,
        "gross_dividends": gross_total,
        "net_dividends": net_total,
        "nhi": nhi_total,
        "tax": tax_total,
        "cash": cash,
        "irr": xirr(flows),
        "start": daily.index[0],
        "end": daily.index[-1],
    }


# ---------------------------------------------------------------------------
# 未來推估
# ---------------------------------------------------------------------------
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


def simulate_future(
    components, years, *, lump=0.0, monthly=0.0, reinvest=True, fee_rate=0.001425,
    nhi_rate=0.0211, nhi_threshold=20_000, tax_rate=0.0, sims=5000, seed=7,
):
    """
    components：{代號: monthly_components 的結果}，會先取所有標的共同的月份。
    每一次模擬，所有標的抽「同一批歷史月份」：保留它們之間的連動（同漲同跌），比較才公平。
    回傳 dict：months（共同歷史月數）、period、results{代號: {final, paths(10/50/90)}}、
    invested_total、win（兩檔時是前者勝過後者的機率；多檔時是各自成為最高的機率）。
    """
    codes = list(components)
    common = None
    for code in codes:
        idx = components[code].index
        common = idx if common is None else common.intersection(idx)
    if common is None or len(common) == 0:
        return None
    hist = {code: components[code].loc[common] for code in codes}

    months = int(years * 12)
    rng = np.random.default_rng(seed)
    pick = rng.integers(0, len(common), size=(sims, months))

    finals, paths = {}, {}
    for code in codes:
        pr = hist[code]["price_ret"].to_numpy()[pick]
        dy = hist[code]["div_yield"].to_numpy()[pick]
        value = np.full(sims, lump * (1 - fee_rate), dtype=float)
        cash = np.zeros(sims)
        track = np.empty((months, sims))
        for m in range(months):
            if monthly > 0:
                value += monthly * (1 - fee_rate)
            gross = value * dy[:, m]
            value *= 1 + pr[:, m]
            nhi = np.where(gross >= nhi_threshold, gross * nhi_rate, 0.0)
            net = gross - nhi - gross * tax_rate
            if reinvest:
                value += net * (1 - fee_rate)
            else:
                cash += net
            track[m] = value + cash
        finals[code] = track[-1]
        paths[code] = {p: np.percentile(track, p, axis=1) for p in (10, 50, 90)}

    if len(codes) == 2:
        a, b = codes
        win = {a: float(np.mean(finals[a] > finals[b])), b: float(np.mean(finals[b] > finals[a]))}
    else:
        stacked = np.vstack([finals[c] for c in codes])
        best = np.argmax(stacked, axis=0)
        win = {c: float(np.mean(best == i)) for i, c in enumerate(codes)}

    return {
        "months": len(common),
        "period": (common[0], common[-1]),
        "invested_total": lump + monthly * months,
        "results": {c: {"final": finals[c], "paths": paths[c]} for c in codes},
        "win": win,
    }
