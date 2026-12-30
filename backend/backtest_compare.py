#!/usr/bin/env python3
"""
TimesFM 3.0 (1/5/9列) vs 右侧趋势规则 vs 融合策略 vs Kronos 历史实盘 — 同台滚动回测脚本

回测铁律：
1. 信号/分位区间严格基于加权合约 KQ.i@SHFE.ru 生成（无换月跳空、无未来函数）
2. 成交盈亏基于主力连续 KQ.m@SHFE.ru 真实价格变动计算，计入：
   - 合约乘数：10 吨/手
   - 双边手续费：3 元/手 × 2 = 6 元/手
   - 双边滑点：10 元/吨 × 10 = 100 元/手（单边 1 跳 5 元/吨）
3. 核心评估维度：
   - 分位校准能力：PICP (P10-P90 实际覆盖率，理论 80%)、PINAW (归一化带宽%)、Pinball Loss
   - 实战交易表现：方向胜率%、交易次数、扣费净盈亏(元/手)、盈亏比、最大回撤(元/手)、夏普比率
"""

from __future__ import annotations

import argparse
import datetime
import gc
import json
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
    build_ru_features,
    compute_right_side_indicators,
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
        deadline = time.time() + 28.0
        while time.time() < deadline:
            api.wait_update(deadline=deadline)
            if (kw["datetime"] > 0).sum() >= int(length * 0.6) and (km["datetime"] > 0).sum() >= int(length * 0.6):
                break
        df_w = _clean_tq(kw)
        df_m = _clean_tq(km)
    finally:
        api.close()
        gc.collect()

    # 按时间戳内连接对齐，保证加权出信号与主力计价严格同 bar
    merged = pd.merge(
        df_w,
        df_m[["timestamps", "close", "high", "low"]].rename(
            columns={"close": "dom_close", "high": "dom_high", "low": "dom_low"}
        ),
        on="timestamps",
        how="inner",
    ).reset_index(drop=True)
    return merged, df_m


