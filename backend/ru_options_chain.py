#!/usr/bin/env python3
"""
上期所天然橡胶 (RU) 真实期权链聚合与历史回填模块（纯标准库 Black-76，零第三方数值依赖）

核心职责：
1. 实时双源获取 RU 期权链：
   - 优先：天勤 TqSdk 实时盘口（盘中买卖中价/最新价/持仓量/成交量/真实到期日）
   - 兜底与历史回填：上期所官方期权日报 (shfe.com.cn option kx{YYYYMMDD}.dat)
2. 末日期权防失真：剩余工作日 <= 5 天时自动切换至次主力月份（01 -> 05 -> 09 -> 01）
3. 精确计算 TimesFM 9 列模式所需的 4 维真实期权特征：
   - atm_iv   : 平值隐含波动率 (%)
   - skew_25d : 25Δ 线性插值偏度 = IV(25Δ Put) - IV(25Δ Call) (%)
   - pcr_oi   : 持仓量认沽/认购比 (Put OI / Call OI)
   - pcr_vol  : 成交量认沽/认购比 (Put Vol / Call Vol)
   同时产出 iv_rank (近 60 期分位)、call_wall、put_wall、max_pain、gamma_trigger、regime。
"""

from __future__ import annotations

import calendar
import datetime
import json
import math
import re
import time
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

SHANGHAI_TZ = datetime.timezone(datetime.timedelta(hours=8))
CONTRACT_MULTIPLIER = 10.0  # RU 期货/期权合约乘数：10 吨/手
RISK_FREE_RATE = 0.02
TICK_SIZE = 5.0
ROLL_WORKDAYS_THRESHOLD = 5  # 距到期 <= 5 个工作日切换次主力月期权

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.shfe.com.cn/",
}


def round_tick(price: float) -> float:
    if price is None or math.isnan(price) or math.isinf(price):
        return 0.0
    return float(round(price / TICK_SIZE) * TICK_SIZE)


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "--", "nan", "NaN", "None"):
        return None
    try:
        v = float(s)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except ValueError:
        return None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black76_price_greeks(
    f_price: float,
    strike: float,
    t_years: float,
    r: float,
    sigma: float,
    is_call: bool,
) -> Tuple[float, float, float, float]:
    """Black-76 期货期权定价，返回 (price, delta, gamma, vega)。"""
    if f_price <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        intrinsic = max(0.0, f_price - strike) if is_call else max(0.0, strike - f_price)
        delta = (1.0 if f_price > strike else 0.0) if is_call else (-1.0 if f_price < strike else 0.0)
        return intrinsic, delta, 0.0, 0.0

    sqrt_t = math.sqrt(t_years)
    vol_t = sigma * sqrt_t
    df = math.exp(-r * t_years)
    d1 = (math.log(f_price / strike) + 0.5 * sigma * sigma * t_years) / vol_t
    d2 = d1 - vol_t

    nd1 = _norm_cdf(d1)
    nd2 = _norm_cdf(d2)
    pdf1 = _norm_pdf(d1)

    if is_call:
        price = df * (f_price * nd1 - strike * nd2)
        delta = df * nd1
    else:
        price = df * (strike * (1.0 - nd2) - f_price * (1.0 - nd1))
        delta = -df * (1.0 - nd1)

    gamma = df * pdf1 / (f_price * vol_t)
    vega = df * f_price * pdf1 * sqrt_t
    return price, delta, gamma, vega


