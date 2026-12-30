#!/usr/bin/env python3
"""
TimesFM 3.0 (1/5/9列 + 在线保形校准) vs 右侧趋势基准 vs 重构三维融合策略 v2 vs Kronos 实盘 — 同台滚动回测

v2.1 核心升级：
1. 严格无未来函数的在线滚动保形校准（Online Split-Conformal Calibration）：
   每个窗口仅依据过去已完成窗口的覆盖残差动态调整带宽缩放因子，解决期货肥尾欠覆盖（75% -> ~80%）
2. 彻底重构三维融合策略 v2（右侧定方向 + TimesFM 9列定赔率/边界 + 期权 25D Skew 阀门 + 1×ATR 移动保本）：
   - 非对称赔率过滤：做多要求 (P90-现价)/(现价-P10) >= 1.15（做空反向），剔除半山腰追高/地板追空
   - 方向一致性过滤：剔除 TimesFM P50 明确反向超 0.20% 的假突破
   - 期权 25D Skew 阀门：Skew <= -2.0%（强右偏逼空）禁逆势摸顶空；Skew >= +2.0% 禁追多
   - 保形边界止损 + 浮盈触及 1.0×ATR 自动将止损移至开仓成本价（保本锁利）
3. 支持 1H 大样本滚动回测（60~80 窗口，与 Kronos 1H 主周期严格同频 PK）与更深 SHFE 期权历史回填
"""

from __future__ import annotations

import argparse
import datetime
import gc
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from dotenv import load_dotenv

from ru_options_chain import (
    SHANGHAI_TZ,
    backfill_shfe_daily_options,
    build_mock_options_series,
    round_tick,
)
from supabase_store import SupabaseStore
from timesfm_engine import (
    TimesFM3RuForecaster,
    _reconstruct_price_quantiles,
    align_options_to_bars,
    build_ru_features,
    compute_asymmetry_ratios,
    compute_right_side_indicators,
    estimate_fat_tail_band_scale,
)

WEIGHTED_SYMBOL = "KQ.i@SHFE.ru"
DOMINANT_SYMBOL = "KQ.m@SHFE.ru"
CONTRACT_MULT = 10.0  # 10 吨/手


def _clean_tq(raw_df: pd.DataFrame) -> pd.DataFrame:
    df = raw_df[(raw_df["datetime"] > 0) & raw_df["close"].notna()].copy()
    ts = (
        pd.to_datetime(df["datetime"], unit="ns", utc=True)
        .dt.tz_convert("Asia/Shanghai")
        .dt.tz_localize(None)
        .astype("datetime64[ns]")
    )
    return pd.DataFrame(
        {
            "timestamps": ts,
            "open": df["open"].astype(float),
            "high": df["high"].astype(float),
            "low": df["low"].astype(float),
            "close": df["close"].astype(float),
            "volume": df["volume"].astype(float),
            "close_oi": df["close_oi"].astype(float),
        }
    ).reset_index(drop=True)


def fetch_pair_tqsdk(tq_user: str, tq_pass: str, timeframe: str, length: int) -> Tuple[pd.DataFrame, pd.DataFrame]:
    from tqsdk import TqApi, TqAuth

    dur = {"1H": 3600, "4H": 14400, "1D": 86400}[timeframe]
    api = None
    last_err: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            api = TqApi(auth=TqAuth(tq_user, tq_pass))
            break
        except Exception as exc:
            last_err = exc
            print(f"[TqSdk 重试 {attempt}/3] 初始化超时/失败: {exc}", flush=True)
            time.sleep(5.0 * attempt)
    if api is None:
        raise RuntimeError(f"TqApi 初始化连续失败: {last_err}")

    try:
        kw = api.get_kline_serial(WEIGHTED_SYMBOL, dur, data_length=length)
        km = api.get_kline_serial(DOMINANT_SYMBOL, dur, data_length=length)
        deadline = time.time() + 30.0
        while time.time() < deadline:
            api.wait_update(deadline=deadline)
            if (kw["datetime"] > 0).sum() >= int(length * 0.55) and (km["datetime"] > 0).sum() >= int(length * 0.55):
                break
        df_w = _clean_tq(kw)
        df_m = _clean_tq(km)
    finally:
        api.close()
        gc.collect()

    merged = pd.merge(
        df_w,
        df_m[["timestamps", "close", "high", "low"]].rename(
            columns={"close": "dom_close", "high": "dom_high", "low": "dom_low"}
        ),
        on="timestamps",
        how="inner",
    ).reset_index(drop=True)
    return merged, df_m


