#!/usr/bin/env python3
"""
TimesFM 3.0 × 上期所天然橡胶 (RU) 云端定时推演 Worker

工作流：
1. 通过免费天勤 TqSdk 一次拉取加权合约 KQ.i@SHFE.ru (1H/4H/1D)、主力映射 KQ.m@SHFE.ru 与实时 RU 期权链
2. 自动检查并增量回填近 60 交易日 SHFE 官方日线期权快照到 timesfm_ru_options_snapshots（解决 9 列冷启动）
3. 对 1H / 4H / 1D 同步运行 TimesFM 3.0 的 1列 / 5列 / 9列概率分位推理，并生成横向对比摘要
4. 只读拉取 kronos-ru-suite 的最新 ru_signals，计算「TimesFM 9列分位带 vs Kronos 路径」共振与偏差
5. 写入独立表 timesfm_ru_forecasts（绝不修改任何旧表），供红米 K70 对照 APK 直接拉取
"""

from __future__ import annotations

import argparse
import datetime
import gc
import json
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
    fetch_live_ru_options,
    round_tick,
)
from supabase_store import SupabaseStore
from timesfm_engine import TimesFM3RuForecaster, compute_right_side_indicators

WEIGHTED_SYMBOL = "KQ.i@SHFE.ru"
DOMINANT_SYMBOL = "KQ.m@SHFE.ru"


def now_shanghai() -> datetime.datetime:
    return datetime.datetime.now(SHANGHAI_TZ)