def implied_volatility_b76(
    market_price: float,
    f_price: float,
    strike: float,
    t_years: float,
    r: float,
    is_call: bool,
) -> Optional[float]:
    """二分法反推 Black-76 隐含波动率（小数形式，如 0.24 表示 24%）。"""
    if market_price <= 0 or f_price <= 0 or strike <= 0 or t_years <= 0:
        return None
    df = math.exp(-r * t_years)
    intrinsic = df * (max(0.0, f_price - strike) if is_call else max(0.0, strike - f_price))
    if market_price <= intrinsic + 1e-6:
        return None

    lo, hi = 0.03, 2.00
    p_lo = black76_price_greeks(f_price, strike, t_years, r, lo, is_call)[0]
    p_hi = black76_price_greeks(f_price, strike, t_years, r, hi, is_call)[0]
    if market_price < p_lo or market_price > p_hi:
        return None

    for _ in range(44):
        mid = 0.5 * (lo + hi)
        p_mid = black76_price_greeks(f_price, strike, t_years, r, mid, is_call)[0]
        if abs(p_mid - market_price) < 0.02:
            return mid
        if p_mid < market_price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def normalize_ru_contract(contract: str) -> str:
    """将 SHFE.ru2705 / RU2705 / ru2705 规范为小写短代码 ru2705。"""
    s = (contract or "").strip()
    if "." in s:
        s = s.split(".")[-1]
    m = re.search(r"(ru\d{4})", s, flags=re.I)
    return m.group(1).lower() if m else "ru2705"


def next_dominant_ru_contract(short_contract: str) -> str:
    """按上期所 RU 主力换月规律（01 -> 05 -> 09 -> 次年01）推算次主力合约。"""
    m = re.match(r"ru(\d{2})(\d{2})", short_contract.lower())
    if not m:
        return short_contract.lower()
    yy = int(m.group(1))
    mm = int(m.group(2))
    if mm < 5:
        return f"ru{yy:02d}05"
    if mm < 9:
        return f"ru{yy:02d}09"
    return f"ru{(yy + 1) % 100:02d}01"


def estimate_ru_option_expiry(short_contract: str, ref_date: datetime.date) -> datetime.date:
    """估算上期所 RU 期权到期日：交割月前一个月的倒数第 5 个工作日。"""
    m = re.match(r"ru(\d{2})(\d{2})", short_contract.lower())
    if not m:
        return ref_date + datetime.timedelta(days=60)
    yy = 2000 + int(m.group(1))
    mm = int(m.group(2))
    exp_y, exp_m = (yy - 1, 12) if mm == 1 else (yy, mm - 1)
    last_day = calendar.monthrange(exp_y, exp_m)[1]
    workdays = [
        datetime.date(exp_y, exp_m, d)
        for d in range(1, last_day + 1)
        if datetime.date(exp_y, exp_m, d).weekday() < 5
    ]
    return workdays[-5] if len(workdays) >= 5 else datetime.date(exp_y, exp_m, max(1, last_day - 5))


def count_workdays_between(start_date: datetime.date, end_date: datetime.date) -> int:
    if end_date <= start_date:
        return 0
    days = (end_date - start_date).days
    return sum(1 for i in range(1, days + 1) if (start_date + datetime.timedelta(days=i)).weekday() < 5)


def select_active_option_contract(contract: str, ref_date: datetime.date) -> Tuple[str, bool]:
    """若当前主力月期权剩余工作日 <= 5 天，自动切次主力月防止末日 Gamma/IV 失真。"""
    short_c = normalize_ru_contract(contract)
    exp = estimate_ru_option_expiry(short_c, ref_date)
    wd = count_workdays_between(ref_date, exp)
    if wd <= ROLL_WORKDAYS_THRESHOLD:
        return next_dominant_ru_contract(short_c), True
    return short_c, False


def _interpolate_delta_iv(points: List[Tuple[float, float]], target_abs_delta: float = 0.25) -> Optional[float]:
    """
    在 (abs(delta), iv_pct) 有效点集中按 |Delta| 线性插值求 25Δ IV。
    points: [(abs_delta, iv_pct), ...]
    """
    valid = sorted(
        [(d, iv) for d, iv in points if 0.05 <= d <= 0.85 and 3.0 <= iv <= 150.0],
        key=lambda x: x[0],
    )
    if not valid:
        return None

    # 寻找严格夹逼 target_abs_delta 的相邻两档
    lower = [p for p in valid if p[0] <= target_abs_delta]
    upper = [p for p in valid if p[0] >= target_abs_delta]
    if lower and upper:
        d1, iv1 = lower[-1]
        d2, iv2 = upper[0]
        if abs(d2 - d1) < 1e-6:
            return round(iv1, 3)
        w = (target_abs_delta - d1) / (d2 - d1)
        return round(iv1 + w * (iv2 - iv1), 3)

    # 若未能双向夹逼，取距离 0.25 最近且偏差 <= 0.15 的档位
    nearest = min(valid, key=lambda x: abs(x[0] - target_abs_delta))
    if abs(nearest[0] - target_abs_delta) <= 0.15:
        return round(nearest[1], 3)
    return None