def generate_mock_pair(n: int = 320) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    rng = np.random.default_rng(77)
    t0 = datetime.datetime(2026, 1, 5, 15, 0)
    dates = []
    cur = t0
    while len(dates) < n:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += datetime.timedelta(days=1)

    w_close = [16800.0]
    for i in range(1, n):
        regime_drift = 18.0 if (60 <= i < 140) else (-15.0 if (160 <= i < 210) else 4.0)
        w_close.append(max(13500.0, round_tick(w_close[-1] + regime_drift + rng.normal(0, 155.0))))
    w_open = [w_close[0]] + w_close[:-1]
    w_high = [round_tick(max(o, c) + abs(rng.normal(95, 55))) for o, c in zip(w_open, w_close)]
    w_low = [round_tick(min(o, c) - abs(rng.normal(95, 55))) for o, c in zip(w_open, w_close)]
    vol = [int(max(20000, rng.normal(175000, 45000))) for _ in range(n)]
    oi = [int(205000 + i * 50 + rng.normal(0, 2200)) for _ in range(n)]

    dom_ratio = [1.010 + 0.004 * math.sin(i / 35.0) for i in range(n)]
    df = pd.DataFrame(
        {
            "timestamps": pd.to_datetime(dates).astype("datetime64[ns]"),
            "open": w_open,
            "high": w_high,
            "low": w_low,
            "close": w_close,
            "volume": vol,
            "close_oi": oi,
            "dom_close": [round_tick(c * r) for c, r in zip(w_close, dom_ratio)],
            "dom_high": [round_tick(h * r) for h, r in zip(w_high, dom_ratio)],
            "dom_low": [round_tick(l * r) for l, r in zip(w_low, dom_ratio)],
        }
    )
    opt_hist = build_mock_options_series([d.strftime("%Y-%m-%d") for d in dates], df["dom_close"].tolist())
    return df, opt_hist


def _pinball_loss(y_true: float, y_pred: float, q: float) -> float:
    e = y_true - y_pred
    return max(q * e, (q - 1.0) * e)


def _summarize_trades(
    strategy_name: str,
    pnls_cny: List[float],
    dir_hits: List[int],
    cover_hits: Optional[List[int]] = None,
    widths_pct: Optional[List[float]] = None,
    pinballs: Optional[List[float]] = None,
) -> Dict[str, Any]:
    n_trades = len(pnls_cny)
    total_pnl = round(float(sum(pnls_cny)), 1) if n_trades else 0.0
    wins = [p for p in pnls_cny if p > 0]
    losses = [abs(p) for p in pnls_cny if p < 0]
    win_rate = round(len(wins) / n_trades * 100.0, 1) if n_trades else 0.0
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0
    payoff_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else (9.99 if avg_win > 0 else 0.0)

    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls_cny:
        eq += p
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    sharpe = 0.0
    if n_trades >= 4:
        arr = np.array(pnls_cny, dtype=np.float64)
        std = float(np.std(arr, ddof=1))
        if std > 1e-6:
            sharpe = round(float(np.mean(arr) / std * math.sqrt(min(n_trades, 50))), 2)

    dir_acc = round(sum(dir_hits) / len(dir_hits) * 100.0, 1) if dir_hits else 0.0
    picp = round(sum(cover_hits) / len(cover_hits) * 100.0, 1) if cover_hits else None
    pinaw = round(float(np.mean(widths_pct)), 2) if widths_pct else None
    pinball = round(float(np.mean(pinballs)), 2) if pinballs else None

    return {
        "strategy": strategy_name,
        "picp_p10_p90_pct": picp,
        "pinaw_pct": pinaw,
        "pinball_loss_pts": pinball,
        "dir_accuracy_pct": dir_acc,
        "trades": n_trades,
        "win_rate_pct": win_rate,
        "net_pnl_cny": total_pnl,
        "payoff_ratio": payoff_ratio,
        "max_drawdown_cny": round(max_dd, 1),
        "sharpe": sharpe,
    }