def generate_mock_pair(n: int = 220) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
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
        regime_drift = 18.0 if (60 <= i < 120) else (-14.0 if (140 <= i < 175) else 4.0)
        w_close.append(max(13500.0, round_tick(w_close[-1] + regime_drift + rng.normal(0, 155.0))))
    w_open = [w_close[0]] + w_close[:-1]
    w_high = [round_tick(max(o, c) + abs(rng.normal(95, 55))) for o, c in zip(w_open, w_close)]
    w_low = [round_tick(min(o, c) - abs(rng.normal(95, 55))) for o, c in zip(w_open, w_close)]
    vol = [int(max(20000, rng.normal(175000, 45000))) for _ in range(n)]
    oi = [int(205000 + i * 50 + rng.normal(0, 2200)) for _ in range(n)]

    # 模拟主力合约升水 + 偶尔换月基差变动
    dom_ratio = [1.010 + 0.004 * math.sin(i / 35.0) for i in range(n)]
    df = pd.DataFrame(
        {
            "timestamps": pd.to_datetime(dates),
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
    opt_hist = build_mock_options_series(
        [d.strftime("%Y-%m-%d") for d in dates],
        df["dom_close"].tolist(),
    )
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

    # 最大回撤（元/手）与简化夏普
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
) -> float:
    """在未来 horizon 根主力 K 线上按固定持仓或动态止损模拟单手实盘净盈亏（元/手）。"""
    exit_px = float(future_dom_closes[-1])
    if stop_price is not None and stop_price > 0:
        for h_px, l_px in zip(future_dom_highs, future_dom_lows):
            if side > 0 and float(l_px) <= stop_price:
                exit_px = stop_price
                break
            if side < 0 and float(h_px) >= stop_price:
                exit_px = stop_price
                break
    gross = side * (exit_px - entry_dom) * CONTRACT_MULT
    return float(gross - cost_cny)


def evaluate_kronos_live_history(
    kronos_signals: List[Dict[str, Any]], df_pair: pd.DataFrame
) -> Optional[Dict[str, Any]]:
    """只读评估 Supabase ru_signals 中已沉淀的 Kronos 实盘历史记录（样本不足时如实标注）。"""
    if not kronos_signals or df_pair.empty:
        return None
    last_dom = float(df_pair["dom_close"].iloc[-1])
    hits = 0
    in_range = 0
    checked = 0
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
    parser = argparse.ArgumentParser(description="TimesFM 3.0 (1/5/9列) vs 右侧规则 vs Kronos 同台滚动回测")
    parser.add_argument("--timeframe", choices=["1H", "4H", "1D"], default="1D")
    parser.add_argument("--horizon", type=int, default=5, help="预测步长（日线默认5根，1H默认12根）")
    parser.add_argument("--windows", type=int, default=24, help="滚动回测样本窗口数")
    parser.add_argument("--stride", type=int, default=3, help="滚动步进 bar 数")
    parser.add_argument("--fee-per-lot", type=float, default=3.0, help="单边手续费（元/手）")
    parser.add_argument("--slippage-pts", type=float, default=10.0, help="双边滑点合计（元/吨，10元=2跳）")
    parser.add_argument("--no-model", action="store_true", help="使用 EWMA 统计引擎快速验证回测框架")
    parser.add_argument("--mock", action="store_true", help="使用离线仿真数据跑通全流程")
    parser.add_argument("--dry-run", action="store_true", help="不写入 Supabase")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")
    store = SupabaseStore(os.getenv("SUPABASE_URL", ""), os.getenv("SUPABASE_SERVICE_KEY", ""))

    cost_cny = args.fee_per_lot * 2.0 + args.slippage_pts * CONTRACT_MULT  # 默认 6 + 100 = 106 元/手
    context_min = 90
    total_need = context_min + args.windows * args.stride + args.horizon + 20

    if args.mock:
        df_pair, opt_hist = generate_mock_pair(max(240, total_need))
        kronos_signals: List[Dict[str, Any]] = []
    else:
        tq_user = os.getenv("TQ_USER", "").strip()
        tq_pass = os.getenv("TQ_PASS", "").strip()
        if not tq_user or not tq_pass:
            print("[ERROR] 请配置 TQ_USER 与 TQ_PASS", file=sys.stderr)
            return 1
        df_pair, _ = fetch_pair_tqsdk(tq_user, tq_pass, args.timeframe, length=max(260, total_need))
        opt_hist = store.fetch_options_snapshots("1D", limit=180) if store.enabled else []
        if len(opt_hist) < 50:
            spot_map = {
                pd.to_datetime(r["timestamps"]).strftime("%Y-%m-%d"): float(r["dom_close"])
                for _, r in df_pair.iterrows()
            }
            existing_d = {str(r["snapshot_time"])[:10] for r in opt_hist}
            added = backfill_shfe_daily_options(
                end_date=datetime.datetime.now(SHANGHAI_TZ).date(),
                lookback_calendar_days=140,
                existing_dates=existing_d,
                spot_by_date=spot_map,
                max_fetch_days=90,
            )
            if added:
                if not args.dry_run and store.enabled:
                    store.upsert_options_snapshots(added, granularity="1D")
                opt_hist.extend(added)
                opt_hist.sort(key=lambda x: str(x.get("snapshot_time", "")))
        kronos_signals = store.fetch_latest_kronos_signals(limit=20) if store.enabled else []

    if len(df_pair) < context_min + args.horizon + 10:
        print(f"[ERROR] 对齐后的 K 线不足 ({len(df_pair)})，无法执行滚动回测", file=sys.stderr)
        return 1

    # 生成滚动切点（严格满足 t + horizon < len(df_pair)）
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
        f"[同台回测启动] 周期={args.timeframe} 步长={args.horizon} 滚动窗口={len(cut_indices)} "
        f"({sample_start} ~ {sample_end}) | 单手总成本={cost_cny:.0f}元 | 期权历史={len(opt_hist)}条",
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
        # 1. 分别对 TimesFM 1列 / 5列 / 9列 执行批量滚动预测（比逐窗口循环快 5~8 倍）
        for fm in (1, 5, 9):
            contexts: List[np.ndarray] = []
            covs: List[Optional[np.ndarray]] = []
            ivs: List[Optional[float]] = []

            for t in cut_indices:
                sub = df_pair.iloc[: t + 1]
                feats = build_ru_features(
                    sub,
                    feature_mode=fm,
                    options_history=opt_hist,
                    latest_option=None,
                    max_context=192,
                )
                contexts.append(feats["target"])
                covs.append(feats["past_only_covariates"])
                ivs.append(None)

            t0 = time.time()
            mats, engine_used = forecaster.predict_ret_quantiles_batch(
                contexts=contexts,
                horizon=args.horizon,
                past_only_covariates=covs if fm > 1 else None,
                bars_per_year=bars_per_year,
                atm_ivs=ivs,
            )
            print(f"[回测] TimesFM-{fm}列 ({engine_used}) {len(cut_indices)} 窗口完成，耗时 {time.time() - t0:.1f}s", flush=True)

            pnls: List[float] = []
            dir_hits: List[int] = []
            cover_hits: List[int] = []
            widths: List[float] = []
            pinballs: List[float] = []

            for t, mat in zip(cut_indices, mats):
                w0 = float(df_pair["close"].iloc[t])
                d0 = float(df_pair["dom_close"].iloc[t])
                pts = _reconstruct_price_quantiles(w0, d0, mat)
                end_pt = pts[-1]

                fut_d_closes = df_pair["dom_close"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                fut_d_highs = df_pair["dom_high"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                fut_d_lows = df_pair["dom_low"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
                actual_end = float(fut_d_closes[-1])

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

                # 零样本方向交易：预期变动超过 0.35% 才入场，按对方 P10/P90 做止损
                if abs(pred_ret) >= 0.0035:
                    side = 1 if pred_ret > 0 else -1
                    sl = p10 if side > 0 else p90
                    pnls.append(_simulate_trade_pnl(side, d0, fut_d_closes, fut_d_highs, fut_d_lows, sl, cost_cny))

                if fm == 9:
                    tfm9_by_t[t] = {
                        "p10": p10,
                        "p50": p50,
                        "p90": p90,
                        "width_pct": (p90 - p10) / max(d0, 1.0) * 100.0,
                    }

            mode_results[fm] = _summarize_trades(
                f"TimesFM-{fm}列 ({'3.0' if 'timesfm-3.0' in engine_used else 'EWMA'})",
                pnls,
                dir_hits,
                cover_hits,
                widths,
                pinballs,
            )

        # 2. 右侧趋势规则基准 vs 右侧 + TimesFM 9列波动带融合策略
        rs_pnls, rs_dirs = [], []
        fus_pnls, fus_dirs = [], []

        for t in cut_indices:
            sub = df_pair.iloc[: t + 1]
            ind = compute_right_side_indicators(sub)
            d0 = float(df_pair["dom_close"].iloc[t])
            atr_dom = ind["atr_14"] * (d0 / max(float(df_pair["close"].iloc[t]), 1.0))

            fut_d_closes = df_pair["dom_close"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            fut_d_highs = df_pair["dom_high"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            fut_d_lows = df_pair["dom_low"].iloc[t + 1 : t + 1 + args.horizon].to_numpy(dtype=float)
            actual_end = float(fut_d_closes[-1])

            score = ind["right_side_score"]
            side = 1 if score >= 60 else (-1 if score <= 40 else 0)
            if side != 0:
                rs_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
                sl_rs = round_tick(d0 - 1.5 * atr_dom) if side > 0 else round_tick(d0 + 1.5 * atr_dom)
                rs_pnls.append(_simulate_trade_pnl(side, d0, fut_d_closes, fut_d_highs, fut_d_lows, sl_rs, cost_cny))

                # 融合过滤：仅在 TimesFM 9 列未给出极端反向（P50 反向超 1.5%）且波动带宽合理时执行，
                # 并取 1.5*ATR 与 TimesFM P10/P90 的较紧止损保护回撤
                t9 = tfm9_by_t.get(t)
                if t9:
                    p10, p50, p90 = t9["p10"], t9["p50"], t9["p90"]
                    strong_conflict = (side > 0 and p50 < d0 * 0.985) or (side < 0 and p50 > d0 * 1.015)
                    if not strong_conflict:
                        fus_dirs.append(1 if side * (actual_end - d0) > 0 else 0)
                        sl_fus = max(sl_rs, p10) if side > 0 else min(sl_rs, p90)
                        fus_pnls.append(
                            _simulate_trade_pnl(side, d0, fut_d_closes, fut_d_highs, fut_d_lows, sl_fus, cost_cny)
                        )

        metrics = [
            mode_results[1],
            mode_results[5],
            mode_results[9],
            _summarize_trades("右侧趋势基准(Donchian+OI+MACD)", rs_pnls, rs_dirs),
            _summarize_trades("融合策略(右侧趋势+TimesFM9列风控)", fus_pnls, fus_dirs),
        ]
        k_live = evaluate_kronos_live_history(kronos_signals, df_pair)
        if k_live:
            metrics.append(k_live)
    finally:
        forecaster.close()

    # 生成 Markdown 对比报告
    md_lines = [
        f"## TimesFM 3.0 × RU 同台滚动回测战报（{args.timeframe} / horizon={args.horizon}）",
        f"- 样本区间：`{sample_start}` ~ `{sample_end}`（共 `{len(cut_indices)}` 个滚动窗口）",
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
    m_fus = metrics[4]
    conclusion = (
        f"TimesFM-9列 P10-P90 实际覆盖率 {m9['picp_p10_p90_pct']}%（带宽 {m9['pinaw_pct']}%），"
        f"纯方向扣费净盈亏 {m9['net_pnl_cny']:+.0f} 元/手；右侧基准 {m_rs['net_pnl_cny']:+.0f} 元/手，"
        f"叠加 TimesFM 9列波动带风控后净盈亏 {m_fus['net_pnl_cny']:+.0f} 元/手（回撤 {m_fus['max_drawdown_cny']:.0f} 元）。"
    )
    print(f"[核心结论] {conclusion}\n", flush=True)

    run_tag = f"{datetime.datetime.now(SHANGHAI_TZ).strftime('%Y-%m-%d')}_{args.timeframe}_h{args.horizon}"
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