def compute_iv_rank(current_iv: float, historical_ivs: Sequence[float]) -> Optional[float]:
    """计算近 60 期 IV Rank (0-100)。历史样本不足 5 条时返回 None。"""
    vals = [float(x) for x in historical_ivs if x is not None and 2.0 <= float(x) <= 180.0]
    if len(vals) < 5:
        return None
    window = vals[-60:]
    lo = min(window)
    hi = max(window)
    if hi - lo < 0.2:
        return 50.0
    rank = (current_iv - lo) / (hi - lo) * 100.0
    return round(max(0.0, min(100.0, rank)), 2)


def _fetch_shfe_option_json_for_date(trade_date: datetime.date, timeout: float = 4.0) -> Optional[Dict[str, Any]]:
    ds = trade_date.strftime("%Y%m%d")
    url = f"https://www.shfe.com.cn/data/tradedata/option/dailydata/kx{ds}.dat"
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
        if txt and txt.lstrip().startswith("{"):
            return json.loads(txt)
    except Exception:
        return None
    return None


def _parse_shfe_option_payload(
    payload: Dict[str, Any], target_short_contract: Optional[str] = None
) -> Tuple[str, float, List[Dict[str, Any]]]:
    """
    从 SHFE 期权日报 JSON 中提取 RU 活跃主力月份期权链。
    若 target_short_contract 未指定，自动选择总持仓量最大的 RU 期权月份。
    返回 (short_contract, spot_est, rows)。
    """
    raw_list = payload.get("o_curinstrument", [])
    by_under: Dict[str, List[Dict[str, Any]]] = {}
    oi_by_under: Dict[str, float] = {}

    for r in raw_list:
        under = str(r.get("UNDERLYINGINSTRID", "")).strip().lower()
        inst = str(r.get("INSTRUMENTID", "")).strip()
        if not under:
            m_u = re.match(r"(ru\d{4})", inst, flags=re.I)
            under = m_u.group(1).lower() if m_u else ""
        if not re.match(r"^ru\d{4}$", under):
            continue

        strike = _to_float(r.get("STRIKEPRICE"))
        if strike is None or strike <= 0:
            m_k = re.search(r"[CP](\d+)$", inst, flags=re.I)
            strike = float(m_k.group(1)) if m_k else None
        if not strike:
            continue

        opt_type = str(r.get("OPTIONSTYPE", "")).strip()
        if opt_type == "1" or re.search(r"C\d+$", inst, flags=re.I):
            side = "C"
        elif opt_type == "2" or re.search(r"P\d+$", inst, flags=re.I):
            side = "P"
        else:
            continue

        px = (
            _to_float(r.get("SETTLEMENTPRICE"))
            or _to_float(r.get("CLOSEPRICE"))
            or _to_float(r.get("PRESETTLEMENTPRICE"))
            or 0.0
        )
        oi = float(_to_float(r.get("OPENINTEREST")) or 0.0)
        vol = float(_to_float(r.get("VOLUME")) or 0.0)
        oi_by_under[under] = oi_by_under.get(under, 0.0) + oi
        by_under.setdefault(under, []).append(
            {
                "symbol": f"SHFE.{inst}",
                "strike": float(strike),
                "side": side,
                "price": float(px),
                "oi": oi,
                "volume": vol,
                "exchange_delta": _to_float(r.get("DELTA")),
                "spread_ratio": 0.0,
            }
        )

    if not by_under:
        return "", 0.0, []

    chosen = target_short_contract.lower() if target_short_contract else ""
    if chosen not in by_under or oi_by_under.get(chosen, 0.0) <= 0:
        chosen = max(oi_by_under.keys(), key=lambda u: oi_by_under[u])

    rows = by_under[chosen]
    # 通过看涨-看跌平价 (C - P ≈ F - K) 反推标的期货隐含价格作为日报缺失现货价时的兜底
    c_map = {r["strike"]: r["price"] for r in rows if r["side"] == "C" and r["price"] > 0}
    p_map = {r["strike"]: r["price"] for r in rows if r["side"] == "P" and r["price"] > 0}
    parity_ests: List[Tuple[float, float]] = []
    for k in sorted(set(c_map.keys()) & set(p_map.keys())):
        diff = abs(c_map[k] - p_map[k])
        parity_ests.append((diff, k + (c_map[k] - p_map[k])))
    spot_est = round_tick(min(parity_ests, key=lambda x: x[0])[1]) if parity_ests else 0.0
    return chosen, spot_est, rows