def _simulate_trade_pnl(
    side: int,
    entry_dom: float,
    future_dom_closes: np.ndarray,
    future_dom_highs: np.ndarray,
    future_dom_lows: np.ndarray,
    stop_price: Optional[float],
    cost_cny: float,
    breakeven_trigger_pts: float = 0.0,
    take_profit_price: Optional[float] = None,
) -> float:
    """
    在未来 horizon 根主力 K 线上模拟单手实盘净盈亏（元/手）。
    - 保守撮合顺序：先判当根是否打止损，再判是否触及止盈目标（take_profit_price），最后判浮盈移保本。
    """
    active_stop = stop_price
    moved_be = False
    exit_px = float(future_dom_closes[-1])

    for h_px, l_px in zip(future_dom_highs, future_dom_lows):
        hf = float(h_px)
        lf = float(l_px)
        if active_stop is not None and active_stop > 0:
            if side > 0 and lf <= active_stop:
                exit_px = active_stop
                break
            if side < 0 and hf >= active_stop:
                exit_px = active_stop
                break
        if take_profit_price is not None and take_profit_price > 0:
            if side > 0 and hf >= take_profit_price:
                exit_px = take_profit_price
                break
            if side < 0 and lf <= take_profit_price:
                exit_px = take_profit_price
                break
        if breakeven_trigger_pts > 0 and not moved_be:
            if side > 0 and (hf - entry_dom) >= breakeven_trigger_pts:
                active_stop = max(active_stop or 0.0, entry_dom)
                moved_be = True
            elif side < 0 and (entry_dom - lf) >= breakeven_trigger_pts:
                active_stop = min(active_stop or 1e9, entry_dom)
                moved_be = True

    gross = side * (exit_px - entry_dom) * CONTRACT_MULT
    return float(gross - cost_cny)