def _clean_tq_klines(raw_df: pd.DataFrame) -> pd.DataFrame:
    df = raw_df[(raw_df["datetime"] > 0) & raw_df["close"].notna()].copy()
    ts = (
        pd.to_datetime(df["datetime"], unit="ns", utc=True)
        .dt.tz_convert("Asia/Shanghai")
        .dt.tz_localize(None)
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


def generate_mock_market() -> Tuple[str, float, Dict[str, pd.DataFrame], List[Dict[str, Any]]]:
    """生成高仿真加权 RU (1H/4H/1D) 与期权历史序列用于离线测试。"""
    rng = np.random.default_rng(2026)

    def _mk(n: int, step_min: int, base: float, sigma: float) -> pd.DataFrame:
        t0 = now_shanghai().replace(minute=0, second=0, microsecond=0) - datetime.timedelta(minutes=step_min * n)
        ts = [t0 + datetime.timedelta(minutes=step_min * i) for i in range(n)]
        px = [base]
        for i in range(1, n):
            drift = 5.0 if i > n - 20 else 1.5
            px.append(max(13500.0, round_tick(px[-1] + drift + rng.normal(0, sigma))))
        opens = [px[0]] + px[:-1]
        highs = [round_tick(max(o, c) + abs(rng.normal(sigma * 0.65, sigma * 0.35))) for o, c in zip(opens, px)]
        lows = [round_tick(min(o, c) - abs(rng.normal(sigma * 0.65, sigma * 0.35))) for o, c in zip(opens, px)]
        vb = 16000 if step_min == 60 else (55000 if step_min == 240 else 180000)
        vols = [int(max(1000, rng.normal(vb, vb * 0.25))) for _ in range(n)]
        ois = [int(215000 + i * 35 + rng.normal(0, 600)) for _ in range(n)]
        return pd.DataFrame(
            {
                "timestamps": pd.to_datetime([t.replace(tzinfo=None) for t in ts]),
                "open": opens,
                "high": highs,
                "low": lows,
                "close": px,
                "volume": vols,
                "close_oi": ois,
            }
        )

    df_1d = _mk(160, 1440, 17800.0, 145.0)
    last_w = float(df_1d["close"].iloc[-1])
    df_4h = _mk(240, 240, last_w - 600.0, 75.0)
    df_4h.loc[df_4h.index[-1], "close"] = last_w
    df_1h = _mk(320, 60, last_w - 300.0, 38.0)
    df_1h.loc[df_1h.index[-1], "close"] = last_w

    dom_price = round_tick(last_w * 1.012)
    dates = [pd.to_datetime(t).strftime("%Y-%m-%d") for t in df_1d["timestamps"].tail(70)]
    spots = [float(p) * 1.012 for p in df_1d["close"].tail(70)]
    opt_hist = build_mock_options_series(dates, spots)
    return "SHFE.ru2705", dom_price, {"1H": df_1h, "4H": df_4h, "1D": df_1d}, opt_hist


def fetch_ru_market_tqsdk(
    tq_user: str,
    tq_pass: str,
    historical_ivs: List[float],
) -> Tuple[str, float, Dict[str, pd.DataFrame], Dict[str, Any]]:
    """通过天勤 TqSdk 一次拉取加权 KQ.i@SHFE.ru (1H/4H/1D)、主力现价与实时 RU 期权链（带连接重试）。"""
    from tqsdk import TqApi, TqAuth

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
        dom_quote = api.get_quote(DOMINANT_SYMBOL)
        k_1h = api.get_kline_serial(WEIGHTED_SYMBOL, 3600, data_length=360)
        k_4h = api.get_kline_serial(WEIGHTED_SYMBOL, 14400, data_length=240)
        k_1d = api.get_kline_serial(WEIGHTED_SYMBOL, 86400, data_length=200)

        deadline = time.time() + 28.0
        while time.time() < deadline:
            api.wait_update(deadline=deadline)
            ok_1h = (k_1h["datetime"] > 0).sum() >= 150
            ok_4h = (k_4h["datetime"] > 0).sum() >= 100
            ok_1d = (k_1d["datetime"] > 0).sum() >= 80
            ok_dom = bool(getattr(dom_quote, "underlying_symbol", ""))
            if ok_1h and ok_4h and ok_1d and ok_dom:
                break

        dom_contract = str(getattr(dom_quote, "underlying_symbol", "") or "SHFE.ru2705")
        df_1h = _clean_tq_klines(k_1h)
        df_4h = _clean_tq_klines(k_4h)
        df_1d = _clean_tq_klines(k_1d)

        last_w = float(df_1h["close"].iloc[-1]) if not df_1h.empty else float(df_1d["close"].iloc[-1])
        dom_px_candidates = [
            getattr(dom_quote, "last_price", None),
            getattr(dom_quote, "settlement", None),
            getattr(dom_quote, "pre_close", None),
            getattr(dom_quote, "pre_settlement", None),
        ]
        dom_price = next((float(v) for v in dom_px_candidates if v is not None and not np.isnan(v) and float(v) > 0), last_w)

        live_opt = fetch_live_ru_options(
            dominant_contract=dom_contract,
            spot_price=dom_price,
            api=api,
            now_cst=now_shanghai(),
            historical_ivs=historical_ivs,
        )
    finally:
        api.close()
        gc.collect()

    return dom_contract, round_tick(dom_price), {"1H": df_1h, "4H": df_4h, "1D": df_1d}, live_opt


def _build_recent_candles(df_weighted: pd.DataFrame, dom_ratio: float, count: int = 48) -> List[Dict[str, Any]]:
    sub = df_weighted.tail(count)
    candles: List[Dict[str, Any]] = []
    for _, row in sub.iterrows():
        ts = pd.to_datetime(row["timestamps"])
        candles.append(
            {
                "ts": ts.strftime("%Y-%m-%d %H:%M"),
                "label": ts.strftime("%m-%d %H:%M") if (ts.hour or ts.minute) else ts.strftime("%m-%d"),
                "open": round_tick(float(row["open"]) * dom_ratio),
                "high": round_tick(float(row["high"]) * dom_ratio),
                "low": round_tick(float(row["low"]) * dom_ratio),
                "close": round_tick(float(row["close"]) * dom_ratio),
                "volume": int(round(float(row["volume"]))),
                "oi": int(round(float(row["close_oi"]))),
            }
        )
    return candles


def _build_kronos_compare(
    tf_name: str,
    tfm_res: Dict[str, Any],
    kronos_signals: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """将 TimesFM 9 列 P10-P90 区间与 kronos-ru-suite 最新实盘信号做交叉校验。"""
    if not kronos_signals:
        return {"available": False, "note": "暂未拉取到 Kronos 历史对照信号"}

    ks = kronos_signals[0]
    k_close = float(ks.get("kronos_pred_close") or 0.0)
    k_high = float(ks.get("kronos_pred_high") or 0.0)
    k_low = float(ks.get("kronos_pred_low") or 0.0)
    k_bias = str(ks.get("kronos_bias") or "NEUTRAL")
    k_dir = str(ks.get("direction") or "WAIT")

    p10 = float(tfm_res["p10_end"])
    p50 = float(tfm_res["p50_end"])
    p90 = float(tfm_res["p90_end"])
    last_d = float(tfm_res["last_dominant_price"])

    in_band = (p10 <= k_close <= p90) if k_close > 0 else False
    tfm_bias = "BULL" if p50 > last_d * 1.002 else ("BEAR" if p50 < last_d * 0.998 else "NEUTRAL")
    aligned = (k_bias == tfm_bias) or (tfm_bias == "NEUTRAL")

    if k_close > p90:
        verdict = f"Kronos 目标({int(k_close)})高于 TimesFM P90({int(p90)})，警惕乐观过冲"
    elif k_close < p10 and k_close > 0:
        verdict = f"Kronos 目标({int(k_close)})低于 TimesFM P10({int(p10)})，警惕悲观过冲"
    elif aligned and in_band:
        verdict = f"双模型共振：Kronos({k_bias}/{int(k_close)})落入 TimesFM P10-P90 区间内"
    else:
        verdict = f"方向轻度分歧：Kronos 偏 {k_bias}({int(k_close)})，TimesFM 中位 {int(p50)}，以波动带风控为准"

    return {
        "available": True,
        "timeframe_ref": tf_name,
        "kronos_bar_time": ks.get("bar_time"),
        "kronos_contract": ks.get("contract"),
        "kronos_direction": k_dir,
        "kronos_confidence": ks.get("confidence"),
        "kronos_bias": k_bias,
        "kronos_consensus": ks.get("kronos_consensus"),
        "kronos_pred_close": round_tick(k_close),
        "kronos_pred_high": round_tick(k_high),
        "kronos_pred_low": round_tick(k_low),
        "kronos_paths": (ks.get("kronos_paths") or [])[:16],
        "kronos_in_timesfm_p10_p90": in_band,
        "timesfm_bias": tfm_bias,
        "bias_aligned": aligned,
        "diff_p50_pts": round(k_close - p50, 1) if k_close > 0 else 0.0,
        "verdict": verdict,
    }


def _settle_pending_arena(store: SupabaseStore, df_1h_weighted: pd.DataFrame, dom_ratio: float) -> int:
    """用最新拉到的真实 1H K 线自动结算已走过 12 根 K 线的历史双模型对战条目。"""
    pending = store.fetch_unsettled_arena(limit=30)
    if not pending or df_1h_weighted.empty:
        return 0
    ts_list = pd.to_datetime(df_1h_weighted["timestamps"]).tolist()
    close_list = df_1h_weighted["close"].astype(float).tolist()
    settled_cnt = 0

    for row in pending:
        bt_str = str(row.get("bar_time") or "")
        try:
            bt = pd.to_datetime(bt_str)
        except Exception:
            continue
        # 找到大于等于 bar_time 的起始索引，走满 12 根 1H K 线即结算
        start_idx = next((i for i, t in enumerate(ts_list) if t >= bt), None)
        if start_idx is None or (start_idx + 12) >= len(close_list):
            continue
        settle_idx = start_idx + 12
        actual_close = round_tick(close_list[settle_idx] * dom_ratio)
        settle_bar = ts_list[settle_idx].strftime("%Y-%m-%d %H:%M")

        entry = float(row.get("entry_price") or 0.0)
        if entry <= 0:
            continue
        actual_ret = round((actual_close - entry) / entry * 100.0, 3)

        p10 = float(row.get("tfm_p10") or 0.0)
        p50 = float(row.get("tfm_p50") or entry)
        p90 = float(row.get("tfm_p90") or 0.0)
        k_close = float(row.get("kronos_pred_close") or 0.0)
        k_low = float(row.get("kronos_pred_low") or 0.0)
        k_high = float(row.get("kronos_pred_high") or 0.0)

        updates = {
            "settled": True,
            "settled_at": now_shanghai().isoformat(),
            "settle_bar_time": settle_bar,
            "actual_close": actual_close,
            "actual_ret_pct": actual_ret,
            "tfm_dir_hit": bool((p50 - entry) * (actual_close - entry) > 0),
            "tfm_band_hit": bool(p10 <= actual_close <= p90) if (p10 > 0 and p90 > 0) else None,
            "kronos_dir_hit": bool((k_close - entry) * (actual_close - entry) > 0) if k_close > 0 else None,
            "kronos_band_hit": bool(k_low <= actual_close <= k_high) if (k_low > 0 and k_high > 0) else None,
        }
        if store.settle_arena_row(int(row["id"]), updates):
            settled_cnt += 1
    return settled_cnt


def main() -> int:
    parser = argparse.ArgumentParser(description="TimesFM 3.0 × RU 云端定时推演与对比入库")
    parser.add_argument("--timeframes", default="1H,4H,1D", help="推演周期列表，逗号分隔")
    parser.add_argument("--modes", default="1,5,9", help="特征列模式列表，逗号分隔")
    parser.add_argument("--backfill-days", type=int, default=65, help="SHFE 历史日线期权增量回填天数")
    parser.add_argument("--no-model", action="store_true", help="跳过加载 TimesFM 3.0 权重，使用 EWMA 统计分位引擎")
    parser.add_argument("--mock", action="store_true", help="使用本地仿真行情和期权数据联调")
    parser.add_argument("--dry-run", action="store_true", help="仅打印输出，不写入 Supabase")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env")
    sb_url = os.getenv("SUPABASE_URL", "").strip()
    sb_key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    store = SupabaseStore(sb_url, sb_key)

    timeframes = [x.strip() for x in args.timeframes.split(",") if x.strip() in ("15m", "1H", "4H", "1D")]
    feature_modes = [int(x.strip()) for x in args.modes.split(",") if x.strip() in ("1", "5", "9")]
    horizons = {"15m": 12, "1H": 12, "4H": 12, "1D": 10}

    # 1. 拉取已有日线期权历史快照
    existing_opt_rows = store.fetch_options_snapshots("1D", limit=120) if (store.enabled and not args.mock) else []
    historical_ivs = [float(r["atm_iv"]) for r in existing_opt_rows if r.get("atm_iv") is not None]

    # 2. 获取行情与实时期权
    if args.mock:
        dom_contract, dom_price, tf_dfs, mock_opts = generate_mock_market()
        opt_history = mock_opts
        live_opt = mock_opts[-1]
    else:
        tq_user = os.getenv("TQ_USER", "").strip()
        tq_pass = os.getenv("TQ_PASS", "").strip()
        if not tq_user or not tq_pass:
            print("[ERROR] 请配置 TQ_USER 与 TQ_PASS", file=sys.stderr)
            return 1
        dom_contract, dom_price, tf_dfs, live_opt = fetch_ru_market_tqsdk(tq_user, tq_pass, historical_ivs)

        # 增量回填 SHFE 日线期权快照（首次冷启动多补一些，日常运行仅补最近 10 天）
        existing_dates = {str(r["snapshot_time"])[:10] for r in existing_opt_rows}
        if args.backfill_days > 0:
            df_1d = tf_dfs["1D"]
            dom_ratio_est = dom_price / max(float(df_1d["close"].iloc[-1]), 1.0)
            spot_by_date = {
                pd.to_datetime(row["timestamps"]).strftime("%Y-%m-%d"): round_tick(float(row["close"]) * dom_ratio_est)
                for _, row in df_1d.iterrows()
            }
            need_days = 10 if len(existing_dates) >= 20 else args.backfill_days
            print(f"[期权回填] 已有日线快照 {len(existing_dates)} 条，增量检查最近 {need_days} 天 SHFE 期权日报...", flush=True)
            new_daily = backfill_shfe_daily_options(
                end_date=now_shanghai().date(),
                lookback_calendar_days=max(need_days + 15, 25),
                existing_dates=existing_dates,
                spot_by_date=spot_by_date,
                max_fetch_days=need_days,
            )
            if new_daily:
                print(f"[期权回填] 成功解析 {len(new_daily)} 个交易日真实 RU 期权聚合指标", flush=True)
                if not args.dry_run and store.enabled:
                    store.upsert_options_snapshots(new_daily, granularity="1D")
                existing_opt_rows.extend(new_daily)
                existing_opt_rows.sort(key=lambda x: str(x.get("snapshot_time", "")))

        if live_opt.get("available") and not args.dry_run and store.enabled:
            store.upsert_options_snapshots([live_opt], granularity="1H")

        opt_history = existing_opt_rows

    print(
        f"[行情就绪] 加权={WEIGHTED_SYMBOL} 主力={dom_contract}({dom_price}) | "
        f"期权源={live_opt.get('source')} ATM_IV={live_opt.get('atm_iv')}% "
        f"25D_Skew={live_opt.get('skew_25d')}% PCR_OI={live_opt.get('pcr_oi')} "
        f"PCR_Vol={live_opt.get('pcr_vol')} 历史日线快照={len(opt_history)}条",
        flush=True,
    )

    # 3. 只读拉取 Kronos 最新信号做交叉对比（绝不改旧表）
    kronos_signals = store.fetch_latest_kronos_signals(limit=5) if (store.enabled and not args.mock) else []

    # 4. 初始化 TimesFM 3.0 推理引擎
    model_enabled = (not args.no_model) and (os.getenv("TIMESFM_ENABLED", "true").lower() == "true")
    forecaster = TimesFM3RuForecaster(
        checkpoint_path=os.getenv("TIMESFM_MODEL_ID", "google/timesfm-3.0-pytorch"),
        device=os.getenv("TIMESFM_DEVICE", "cpu"),
        enabled=model_enabled,
        batch_size=4,
    )

    summary_rows: List[Dict[str, Any]] = []
    try:
        for tf in timeframes:
            df_w = tf_dfs[tf]
            ind = compute_right_side_indicators(df_w)
            last_w = float(df_w["close"].iloc[-1])
            dom_ratio = dom_price / max(last_w, 1.0)
            recent_candles = _build_recent_candles(df_w, dom_ratio, count=48)

            # 对同一周期的 1/5/9 列分别推演并汇总横向对比
            per_mode: Dict[int, Dict[str, Any]] = {}
            for fm in feature_modes:
                t0 = time.time()
                res = forecaster.forecast_single(
                    df_weighted=df_w,
                    last_dominant_price=dom_price,
                    timeframe=tf,
                    feature_mode=fm,
                    horizon=horizons[tf],
                    options_history=opt_history,
                    latest_option=live_opt,
                )
                elapsed = time.time() - t0
                per_mode[fm] = res
                print(
                    f"[TimesFM {tf} | {fm}列] ({elapsed:.1f}s, {res['model_engine']}) "
                    f"现价={dom_price} -> P10={res['p10_end']} / P50={res['p50_end']} / P90={res['p90_end']} "
                    f"(带宽={res['band_width_pct']}%, 期权覆盖={res['options_coverage_pct']}%)",
                    flush=True,
                )

            mode_cmp = {
                f"m{fm}": {
                    "p10_end": r["p10_end"],
                    "p50_end": r["p50_end"],
                    "p90_end": r["p90_end"],
                    "band_width_pct": r["band_width_pct"],
                    "expected_ret_pct": r["expected_ret_pct"],
                    "options_coverage_pct": r["options_coverage_pct"],
                }
                for fm, r in per_mode.items()
            }

            for fm, res in per_mode.items():
                k_cmp = _build_kronos_compare(tf, res, kronos_signals)
                ind_with_meta = dict(ind)
                ind_with_meta["band_scale"] = res.get("band_scale", 1.0)
                ind_with_meta["long_asymmetry"] = res.get("long_asymmetry", 1.0)
                ind_with_meta["short_asymmetry"] = res.get("short_asymmetry", 1.0)

                record = {
                    "bar_time": ind["bar_time"],
                    "weighted_symbol": WEIGHTED_SYMBOL,
                    "dominant_contract": dom_contract,
                    "timeframe": tf,
                    "feature_mode": fm,
                    "horizon": res["horizon"],
                    "model_engine": res["model_engine"],
                    "last_weighted_price": res["last_weighted_price"],
                    "last_dominant_price": res["last_dominant_price"],
                    "p10_end": res["p10_end"],
                    "p50_end": res["p50_end"],
                    "p90_end": res["p90_end"],
                    "band_width_pct": res["band_width_pct"],
                    "expected_ret_pct": res["expected_ret_pct"],
                    "right_side_score": ind["right_side_score"],
                    "options_coverage_pct": res["options_coverage_pct"],
                    "recent_candles": recent_candles,
                    "forecast_points": res["forecast_points"],
                    "mode_comparison": mode_cmp,
                    "options_snapshot": live_opt,
                    "indicators": ind_with_meta,
                    "kronos_compare": k_cmp,
                    "note": (
                        f"加权 {WEIGHTED_SYMBOL} → 主力 {dom_contract} | 保形系数 {res.get('band_scale', 1.0):.2f}x | "
                        f"多空赔率空间 {res.get('long_asymmetry', 1.0):.2f} / {res.get('short_asymmetry', 1.0):.2f}"
                    ),
                }
                summary_rows.append(
                    {
                        "tf": tf,
                        "mode": fm,
                        "p10": res["p10_end"],
                        "p50": res["p50_end"],
                        "p90": res["p90_end"],
                        "width_pct": res["band_width_pct"],
                        "engine": res["model_engine"],
                        "kronos_verdict": k_cmp.get("verdict", ""),
                    }
                )
                if not args.dry_run and store.enabled:
                    store.upsert_forecast(record)

                # 将 1H 周期的 TimesFM-9列 与 Kronos 最新信号成对写入双模型实盘对战台账
                if tf == "1H" and fm == 9 and k_cmp.get("available") and not args.dry_run and store.enabled:
                    arena_row = {
                        "match_key": f"{dom_contract}|1H|{ind['bar_time']}",
                        "contract": dom_contract,
                        "timeframe": "1H",
                        "bar_time": ind["bar_time"],
                        "entry_price": res["last_dominant_price"],
                        "tfm_p10": res["p10_end"],
                        "tfm_p50": res["p50_end"],
                        "tfm_p90": res["p90_end"],
                        "tfm_band_scale": res.get("band_scale", 1.0),
                        "tfm_bias": k_cmp.get("timesfm_bias", "NEUTRAL"),
                        "kronos_bar_time": k_cmp.get("kronos_bar_time"),
                        "kronos_direction": k_cmp.get("kronos_direction"),
                        "kronos_bias": k_cmp.get("kronos_bias", "NEUTRAL"),
                        "kronos_pred_close": k_cmp.get("kronos_pred_close"),
                        "kronos_pred_low": k_cmp.get("kronos_pred_low"),
                        "kronos_pred_high": k_cmp.get("kronos_pred_high"),
                        "bias_aligned": bool(k_cmp.get("bias_aligned")),
                        "kronos_in_tfm_band": bool(k_cmp.get("kronos_in_timesfm_p10_p90")),
                        "opt_atm_iv": live_opt.get("atm_iv"),
                        "opt_skew_25d": live_opt.get("skew_25d"),
                        "right_side_score": ind["right_side_score"],
                    }
                    if store.upsert_arena_pair(arena_row):
                        print(f"[对战台账] 已存档 1H 双模型对战快照: {arena_row['match_key']}", flush=True)

        # 自动结算历史未结算的 1H 对战记录
        if "1H" in tf_dfs and not args.dry_run and store.enabled:
            last_1h_w = float(tf_dfs["1H"]["close"].iloc[-1])
            settled_n = _settle_pending_arena(store, tf_dfs["1H"], dom_price / max(last_1h_w, 1.0))
            if settled_n > 0:
                print(f"[对战台账] 本次自动结算 {settled_n} 条历史双模型实盘预测。", flush=True)
    finally:
        forecaster.close()

    if args.dry_run:
        print("\n[DRY-RUN 汇总]")
        print(json.dumps(summary_rows, ensure_ascii=False, indent=2))
    else:
        print(f"\n[成功] 已将 {len(summary_rows)} 条 TimesFM 预测同步写入 Supabase (timesfm_ru_forecasts)。", flush=True)

    # 若在 GitHub Actions 环境，写出清晰 Markdown 摘要
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = [
            f"## TimesFM 3.0 × RU 推演汇总 ({dom_contract} 现价 {dom_price})",
            f"- 真实期权源：`{live_opt.get('source')}` | ATM IV: `{live_opt.get('atm_iv')}%` | 25D Skew: `{live_opt.get('skew_25d')}%` | PCR_OI: `{live_opt.get('pcr_oi')}` | PCR_Vol: `{live_opt.get('pcr_vol')}`",
            "",
            "| 周期 | 特征列 | 引擎 | P10 | P50 | P90 | 带宽% | Kronos 对照 |",
            "| :---: | :---: | :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
        for s in summary_rows:
            lines.append(
                f"| {s['tf']} | {s['mode']}列 | `{s['engine']}` | {s['p10']:.0f} | {s['p50']:.0f} | {s['p90']:.0f} | {s['width_pct']:.2f}% | {s['kronos_verdict']} |"
            )
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