def _extract_rows_from_tqsdk(
    api: Any, short_contract: str, spot_price: float
) -> Tuple[List[Dict[str, Any]], Optional[datetime.date]]:
    """通过已建立的 TqApi 实例拉取 RU 实时期权链（带买卖价差过滤与到期日读取）。"""
    full_under = f"SHFE.{short_contract}"
    symbols: List[str] = []

    try:
        if hasattr(api, "query_options"):
            queried = api.query_options(underlying_symbol=full_under, expired=False)
            if queried:
                symbols = [str(s) for s in queried]
    except Exception:
        symbols = []

    if not symbols:
        center = int(round(spot_price / 250.0) * 250)
        for k in range(max(10000, center - 2500), center + 2750, 250):
            symbols.append(f"{full_under}C{k}")
            symbols.append(f"{full_under}P{k}")
    else:
        filtered = []
        for s in symbols:
            m = re.search(r"([CP])(\d+)$", s, flags=re.I)
            if m and abs(float(m.group(2)) - spot_price) <= 2750:
                filtered.append(s)
        if filtered:
            symbols = filtered

    quotes: Dict[str, Any] = {}
    for s in symbols:
        try:
            quotes[s] = api.get_quote(s)
        except Exception:
            continue
    if not quotes:
        return [], None

    deadline = time.time() + 7.0
    while time.time() < deadline:
        api.wait_update(deadline=deadline)
        ready = sum(
            1
            for q in quotes.values()
            if (_to_float(getattr(q, "open_interest", None)) is not None)
            and (
                (_to_float(getattr(q, "last_price", None)) or 0) > 0
                or (_to_float(getattr(q, "settlement", None)) or 0) > 0
                or (_to_float(getattr(q, "pre_settlement", None)) or 0) > 0
            )
        )
        if ready >= max(6, int(len(quotes) * 0.65)):
            break

    rows: List[Dict[str, Any]] = []
    expire_dt: Optional[datetime.date] = None
    for sym, q in quotes.items():
        m = re.search(r"([CP])(\d+)$", sym, flags=re.I)
        if not m:
            continue
        side = m.group(1).upper()
        strike = float(m.group(2))
        bid = _to_float(getattr(q, "bid_price1", None))
        ask = _to_float(getattr(q, "ask_price1", None))
        last_px = _to_float(getattr(q, "last_price", None))
        settle = _to_float(getattr(q, "settlement", None))
        pre_settle = _to_float(getattr(q, "pre_settlement", None))

        # 盘中优先买卖中间价（价差合理时），否则回退最新价/结算价
        spread_ratio = 0.0
        px = 0.0
        if bid and ask and bid > 0 and ask >= bid:
            mid = 0.5 * (bid + ask)
            spread_ratio = (ask - bid) / max(mid, 1.0)
            px = mid if spread_ratio <= 0.35 else (last_px or mid)
        else:
            px = last_px or settle or pre_settle or 0.0

        oi = float(_to_float(getattr(q, "open_interest", None)) or 0.0)
        vol = float(_to_float(getattr(q, "volume", None)) or 0.0)

        exp_ts = _to_float(getattr(q, "expire_datetime", None))
        if exp_ts and exp_ts > 1e8 and expire_dt is None:
            try:
                expire_dt = datetime.datetime.fromtimestamp(exp_ts, tz=SHANGHAI_TZ).date()
            except Exception:
                pass

        rows.append(
            {
                "symbol": sym,
                "strike": strike,
                "side": side,
                "price": float(px),
                "oi": oi,
                "volume": vol,
                "exchange_delta": None,
                "spread_ratio": round(spread_ratio, 3),
            }
        )
    return rows, expire_dt