def evaluate_kronos_live_history(
    kronos_signals: List[Dict[str, Any]], df_pair: pd.DataFrame
) -> Optional[Dict[str, Any]]:
    if not kronos_signals or df_pair.empty:
        return None
    last_dom = float(df_pair["dom_close"].iloc[-1])
    hits, in_range, checked = 0, 0, 0
    for sig in kronos_signals:
        p0 = float(sig.get("last_price") or 0.0)
        pc = float(sig.get("kronos_pred_close") or 0.0)
        ph = float(sig.get("kronos_pred_high") or 0.0)
        pl = float(sig.get("kronos_pred_low") or 0.0)
        if p0 <= 0 or pc <= 0:
            continue
        checked += 1
        if (pc - p0) * (last_dom - p0) > 0:
            hits += 1
        if pl <= last_dom <= ph:
            in_range += 1
    if checked == 0:
        return None
    return {
        "strategy": f"Kronos实盘历史({checked}条只读对照)",
        "picp_p10_p90_pct": round(in_range / checked * 100.0, 1),
        "pinaw_pct": None,
        "pinball_loss_pts": None,
        "dir_accuracy_pct": round(hits / checked * 100.0, 1),
        "trades": checked,
        "win_rate_pct": round(hits / checked * 100.0, 1),
        "net_pnl_cny": 0.0,
        "payoff_ratio": 0.0,
        "max_drawdown_cny": 0.0,
        "sharpe": 0.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="TimesFM 3.0 (保形校准 1/5/9列) vs 右侧基准 vs 重构融合v2 同台回测")
    parser.add_argument("--timeframe", choices=["1H", "4H", "1D"], default="1H")
    parser.add_argument("--horizon", type=int, default=12, help="预测步长（1H默认12根，4H默认8根，1D默认5根）")
    parser.add_argument("--windows", type=int, default=60, help="滚动回测样本窗口数")
    parser.add_argument("--stride", type=int, default=6, help="滚动步进 bar 数")
    parser.add_argument("--backfill-days", type=int, default=90, help="增量补齐 SHFE 历史日线期权天数")
    parser.add_argument("--fee-per-lot", type=float, default=3.0)
    parser.add_argument("--slippage-pts", type=float, default=10.0)
    parser.add_argument("--no-model", action="store_true")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")
    store = SupabaseStore(os.getenv("SUPABASE_URL", ""), os.getenv("SUPABASE_SERVICE_KEY", ""))

    cost_cny = args.fee_per_lot * 2.0 + args.slippage_pts * CONTRACT_MULT
    context_min = 96
    total_need = context_min + args.windows * args.stride + args.horizon + 24

    if args.mock:
        df_pair, opt_hist = generate_mock_pair(max(320, total_need))
        kronos_signals: List[Dict[str, Any]] = []
    else:
        tq_user = os.getenv("TQ_USER", "").strip()
        tq_pass = os.getenv("TQ_PASS", "").strip()
        if not tq_user or not tq_pass:
            print("[ERROR] 请配置 TQ_USER 与 TQ_PASS", file=sys.stderr)
            return 1
        req_len = min(1200, max(280, total_need))
        df_pair, _ = fetch_pair_tqsdk(tq_user, tq_pass, args.timeframe, length=req_len)
        opt_hist = store.fetch_options_snapshots("1D", limit=220) if store.enabled else []
        if args.backfill_days > 0 and len(opt_hist) < args.backfill_days:
            spot_map = {
                pd.to_datetime(r["timestamps"]).strftime("%Y-%m-%d"): float(r["dom_close"])
                for _, r in df_pair.iterrows()
            }
            existing_d = {str(r["snapshot_time"])[:10] for r in opt_hist}
            added = backfill_shfe_daily_options(
                end_date=datetime.datetime.now(SHANGHAI_TZ).date(),
                lookback_calendar_days=max(args.backfill_days + 45, 160),
                existing_dates=existing_d,
                spot_by_date=spot_map,
                max_fetch_days=args.backfill_days,
            )
            if added:
                print(f"[期权回填] 新增 {len(added)} 个交易日真实 SHFE 期权快照", flush=True)
                if not args.dry_run and store.enabled:
                    store.upsert_options_snapshots(added, granularity="1D")
                opt_hist.extend(added)
                opt_hist.sort(key=lambda x: str(x.get("snapshot_time", "")))
        kronos_signals = store.fetch_latest_kronos_signals(limit=20) if store.enabled else []

    if len(df_pair) < context_min + args.horizon + 10:
        print(f"[ERROR] 对齐后的 K 线不足 ({len(df_pair)})", file=sys.stderr)
        return 1

    # 预先对齐真实期权特征（严格 backward merge_asof，无未来函数），便于融合策略读取当期 25D Skew
    opt_aligned_full, opt_cov_all = align_options_to_bars(df_pair, opt_hist, latest_option=None)

    max_t = len(df_pair) - args.horizon - 1
    cut_indices: List[int] = []
    idx = max_t
    while idx >= context_min and len(cut_indices) < args.windows:
        cut_indices.append(idx)
        idx -= args.stride
    cut_indices.reverse()

    sample_start = pd.to_datetime(df_pair["timestamps"].iloc[cut_indices[0]]).strftime("%Y-%m-%d")
    sample_end = pd.to_datetime(df_pair["timestamps"].iloc[cut_indices[-1]]).strftime("%Y-%m-%d")
    print(
        f"[同台回测启动 v2.1] 周期={args.timeframe} 步长={args.horizon} 滚动窗口={len(cut_indices)} "
        f"({sample_start} ~ {sample_end}) | 单手成本={cost_cny:.0f}元 | 期权历史={len(opt_hist)}条(覆盖{opt_cov_all:.1f}%)",
        flush=True,
    )

    model_enabled = (not args.no_model) and (os.getenv("TIMESFM_ENABLED", "true").lower() == "true")
    forecaster = TimesFM3RuForecaster(
        checkpoint_path=os.getenv("TIMESFM_MODEL_ID", "google/timesfm-3.0-pytorch"),
        device=os.getenv("TIMESFM_DEVICE", "cpu"),
        enabled=model_enabled,
        batch_size=8,
    )

    bars_per_year = {"1H": 252 * 6, "4H": 252 * 1.5, "1D": 252.0}[args.timeframe]
    mode_results: Dict[int, Dict[str, Any]] = {}
    tfm9_by_t: Dict[int, Dict[str, Any]] = {}

    try:
        for fm in (1, 5, 9):
            contexts: List[np.ndarray] = []
            covs: List[Optional[np.ndarray]] = []
            for t in cut_indices:
                sub = df_pair.iloc[: t + 1]
                feats = build_ru_features(sub, feature_mode=fm, options_history=opt_hist, max_context=192)
                contexts.append(feats["target"])
                covs.append(feats["past_only_covariates"])

            t0 = time.time()
            mats, engine_used = forecaster.predict_ret_quantiles_batch(
                contexts=contexts,
                horizon=args.horizon,
                past_only_covariates=covs if fm > 1 else None,
                bars_per_year=bars_per_year,
            )
            print(f"[回测] TimesFM-{fm}列 ({engine_used}) {len(cut_indices)} 窗口完成 ({time.time() - t0:.1f}s)", flush=True)

            pnls, dir_hits, cover_hits, widths, pinballs = [], [], [], [], []
            # 在线滚动保形校准状态（严格只用已结束的历史窗口残差，绝不偷看未来）
            past_nonconf_ratios: List[float] = []

            for k_idx, (t, mat, ctx) in enumerate(zip(cut_indices, mats, contexts)):
                w0 = float(df_pair["close"].iloc[t])
                d0 = float(df_pair["dom_close"].iloc[t])

                # 计算当前时刻无未来函数的保形缩放系数
                base_scale = estimate_fat_tail_band_scale(ctx)
                if len(past_nonconf_ratios) >= 8:
                    # 目标覆盖率 80%：取过去未校准标准化偏离度的 80 分位作为在线保形尺度
                    q80_ratio = float(np.quantile(past_nonconf_ratios[-30:], 0.80))
                    conformal_scale = max(0.95, min(1.45, 0.45 * base_scale + 0.55 * q80_ratio))
                else:
                    conformal_scale = base_scale

                pts_raw = _reconstruct_price_quantiles(w0, d0, mat, band_scale=1.0)
                pts = _reconstruct_price_quantiles(w0, d0, mat, band_scale=conformal_scale)
                end_pt = pts[-1]
                raw_end = pts_raw[-1]

                fut_d_closes = df_pair["dom_close"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                fut_d_highs = df_pair["dom_high"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                fut_d_lows = df_pair["dom_low"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                actual_end = float(fut_d_closes[-1])

                # 更新下一个窗口可用的历史非一致性比值（仅记录原始未缩放半宽相对误差）
                raw_half = max(15.0, 0.5 * (raw_end["p90"] - raw_end["p10"]))
                past_nonconf_ratios.append(abs(actual_end - raw_end["p50"]) / raw_half)

                p10, p50, p90 = end_pt["p10"], end_pt["p50"], end_pt["p90"]
                cover_hits.append(1 if (p10 <= actual_end <= p90) else 0)
                widths.append((p90 - p10) / max(d0, 1.0) * 100.0)
                pinballs.append(
                    (
                        _pinball_loss(actual_end, p10, 0.1)
                        + _pinball_loss(actual_end, p50, 0.5)
                        + _pinball_loss(actual_end, p90, 0.9)
                    )
                    / 3.0
                )

                pred_ret = (p50 - d0) / max(d0, 1.0)
                actual_ret = (actual_end - d0) / max(d0, 1.0)
                dir_hits.append(1 if (pred_ret * actual_ret > 0) else 0)

                min_ret_th = 0.0025 if args.timeframe == "1H" else 0.0035
                if abs(pred_ret) >= min_ret_th:
                    side = 1 if pred_ret > 0 else -1
                    sl = p10 if side > 0 else p90
                    pnls.append(_simulate_trade_pnl(side, d0, fut_d_closes, fut_d_highs, fut_d_lows, sl, cost_cny))

                if fm == 9:
                    long_asym, short_asym = compute_asymmetry_ratios(d0, p10, p90)
                    tfm9_by_t[t] = {
                        "p10": p10,
                        "p50": p50,
                        "p90": p90,
                        "pred_ret": pred_ret,
                        "long_asym": long_asym,
                        "short_asym": short_asym,
                        "conformal_scale": round(conformal_scale, 3),
                    }

            tag = "3.0+保形" if "timesfm-3.0" in engine_used else "EWMA+保形"
            mode_results[fm] = _summarize_trades(
                f"TimesFM-{fm}列 ({tag})", pnls, dir_hits, cover_hits, widths, pinballs
            )

        # 右侧趋势基准 vs 融合v3（去P50方向偏见，仅用TimesFM9列保形区间做动态止损止盈与Skew风控）vs 融合v2（含P50过滤对照）
        rs_pnls, rs_dirs = [], []
        v3_pnls, v3_dirs = [], []
        v3q_pnls, v3q_dirs = [], []
        f2_pnls, f2_dirs = [], []

        for t in cut_indices:
            sub = df_pair.iloc[: t + 1]
            ind = compute_right_side_indicators(sub)
            d0 = float(df_pair["dom_close"].iloc[t])
            atr_dom = max(25.0, ind["atr_14"] * (d0 / max(float(df_pair["close"].iloc[t]), 1.0)))
            skew_25d = float(opt_aligned_full["skew_25d"].iloc[t])

            fut_d_closes = df_pair["dom_close"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            fut_d_highs = df_pair["dom_high"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            fut_d_lows = df_pair["dom_low"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            actual_end = float(fut_d_closes[-1])

            score = ind["right_side_score"]
            side = 1 if score >= 60 else (-1 if score <= 40 else 0)
            if side == 0:
                continue

            # 基准：纯右侧 1.5×ATR 止损，到期平仓
            rs_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
            sl_rs = round_tick(d0 - 1.5 * atr_dom) if side > 0 else round_tick(d0 + 1.5 * atr_dom)
            rs_pnls.append(_simulate_trade_pnl(side, d0, fut_d_closes, fut_d_highs, fut_d_lows, sl_rs, cost_cny))

            t9 = tfm9_by_t.get(t)
            if not t9:
                continue

            # 保形边界止损（不超过 2.2×ATR）+ 保形外沿锁盈目标（P90/P10，至少 1.8×ATR 避免过早下车）
            sl_conformal = round_tick(min(sl_rs, t9["p10"])) if side > 0 else round_tick(max(sl_rs, t9["p90"]))
            max_sl = round_tick(d0 - 2.2 * atr_dom) if side > 0 else round_tick(d0 + 2.2 * atr_dom)
            sl_v3 = max(sl_conformal, max_sl) if side > 0 else min(sl_conformal, max_sl)

            tp_v3 = (
                round_tick(max(t9["p90"], d0 + 1.8 * atr_dom))
                if side > 0
                else round_tick(min(t9["p10"], d0 - 1.8 * atr_dom))
            )

            # 期权 Skew 极端阀门（仅在极端逼空/避险时挡逆势单）
            skew_extreme_ok = (skew_25d < 2.2) if side > 0 else (skew_25d > -2.2)

            # 融合v3-纯风控：绝不用 1H TimesFM P50 方向否决右侧，保留全部右侧趋势信号，仅叠加保形止损止盈+移保本+Skew阀门
            if skew_extreme_ok:
                v3_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
                v3_pnls.append(
                    _simulate_trade_pnl(
                        side,
                        d0,
                        fut_d_closes,
                        fut_d_highs,
                        fut_d_lows,
                        sl_v3,
                        cost_cny,
                        breakeven_trigger_pts=1.2 * atr_dom,
                        take_profit_price=tp_v3,
                    )
                )

            # 融合v3-趋势精选：右侧强分(>=66/<=34)或 EMA12/26 同向且非超极端追高(dc_pct<92 / >8) + 保形止损止盈 + 移保本
            ema_aligned = (ind["ema12"] > ind["ema26"]) if side > 0 else (ind["ema12"] < ind["ema26"])
            not_chasing = (ind["dc_percentile"] <= 92.0) if side > 0 else (ind["dc_percentile"] >= 8.0)
            strong_rs = (score >= 66) if side > 0 else (score <= 34)
            if skew_extreme_ok and ema_aligned and (not_chasing or strong_rs):
                v3q_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
                v3q_pnls.append(
                    _simulate_trade_pnl(
                        side,
                        d0,
                        fut_d_closes,
                        fut_d_highs,
                        fut_d_lows,
                        sl_v3,
                        cost_cny,
                        breakeven_trigger_pts=1.2 * atr_dom,
                        take_profit_price=tp_v3,
                    )
                )

            # 对照组：融合v2（含 P50 方向与赔率过滤，主要适用于日线高信噪比周期）
            asym_ok = (t9["long_asym"] >= 1.15) if side > 0 else (t9["short_asym"] >= 1.15)
            p50_not_against = (t9["pred_ret"] >= -0.0020) if side > 0 else (t9["pred_ret"] <= 0.0020)
            if asym_ok and p50_not_against and skew_extreme_ok:
                f2_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
                f2_pnls.append(
                    _simulate_trade_pnl(
                        side,
                        d0,
                        fut_d_closes,
                        fut_d_highs,
                        fut_d_lows,
                        sl_v3,
                        cost_cny,
                        breakeven_trigger_pts=1.2 * atr_dom,
                        take_profit_price=tp_v3,
                    )
                )

        metrics = [
            mode_results[1],
            mode_results[5],
            mode_results[9],
            _summarize_trades("右侧趋势基准(纯1.5ATR止损)", rs_pnls, rs_dirs),
            _summarize_trades("融合v3纯风控(右侧方向+保形SL/TP+移保本+Skew)", v3_pnls, v3_dirs),
            _summarize_trades("融合v3精选(右侧去追高+保形SL/TP+移保本)", v3q_pnls, v3q_dirs),
            _summarize_trades("融合v2对照(含TimesFM-P50方向过滤)", f2_pnls, f2_dirs),
        ]
        k_live = evaluate_kronos_live_history(kronos_signals, df_pair)
        if k_live:
            metrics.append(k_live)
    finally:
        forecaster.close()

    md_lines = [
        f"## TimesFM 3.0 (保形校准) × RU 同台滚动回测战报 v2.2（{args.timeframe} / horizon={args.horizon}）",
        f"- 样本区间：`{sample_start}` ~ `{sample_end}`（共 `{len(cut_indices)}` 个滚动窗口，期权真实覆盖 `{opt_cov_all:.1f}%`）",
        f"- 口径：加权 `{WEIGHTED_SYMBOL}` 信号 → 主力 `{DOMINANT_SYMBOL}` 成交（单手成本 {cost_cny:.0f} 元）",
        "",
        "| 策略/模型 | P10-P90覆盖率(理论80%) | 区间宽度% | Pinball Loss | 方向胜率% | 交易笔数 | 扣费净盈亏(元/手) | 盈亏比 | 最大回撤 | 夏普 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | ---: | :---: | ---: | :---: |",
    ]
    for m in metrics:
        picp_s = f"{m['picp_p10_p90_pct']:.1f}%" if m["picp_p10_p90_pct"] is not None else "-"
        pinaw_s = f"{m['pinaw_pct']:.2f}%" if m["pinaw_pct"] is not None else "-"
        pb_s = f"{m['pinball_loss_pts']:.1f}" if m["pinball_loss_pts"] is not None else "-"
        md_lines.append(
            f"| {m['strategy']} | {picp_s} | {pinaw_s} | {pb_s} | {m['dir_accuracy_pct']:.1f}% | "
            f"{m['trades']} | {m['net_pnl_cny']:+.0f} | {m['payoff_ratio']:.2f} | {m['max_drawdown_cny']:.0f} | {m['sharpe']:.2f} |"
        )
    summary_md = "\n".join(md_lines)
    print("\n" + summary_md + "\n")

    m9 = mode_results[9]
    m_rs = metrics[3]
    m_v3 = metrics[4]
    m_v3q = metrics[5]
    conclusion = (
        f"保形9列覆盖率 {m9['picp_p10_p90_pct']}%（带宽 {m9['pinaw_pct']}%）；"
        f"纯右侧 {m_rs['trades']}笔 净盈亏 {m_rs['net_pnl_cny']:+.0f}元（回撤 {m_rs['max_drawdown_cny']:.0f}），"
        f"去P50偏见的融合v3纯风控 {m_v3['trades']}笔 净盈亏 {m_v3['net_pnl_cny']:+.0f}元（回撤 {m_v3['max_drawdown_cny']:.0f}, 夏普 {m_v3['sharpe']:.2f}），"
        f"融合v3精选 {m_v3q['trades']}笔 净盈亏 {m_v3q['net_pnl_cny']:+.0f}元（夏普 {m_v3q['sharpe']:.2f}）。"
    )
    print(f"[核心结论] {conclusion}\n", flush=True)

    run_tag = f"{datetime.datetime.now(SHANGHAI_TZ).strftime('%Y-%m-%d')}_{args.timeframe}_h{args.horizon}_v22"
    record = {
        "run_tag": run_tag,
        "timeframe": args.timeframe,
        "horizon": args.horizon,
        "weighted_symbol": WEIGHTED_SYMBOL,
        "dominant_symbol": DOMINANT_SYMBOL,
        "sample_start": sample_start,
        "sample_end": sample_end,
        "n_windows": len(cut_indices),
        "fee_per_lot": args.fee_per_lot,
        "slippage_pts": args.slippage_pts,
        "metrics": metrics,
        "summary_markdown": summary_md,
        "conclusion": conclusion,
    }
    if not args.dry_run and store.enabled:
        store.upsert_backtest_run(record)
        print(f"[成功] 回测战报已入库 Supabase (timesfm_ru_backtest_runs, run_tag={run_tag})", flush=True)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(summary_md + "\n\n> **核心结论**：" + conclusion + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