def analyze_ru_options_chain(
    short_contract: str,
    spot_price: float,
    rows: List[Dict[str, Any]],
    dte: int,
    source: str,
    snapshot_time: str,
    historical_ivs: Optional[Sequence[float]] = None,
    rolled_to_next: bool = False,
) -> Dict[str, Any]:
    """根据期权链报价计算完整真实聚合指标（ATM IV / 25D Skew / PCR_OI / PCR_Vol / IV Rank / Walls）。"""
    if not rows or spot_price <= 0:
        return {"available": False, "contract": f"SHFE.{short_contract}", "source": source}

    t_years = max(dte, 1) / 365.0
    by_strike: Dict[float, Dict[str, Any]] = {}
    total_call_oi = 0.0
    total_put_oi = 0.0
    total_call_vol = 0.0
    total_put_vol = 0.0

    call_delta_ivs: List[Tuple[float, float]] = []
    put_delta_ivs: List[Tuple[float, float]] = []

    for r in rows:
        k = float(r["strike"])
        side = r["side"]
        is_call = side == "C"
        px = float(r.get("price") or 0.0)
        oi = float(r.get("oi") or 0.0)
        vol = float(r.get("volume") or 0.0)
        spread_ratio = float(r.get("spread_ratio") or 0.0)

        # 过滤价差过宽的深虚值噪声合约，仅保留合理流动性档位参与 IV 曲面计算
        iv = None
        if px > 0 and spread_ratio <= 0.45:
            iv = implied_volatility_b76(px, spot_price, k, t_years, RISK_FREE_RATE, is_call)

        use_iv = iv if iv is not None else 0.24
        _, delta, gamma, _ = black76_price_greeks(spot_price, k, t_years, RISK_FREE_RATE, use_iv, is_call)
        if iv is None and r.get("exchange_delta") is not None:
            delta = float(r["exchange_delta"])

        iv_pct = round(iv * 100.0, 3) if iv is not None else None
        if iv_pct is not None and (oi >= 5 or vol >= 5):
            if is_call:
                call_delta_ivs.append((abs(delta), iv_pct))
            else:
                put_delta_ivs.append((abs(delta), iv_pct))

        entry = by_strike.setdefault(k, {"strike": k, "C": None, "P": None})
        entry[side] = {
            "symbol": r["symbol"],
            "price": round(px, 1),
            "oi": int(round(oi)),
            "volume": int(round(vol)),
            "iv_pct": iv_pct,
            "delta": round(delta, 4),
            "gamma": round(gamma, 6),
        }
        if is_call:
            total_call_oi += oi
            total_call_vol += vol
        else:
            total_put_oi += oi
            total_put_vol += vol

    if total_call_oi + total_put_oi <= 0:
        return {"available": False, "contract": f"SHFE.{short_contract}", "source": source}

    strikes = sorted(by_strike.keys())
    pcr_oi = round(total_put_oi / max(total_call_oi, 1.0), 4)
    pcr_vol_available = (total_call_vol + total_put_vol) >= 10
    pcr_vol = round(total_put_vol / max(total_call_vol, 1.0), 4) if pcr_vol_available else pcr_oi

    # ATM IV：取离现价最近的 2 档行权价（若有）的 Call/Put 有效 IV 加权均值
    nearest_strikes = sorted(strikes, key=lambda k: abs(k - spot_price))[:2]
    atm_num = 0.0
    atm_den = 0.0
    for k in nearest_strikes:
        dist_w = 1.0 / (1.0 + abs(k - spot_price) / 250.0)
        for side in ("C", "P"):
            node = by_strike[k].get(side)
            if node and node["iv_pct"] is not None:
                liq_w = max(1.0, math.log1p(node["oi"] + node["volume"]))
                w = dist_w * liq_w
                atm_num += node["iv_pct"] * w
                atm_den += w
    atm_iv = round(atm_num / atm_den, 3) if atm_den > 0 else None

    # 精确 25Δ 线性插值 Skew = IV(25Δ Put) - IV(25Δ Call)
    iv_25d_put = _interpolate_delta_iv(put_delta_ivs, 0.25)
    iv_25d_call = _interpolate_delta_iv(call_delta_ivs, 0.25)
    if iv_25d_put is not None and iv_25d_call is not None:
        skew_25d = round(iv_25d_put - iv_25d_call, 3)
    else:
        skew_25d = 0.0

    # 活跃带 Call Wall / Put Wall / Max Pain
    active_band = max(1500.0, round(spot_price * 0.08 / 250.0) * 250.0)
    call_items = [(k, v["C"]) for k, v in by_strike.items() if v["C"] and v["C"]["oi"] > 0]
    put_items = [(k, v["P"]) for k, v in by_strike.items() if v["P"] and v["P"]["oi"] > 0]
    near_calls = [x for x in call_items if (spot_price - 250) <= x[0] <= (spot_price + active_band)]
    near_puts = [x for x in put_items if (spot_price - active_band) <= x[0] <= (spot_price + 250)]

    cw_k = max(near_calls or call_items, key=lambda x: x[1]["oi"])[0] if call_items else 0.0
    pw_k = max(near_puts or put_items, key=lambda x: x[1]["oi"])[0] if put_items else 0.0

    active_strikes = [k for k in strikes if abs(k - spot_price) <= active_band] or strikes
    best_mp_k = active_strikes[0]
    best_pay = float("inf")
    for s_k in active_strikes:
        payout = 0.0
        for k in active_strikes:
            v = by_strike[k]
            if v["C"] and s_k > k:
                payout += (s_k - k) * v["C"]["oi"] * CONTRACT_MULTIPLIER
            if v["P"] and s_k < k:
                payout += (k - s_k) * v["P"]["oi"] * CONTRACT_MULTIPLIER
        if payout < best_pay:
            best_pay = payout
            best_mp_k = s_k

    iv_rank = compute_iv_rank(atm_iv, historical_ivs or []) if atm_iv is not None else None

    # 波动率与偏度状态定性
    if rolled_to_next:
        regime = "ROLL_NEXT_MONTH"
    elif iv_rank is not None and iv_rank <= 20:
        regime = "LOW_IV_SQUEEZE"
    elif iv_rank is not None and iv_rank >= 80:
        regime = "HIGH_IV_EXPANSION"
    elif skew_25d <= -0.8:
        regime = "RIGHT_SKEW_CALL_SQUEEZE"
    elif skew_25d >= 0.8:
        regime = "LEFT_SKEW_PUT_HEDGE"
    else:
        regime = "BALANCED"

    return {
        "available": True,
        "snapshot_time": snapshot_time,
        "contract": f"SHFE.{short_contract}",
        "source": source,
        "rolled_to_next": rolled_to_next,
        "spot_price": round_tick(spot_price),
        "dte": int(dte),
        "atm_iv": atm_iv,
        "iv_rank": iv_rank,
        "skew_25d": skew_25d,
        "iv_25d_put": iv_25d_put,
        "iv_25d_call": iv_25d_call,
        "pcr_oi": pcr_oi,
        "pcr_vol": pcr_vol,
        "pcr_vol_is_live": pcr_vol_available,
        "total_call_oi": int(round(total_call_oi)),
        "total_put_oi": int(round(total_put_oi)),
        "total_call_vol": int(round(total_call_vol)),
        "total_put_vol": int(round(total_put_vol)),
        "call_wall": round_tick(cw_k),
        "put_wall": round_tick(pw_k),
        "max_pain": round_tick(best_mp_k),
        "gamma_trigger": round_tick(cw_k + 50.0) if cw_k > 0 else 0.0,
        "regime": regime,
    }


def fetch_live_ru_options(
    dominant_contract: str,
    spot_price: float,
    api: Any = None,
    now_cst: Optional[datetime.datetime] = None,
    historical_ivs: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """获取当前最新真实 RU 期权聚合指标（优先 TqSdk 实时盘口，兜底 SHFE 官方期权日报）。"""
    now = now_cst or datetime.datetime.now(SHANGHAI_TZ)
    short_c, rolled = select_active_option_contract(dominant_contract, now.date())
    est_exp = estimate_ru_option_expiry(short_c, now.date())
    est_dte = max(1, (est_exp - now.date()).days)
    snap_time = now.strftime("%Y-%m-%d %H:00")

    if api is not None:
        try:
            tq_rows, exp_dt = _extract_rows_from_tqsdk(api, short_c, spot_price)
            total_oi = sum(float(r.get("oi") or 0.0) for r in tq_rows)
            if len(tq_rows) >= 6 and total_oi > 0:
                dte = max(1, (exp_dt - now.date()).days) if exp_dt else est_dte
                res = analyze_ru_options_chain(
                    short_contract=short_c,
                    spot_price=spot_price,
                    rows=tq_rows,
                    dte=dte,
                    source="TqSdk实时期权链",
                    snapshot_time=snap_time,
                    historical_ivs=historical_ivs,
                    rolled_to_next=rolled,
                )
                if res.get("available"):
                    return res
        except Exception as exc:
            print(f"[期权警告] TqSdk 实时抓取失败，自动回退 SHFE 日报: {exc}", flush=True)

    # 兜底：回溯最近 7 个自然日内的上期所官方期权日报
    for offset in range(8):
        d = now.date() - datetime.timedelta(days=offset)
        if d.weekday() >= 5 and offset > 0:
            continue
        payload = _fetch_shfe_option_json_for_date(d)
        if not payload:
            continue
        chosen, spot_est, shfe_rows = _parse_shfe_option_payload(payload, target_short_contract=short_c)
        if not shfe_rows:
            continue
        use_spot = spot_price if spot_price > 0 else spot_est
        exp = estimate_ru_option_expiry(chosen, d)
        dte = max(1, (exp - d).days)
        res = analyze_ru_options_chain(
            short_contract=chosen,
            spot_price=use_spot,
            rows=shfe_rows,
            dte=dte,
            source="SHFE官方期权日报",
            snapshot_time=d.strftime("%Y-%m-%d"),
            historical_ivs=historical_ivs,
            rolled_to_next=rolled,
        )
        if res.get("available"):
            return res

    return {"available": False, "contract": f"SHFE.{short_c}", "source": "unavailable"}


def backfill_shfe_daily_options(
    end_date: datetime.date,
    lookback_calendar_days: int = 110,
    existing_dates: Optional[set[str]] = None,
    spot_by_date: Optional[Dict[str, float]] = None,
    max_fetch_days: int = 75,
) -> List[Dict[str, Any]]:
    """
    从上期所官方期权日报增量回填历史日线真实 RU 期权聚合快照。
    跳过周末与 existing_dates 中已入库的日期，供 TimesFM 9 列特征历史序列与回测使用。
    """
    existing = existing_dates or set()
    spot_map = spot_by_date or {}
    results: List[Dict[str, Any]] = []
    hist_ivs: List[float] = []

    dates_to_check: List[datetime.date] = []
    for offset in range(lookback_calendar_days, -1, -1):
        d = end_date - datetime.timedelta(days=offset)
        if d.weekday() >= 5:
            continue
        ds = d.strftime("%Y-%m-%d")
        if ds in existing:
            continue
        dates_to_check.append(d)

    if len(dates_to_check) > max_fetch_days:
        dates_to_check = dates_to_check[-max_fetch_days:]

    t_start = time.time()
    for d in dates_to_check:
        if time.time() - t_start > 45.0:
            print("[期权回填] 达到单轮 45 秒预算，保存已拉取快照并继续主流程。", flush=True)
            break
        payload = _fetch_shfe_option_json_for_date(d, timeout=4.0)
        if not payload:
            continue
        chosen, parity_spot, shfe_rows = _parse_shfe_option_payload(payload, target_short_contract=None)
        if not shfe_rows or not chosen:
            continue

        # 检查是否临近到期，临近到期则切次主力月重新提取
        exp = estimate_ru_option_expiry(chosen, d)
        rolled = False
        if count_workdays_between(d, exp) <= ROLL_WORKDAYS_THRESHOLD:
            nxt = next_dominant_ru_contract(chosen)
            c2, p2, r2 = _parse_shfe_option_payload(payload, target_short_contract=nxt)
            if r2 and c2 == nxt:
                chosen, parity_spot, shfe_rows = c2, p2, r2
                exp = estimate_ru_option_expiry(chosen, d)
                rolled = True

        ds = d.strftime("%Y-%m-%d")
        use_spot = spot_map.get(ds) or parity_spot
        if not use_spot or use_spot <= 0:
            continue

        dte = max(1, (exp - d).days)
        snap = analyze_ru_options_chain(
            short_contract=chosen,
            spot_price=use_spot,
            rows=shfe_rows,
            dte=dte,
            source="SHFE官方期权日报",
            snapshot_time=ds,
            historical_ivs=hist_ivs,
            rolled_to_next=rolled,
        )
        if snap.get("available"):
            if snap.get("atm_iv") is not None:
                hist_ivs.append(float(snap["atm_iv"]))
            results.append(snap)
        time.sleep(0.12)  # 温和节流，避免请求过于密集

    return results


def build_mock_options_series(dates: Sequence[str], spots: Sequence[float]) -> List[Dict[str, Any]]:
    """生成带合理波动与 25D 偏度的离线仿真期权序列，仅用于 --mock 单元测试与离线联调。"""
    out: List[Dict[str, Any]] = []
    hist_ivs: List[float] = []
    for i, (ds, spot) in enumerate(zip(dates, spots)):
        phase = math.sin(i * 0.17)
        atm_iv = round(23.5 + 3.2 * phase + 0.8 * math.cos(i * 0.31), 3)
        iv_25p = round(atm_iv + 0.6 + 0.7 * math.sin(i * 0.23), 3)
        iv_25c = round(atm_iv + 0.9 - 0.5 * math.cos(i * 0.19), 3)
        skew_25d = round(iv_25p - iv_25c, 3)
        pcr_oi = round(max(0.25, 0.68 + 0.18 * math.cos(i * 0.13)), 4)
        pcr_vol = round(max(0.25, 0.72 + 0.22 * math.sin(i * 0.29)), 4)
        iv_rank = compute_iv_rank(atm_iv, hist_ivs)
        hist_ivs.append(atm_iv)
        cw = round_tick(spot + 450.0)
        pw = round_tick(spot - 550.0)
        out.append(
            {
                "available": True,
                "snapshot_time": ds,
                "contract": "SHFE.ru2705",
                "source": "MockOptions",
                "rolled_to_next": False,
                "spot_price": round_tick(spot),
                "dte": max(15, 95 - i % 40),
                "atm_iv": atm_iv,
                "iv_rank": iv_rank if iv_rank is not None else 50.0,
                "skew_25d": skew_25d,
                "iv_25d_put": iv_25p,
                "iv_25d_call": iv_25c,
                "pcr_oi": pcr_oi,
                "pcr_vol": pcr_vol,
                "pcr_vol_is_live": True,
                "call_wall": cw,
                "put_wall": pw,
                "max_pain": round_tick(spot - 150.0),
                "gamma_trigger": round_tick(cw + 50.0),
                "regime": "RIGHT_SKEW_CALL_SQUEEZE" if skew_25d <= -0.8 else "BALANCED",
            }
        )
    return out


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="RU 真实期权链聚合验证工具")
    parser.add_argument("--contract", default="SHFE.ru2705")
    parser.add_argument("--spot", type=float, default=19500.0)
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()

    if args.mock:
        res = build_mock_options_series(["2026-12-30"], [args.spot])[0]
    else:
        res = fetch_live_ru_options(args.contract, args.spot)
    print(json.dumps(res, ensure_ascii=False, indent=2))
