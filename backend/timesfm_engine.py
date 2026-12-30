#!/usr/bin/env python3
"""
TimesFM 3.0 × 上期所天然橡胶 (RU) 核心特征与概率分位推理引擎

设计原则：
1. 严格基于加权合约 KQ.i@SHFE.ru 建模，消除换月跳空；输出时按比例映射回当前主力合约（如 SHFE.ru2705）
2. 去共线性 1 / 5 / 9 列特征工程：
   - 1列（基准）：log_ret
   - 5列（量仓压缩）：log_ret + 振幅(H-L)/C + 实体强弱(C-O)/C + ΔOI + 相对成交量(量比)
   - 9列（期权增强）：上述 5 列 + RU 真实期权聚合指标 (atm_iv, skew_25d, pcr_oi, pcr_vol)
3. 优先加载官方 TimesFM 3.0 (google/timesfm-3.0-pytorch)，利用 past_only_covariates 原生注入协变量；
   模型不可用或禁用时平滑回退 EWMA 波动率分位引擎并显式标注 model_engine
4. 收益率分位 -> 价格分位带还原采用独立增量平方和波动合成，防止多步直接累加导致 P10-P90 过度发散
"""

from __future__ import annotations

import gc
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

TICK_SIZE = 5.0
QUANTILE_LEVELS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
Z_BY_Q = {
    0.05: -1.6449,
    0.10: -1.2816,
    0.20: -0.8416,
    0.50: 0.0,
    0.80: 0.8416,
    0.90: 1.2816,
    0.95: 1.6449,
}


def round_tick(price: float) -> float:
    if price is None or math.isnan(price) or math.isinf(price):
        return 0.0
    return float(round(price / TICK_SIZE) * TICK_SIZE)


def align_options_to_bars(
    df_bars: pd.DataFrame,
    options_history: Sequence[Dict[str, Any]],
    latest_option: Optional[Dict[str, Any]] = None,
) -> Tuple[pd.DataFrame, float]:
    """
    严格无未来函数（backward merge_asof）将真实 RU 期权快照对齐到 K 线时间戳。
    返回 (含 atm_iv/skew_25d/pcr_oi/pcr_vol 的 DataFrame, 真实命中覆盖率%)。
    """
    n = len(df_bars)
    out = pd.DataFrame(index=df_bars.index)
    records: List[Dict[str, Any]] = []

    for item in options_history or []:
        ts_str = item.get("snapshot_time")
        atm_iv = item.get("atm_iv")
        if not ts_str or atm_iv is None:
            continue
        ts = pd.to_datetime(ts_str, errors="coerce")
        if pd.isna(ts):
            continue
        # 日线快照统一对齐到当日 15:00 收盘点，避免盘中 bar 提前看到收盘数据
        if len(str(ts_str).strip()) == 10:
            ts = ts + pd.Timedelta(hours=15)
        records.append(
            {
                "opt_ts": ts,
                "atm_iv": float(atm_iv),
                "skew_25d": float(item.get("skew_25d") or 0.0),
                "pcr_oi": float(item.get("pcr_oi") or 1.0),
                "pcr_vol": float(item.get("pcr_vol") or item.get("pcr_oi") or 1.0),
            }
        )

    if latest_option and latest_option.get("available") and latest_option.get("atm_iv") is not None:
        ts_str = latest_option.get("snapshot_time")
        ts = pd.to_datetime(ts_str, errors="coerce") if ts_str else pd.NaT
        if pd.isna(ts) and n > 0:
            ts = pd.to_datetime(df_bars["timestamps"].iloc[-1])
        records.append(
            {
                "opt_ts": ts,
                "atm_iv": float(latest_option["atm_iv"]),
                "skew_25d": float(latest_option.get("skew_25d") or 0.0),
                "pcr_oi": float(latest_option.get("pcr_oi") or 1.0),
                "pcr_vol": float(latest_option.get("pcr_vol") or latest_option.get("pcr_oi") or 1.0),
            }
        )

    if not records or n == 0:
        # 历史期权完全为空时，使用 20 周期实现波动率做冷启动占位并报告覆盖率为 0%
        log_ret = np.log(df_bars["close"].astype(float) / df_bars["close"].astype(float).shift(1)).fillna(0.0)
        rv20 = (log_ret.rolling(20, min_periods=5).std().bfill().fillna(0.012) * math.sqrt(252.0) * 100.0).clip(8.0, 80.0)
        out["atm_iv"] = (rv20 * 1.05).values
        out["skew_25d"] = 0.0
        out["pcr_oi"] = 1.0
        out["pcr_vol"] = 1.0
        return out, 0.0

    opt_df = (
        pd.DataFrame(records)
        .sort_values("opt_ts")
        .drop_duplicates(subset=["opt_ts"], keep="last")
        .reset_index(drop=True)
    )
    opt_df["opt_ts"] = pd.to_datetime(opt_df["opt_ts"]).astype("datetime64[ns]")
    bar_ts = pd.DataFrame({"bar_ts": pd.to_datetime(df_bars["timestamps"]).astype("datetime64[ns]").values})
    merged = pd.merge_asof(bar_ts, opt_df, left_on="bar_ts", right_on="opt_ts", direction="backward")
    hit_count = int(merged["atm_iv"].notna().sum())
    coverage_pct = round(hit_count / max(n, 1) * 100.0, 2)

    # 仅对最早期尚无 SHFE 快照的前导段做向后回填，保证无 NaN 且绝不篡改已命中点
    for col, default_v in [("atm_iv", 23.0), ("skew_25d", 0.0), ("pcr_oi", 0.8), ("pcr_vol", 0.8)]:
        out[col] = merged[col].bfill().fillna(default_v).astype(float).values

    return out, coverage_pct


def build_ru_features(
    df_bars: pd.DataFrame,
    feature_mode: int = 9,
    options_history: Optional[Sequence[Dict[str, Any]]] = None,
    latest_option: Optional[Dict[str, Any]] = None,
    max_context: int = 256,
) -> Dict[str, Any]:
    """
    构建去共线性 1/5/9 列输入矩阵：
    - target: (L,) float32 — log_ret
    - past_only_covariates: None (1列) / (4, L) (5列) / (8, L) (9列) float32
    """
    if len(df_bars) < 30:
        raise ValueError(f"K 线样本数不足 ({len(df_bars)} < 30)")

    df = df_bars.copy().reset_index(drop=True)
    close = df["close"].astype(float).clip(lower=1.0)
    open_p = df["open"].astype(float).clip(lower=1.0)
    high = df["high"].astype(float).clip(lower=1.0)
    low = df["low"].astype(float).clip(lower=1.0)
    vol = df["volume"].astype(float).clip(lower=0.0)
    oi = df["close_oi"].astype(float).clip(lower=1.0)

    log_ret = np.log(close / close.shift(1)).fillna(0.0).clip(-0.12, 0.12)
    amplitude = ((high - low) / close).fillna(0.0).clip(0.0, 0.15)
    body_strength = ((close - open_p) / close).fillna(0.0).clip(-0.12, 0.12)
    delta_oi = ((oi - oi.shift(1)) / oi.shift(1)).fillna(0.0).clip(-0.25, 0.25)
    vol_ma20 = vol.shift(1).rolling(20, min_periods=5).mean().bfill().replace(0.0, np.nan)
    rel_vol = (vol / vol_ma20).fillna(1.0).clip(0.0, 5.0)

    opt_aligned, opt_cov_pct = align_options_to_bars(df, options_history or [], latest_option=latest_option)

    # 丢弃首根 log_ret=0 的边界行，并截断至最近 max_context 根
    start_idx = max(1, len(df) - max_context)
    target = log_ret.iloc[start_idx:].to_numpy(dtype=np.float32)

    cov_names: List[str] = []
    cov_rows: List[np.ndarray] = []

    if feature_mode >= 5:
        cov_names.extend(["amplitude", "body_strength", "delta_oi", "rel_vol"])
        cov_rows.extend(
            [
                amplitude.iloc[start_idx:].to_numpy(dtype=np.float32),
                body_strength.iloc[start_idx:].to_numpy(dtype=np.float32),
                delta_oi.iloc[start_idx:].to_numpy(dtype=np.float32),
                rel_vol.iloc[start_idx:].to_numpy(dtype=np.float32),
            ]
        )

    if feature_mode >= 9:
        cov_names.extend(["atm_iv", "skew_25d", "pcr_oi", "pcr_vol"])
        cov_rows.extend(
            [
                (opt_aligned["atm_iv"].iloc[start_idx:].to_numpy(dtype=np.float32) / 100.0),
                (opt_aligned["skew_25d"].iloc[start_idx:].to_numpy(dtype=np.float32) / 100.0),
                np.clip(opt_aligned["pcr_oi"].iloc[start_idx:].to_numpy(dtype=np.float32), 0.05, 5.0),
                np.clip(opt_aligned["pcr_vol"].iloc[start_idx:].to_numpy(dtype=np.float32), 0.05, 5.0),
            ]
        )

    past_only_cov = np.stack(cov_rows, axis=0).astype(np.float32) if cov_rows else None
    return {
        "target": target,
        "past_only_covariates": past_only_cov,
        "feature_names": ["log_ret"] + cov_names,
        "options_coverage_pct": opt_cov_pct if feature_mode >= 9 else 0.0,
        "context_len": int(len(target)),
    }


def compute_right_side_indicators(df: pd.DataFrame) -> Dict[str, Any]:
    """计算 RU 右侧 5 因子指标（Donchian30、EMA12/26、RSI14、MACD、ATR14、ΔOI、量比、0-100 综合评分）。"""
    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    vol = df["volume"].astype(float)
    oi = df["close_oi"].astype(float)

    dc_h30 = high.shift(1).rolling(30, min_periods=10).max().bfill()
    dc_l30 = low.shift(1).rolling(30, min_periods=10).min().bfill()
    dc_m30 = 0.5 * (dc_h30 + dc_l30)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    macd_hist = 2.0 * (dif - dea)

    diff = close.diff()
    gain = diff.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-diff.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi14 = (100.0 - 100.0 / (1.0 + gain / loss.replace(0.0, np.nan))).fillna(50.0)

    prev_c = close.shift(1)
    tr = pd.concat([high - low, (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.rolling(14, min_periods=5).mean().bfill()

    vol_ma20 = vol.shift(1).rolling(20, min_periods=5).mean().bfill().replace(0.0, np.nan)
    vol_ratio = (vol / vol_ma20).fillna(1.0)
    oi_delta = (oi - oi.shift(1)).fillna(0.0)
    oi_pct5 = ((oi / oi.shift(5).replace(0.0, np.nan)) - 1.0).fillna(0.0) * 100.0
    price_delta = (close - close.shift(1)).fillna(0.0)

    last_c = float(close.iloc[-1])
    last_dc_h = float(dc_h30.iloc[-1])
    last_dc_l = float(dc_l30.iloc[-1])
    last_dc_m = float(dc_m30.iloc[-1])
    last_e12 = float(ema12.iloc[-1])
    last_e26 = float(ema26.iloc[-1])
    last_macd = float(macd_hist.iloc[-1])
    prev_macd = float(macd_hist.iloc[-2]) if len(macd_hist) >= 2 else last_macd
    last_rsi = float(rsi14.iloc[-1])
    last_atr = max(float(atr14.iloc[-1]), 25.0)
    last_vr = float(vol_ratio.iloc[-1])
    last_oi_d = float(oi_delta.iloc[-1])
    last_p_d = float(price_delta.iloc[-1])

    dc_span = max(last_dc_h - last_dc_l, 5.0)
    dc_pct = round(max(0.0, min(100.0, (last_c - last_dc_l) / dc_span * 100.0)), 1)

    if last_c > last_dc_h:
        dc_sig = "BREAK_UP"
    elif last_c < last_dc_l:
        dc_sig = "BREAK_DOWN"
    else:
        dc_sig = "RANGE"

    if last_p_d >= 0 and last_oi_d > 0:
        oi_state = "增仓上行"
    elif last_p_d >= 0 and last_oi_d <= 0:
        oi_state = "减仓反弹"
    elif last_p_d < 0 and last_oi_d > 0:
        oi_state = "增仓杀跌"
    else:
        oi_state = "减仓阴跌"

    # 右侧 5 因子综合评分（0-100，50 为中性，>65 偏多，<35 偏空）
    score = 50.0
    if dc_sig == "BREAK_UP":
        score += 18.0
    elif dc_sig == "BREAK_DOWN":
        score -= 18.0
    else:
        score += (dc_pct - 50.0) * 0.16

    score += 10.0 if last_e12 > last_e26 else -10.0
    score += 8.0 if (last_macd > 0 and last_macd >= prev_macd) else (-8.0 if (last_macd < 0 and last_macd <= prev_macd) else 0.0)
    score += 7.0 if last_rsi >= 56 else (-7.0 if last_rsi <= 44 else 0.0)
    if last_vr >= 1.25 and last_oi_d > 0:
        score += 9.0 if last_p_d >= 0 else -9.0
    score_int = int(round(max(0.0, min(100.0, score))))

    r1 = round_tick(max(last_dc_h, last_c + 1.2 * last_atr))
    r2 = round_tick(max(float(high.tail(60).max()), r1 + 1.2 * last_atr))
    s1 = round_tick(min(last_dc_m, last_c - 1.2 * last_atr))
    s2 = round_tick(min(last_dc_l, float(low.tail(60).min()), s1 - 1.2 * last_atr))

    return {
        "bar_time": pd.to_datetime(df["timestamps"].iloc[-1]).strftime("%Y-%m-%d %H:%M"),
        "last_price": round_tick(last_c),
        "donchian_signal": dc_sig,
        "dc_high_30": round_tick(last_dc_h),
        "dc_low_30": round_tick(last_dc_l),
        "dc_mid_30": round_tick(last_dc_m),
        "dc_percentile": dc_pct,
        "ema12": round_tick(last_e12),
        "ema26": round_tick(last_e26),
        "rsi_14": round(last_rsi, 1),
        "macd_hist": round(last_macd, 2),
        "atr_14": round_tick(last_atr),
        "stop_dist_1_5_atr": round_tick(1.5 * last_atr),
        "vol_ratio": round(last_vr, 2),
        "oi_change": round(last_oi_d, 1),
        "oi_change_pct5": round(float(oi_pct5.iloc[-1]), 2),
        "oi_price_state": oi_state,
        "right_side_score": score_int,
        "r1": r1,
        "r2": r2,
        "s1": s1,
        "s2": s2,
    }


def _reconstruct_price_quantiles(
    last_weighted_price: float,
    last_dominant_price: float,
    ret_quantiles_9: np.ndarray,
    band_scale: float = 1.0,
) -> List[Dict[str, Any]]:
    """
    将 TimesFM 输出的未来 horizon 步对数收益率 9 分位 (shape: horizon × 9，对应 P10..P90)
    按独立增量波动率尺度合成为价格分位扇形带，支持保形校准系数 band_scale 微调肥尾覆盖率，
    同时按幅度映射至主力合约价。
    """
    q = np.asarray(ret_quantiles_9, dtype=np.float64)
    if q.ndim == 3:
        q = q[0]
    horizon = q.shape[0]
    dom_ratio = (last_dominant_price / last_weighted_price) if last_weighted_price > 0 else 1.0
    scale = max(0.75, min(1.80, float(band_scale)))

    q10 = np.clip(q[:, 0], -0.09, 0.09)
    q20 = np.clip(q[:, 1], -0.09, 0.09)
    q50 = np.clip(q[:, 4], -0.06, 0.06)
    q80 = np.clip(q[:, 7], -0.09, 0.09)
    q90 = np.clip(q[:, 8], -0.09, 0.09)

    cum_med = np.cumsum(q50)
    # 独立增量半宽平方和 + 保形校准系数（修正期货肥尾跳空）
    up90 = np.sqrt(np.cumsum(np.maximum(0.0005, q90 - q50) ** 2)) * scale
    dn10 = np.sqrt(np.cumsum(np.maximum(0.0005, q50 - q10) ** 2)) * scale
    up80 = np.sqrt(np.cumsum(np.maximum(0.0003, q80 - q50) ** 2)) * scale
    dn20 = np.sqrt(np.cumsum(np.maximum(0.0003, q50 - q20) ** 2)) * scale

    # P05 / P95 按正态尾部比值外推（1.6449 / 1.2816 ≈ 1.2835）
    tail_scale = 1.6449 / 1.2816
    up95 = up90 * tail_scale
    dn05 = dn10 * tail_scale

    points: List[Dict[str, Any]] = []
    for i in range(horizon):
        w_p50 = last_weighted_price * math.exp(float(cum_med[i]))
        w_p10 = last_weighted_price * math.exp(float(cum_med[i] - dn10[i]))
        w_p20 = last_weighted_price * math.exp(float(cum_med[i] - dn20[i]))
        w_p80 = last_weighted_price * math.exp(float(cum_med[i] + up80[i]))
        w_p90 = last_weighted_price * math.exp(float(cum_med[i] + up90[i]))
        w_p05 = last_weighted_price * math.exp(float(cum_med[i] - dn05[i]))
        w_p95 = last_weighted_price * math.exp(float(cum_med[i] + up95[i]))

        # 主力合约按同幅度映射
        p05 = round_tick(w_p05 * dom_ratio)
        p10 = round_tick(w_p10 * dom_ratio)
        p20 = round_tick(w_p20 * dom_ratio)
        p50 = round_tick(w_p50 * dom_ratio)
        p80 = round_tick(w_p80 * dom_ratio)
        p90 = round_tick(w_p90 * dom_ratio)
        p95 = round_tick(w_p95 * dom_ratio)

        # 保证单调不交叉
        p20 = min(p20, p50)
        p10 = min(p10, p20)
        p05 = min(p05, p10)
        p80 = max(p80, p50)
        p90 = max(p90, p80)
        p95 = max(p95, p90)

        points.append(
            {
                "step": i + 1,
                "p05": p05,
                "p10": p10,
                "p20": p20,
                "p50": p50,
                "p80": p80,
                "p90": p90,
                "p95": p95,
                "w_p10": round_tick(w_p10),
                "w_p50": round_tick(w_p50),
                "w_p90": round_tick(w_p90),
            }
        )
    return points


def estimate_fat_tail_band_scale(log_rets: np.ndarray, default_scale: float = 1.08) -> float:
    """
    基于近期收益率超额峰度估计无前视肥尾保形校准系数（默认 1.08，范围 1.04~1.24）。
    用于弥补期货夜盘跳空/肥尾分布导致的零样本 P10-P90 轻度欠覆盖（如 75% -> 80%）。
    """
    r = np.asarray(log_rets, dtype=np.float64)
    if len(r) < 30:
        return default_scale
    tail = r[-90:]
    std = float(np.std(tail))
    if std < 1e-8:
        return default_scale
    z = (tail - float(np.mean(tail))) / std
    excess_kurt = float(np.mean(z ** 4) - 3.0)
    # 峰度越高说明跳空越肥尾，适度放宽分位带（温和映射避免过度放宽）
    adj = 1.06 + max(0.0, min(6.0, excess_kurt)) * 0.025
    return round(max(1.04, min(1.24, adj)), 3)


def compute_asymmetry_ratios(last_price: float, p10: float, p90: float) -> Tuple[float, float]:
    """计算上行/下行非对称空间赔率比 (long_rr_space, short_rr_space)。"""
    up = max(last_price * 0.001, p90 - last_price)
    dn = max(last_price * 0.001, last_price - p10)
    return round(up / dn, 3), round(dn / up, 3)


def _ewma_fallback_ret_quantiles(
    target_ret: np.ndarray,
    horizon: int,
    atm_iv_pct: Optional[float] = None,
    bars_per_year: float = 252.0,
) -> np.ndarray:
    """EWMA 波动率统计回退引擎：当模型未启用或异常时提供已校准的 9 分位收益率分布。"""
    r = np.asarray(target_ret, dtype=np.float64)
    if len(r) < 5:
        sigma = 0.012
        mu = 0.0
    else:
        weights = np.exp(np.linspace(-2.5, 0.0, len(r)))
        weights /= weights.sum()
        mu = float(np.clip(np.sum(weights * r) * 0.25, -0.0025, 0.0025))
        ewma_var = float(np.sum(weights * (r - np.mean(r)) ** 2))
        sigma = max(0.0025, math.sqrt(max(ewma_var, 1e-8)))

    # 9 列模式下融合期权隐含波动率（35% 权重），增强前瞻波动适应性
    if atm_iv_pct is not None and 5.0 <= atm_iv_pct <= 120.0:
        iv_step = (atm_iv_pct / 100.0) / math.sqrt(max(bars_per_year, 1.0))
        sigma = 0.65 * sigma + 0.35 * iv_step

    zs = np.array([-1.2816, -0.8416, -0.5244, -0.2533, 0.0, 0.2533, 0.5244, 0.8416, 1.2816], dtype=np.float64)
    # 收益率按单步分布输出，后续统一做 √h 波动合成
    mat = np.zeros((horizon, 9), dtype=np.float64)
    for h in range(horizon):
        drift = mu * (0.92 ** h)
        mat[h, :] = drift + zs * sigma
    return mat


class TimesFM3RuForecaster:
    """TimesFM 3.0 推理单例封装（支持 CPU 线程约束、批量前向与平滑回退）。"""

    def __init__(
        self,
        checkpoint_path: str = "google/timesfm-3.0-pytorch",
        device: str = "cpu",
        enabled: bool = True,
        batch_size: int = 4,
    ) -> None:
        self.checkpoint_path = checkpoint_path
        self.device = device
        self.enabled = enabled
        self.batch_size = batch_size
        self._evaluator: Any = None
        self._engine_name: str = "stats-ewma-fallback"
        self._load_error: Optional[str] = None

    def ensure_loaded(self) -> bool:
        if not self.enabled:
            return False
        if self._evaluator is not None:
            return True
        if self._load_error is not None:
            return False
        try:
            import torch
            from timesfm3 import ModelConfig, TimesFM3Evaluator

            cpu_threads = min(4, max(2, os.cpu_count() or 2))
            torch.set_num_threads(cpu_threads)
            cfg = ModelConfig(
                checkpoint_path=self.checkpoint_path,
                per_core_batch_size=self.batch_size,
                device=self.device,
            )
            self._evaluator = TimesFM3Evaluator(cfg)
            self._engine_name = f"timesfm-3.0-pytorch ({self.checkpoint_path})"
            print(f"[TimesFM3] 模型加载成功: {self._engine_name} device={self.device} threads={cpu_threads}", flush=True)
            return True
        except Exception as exc:
            self._load_error = str(exc)
            self._engine_name = "stats-ewma-fallback"
            print(f"[TimesFM3 警告] 加载失败，将自动回退 EWMA 统计分位引擎: {exc}", flush=True)
            return False

    @property
    def engine_name(self) -> str:
        return self._engine_name

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    def predict_ret_quantiles_batch(
        self,
        contexts: List[np.ndarray],
        horizon: int,
        past_only_covariates: Optional[List[Optional[np.ndarray]]] = None,
        bars_per_year: float = 252.0,
        atm_ivs: Optional[List[Optional[float]]] = None,
    ) -> Tuple[List[np.ndarray], str]:
        """批量预测未来 horizon 步对数收益率 9 分位矩阵 List[(horizon, 9)]。"""
        if not contexts:
            return [], self._engine_name

        if self.ensure_loaded():
            try:
                import torch

                has_cov = past_only_covariates is not None and any(c is not None for c in past_only_covariates)
                with torch.inference_mode():
                    kwargs: Dict[str, Any] = {
                        "contexts": contexts,
                        "horizon": int(horizon),
                        "return_quantiles": True,
                        "use_symmetric_averaging": False,
                    }
                    if has_cov:
                        kwargs["past_only_covariates"] = past_only_covariates
                    outputs = list(self._evaluator.predict_batch(**kwargs))

                mats: List[np.ndarray] = []
                for out in outputs:
                    q = np.asarray(out.quantiles, dtype=np.float64)
                    if q.ndim == 3:
                        q = q[0]
                    mats.append(q[:horizon, :9])
                return mats, self._engine_name
            except Exception as exc:
                print(f"[TimesFM3 推理回退] 批量推理异常，切换 EWMA 统计分位: {exc}", flush=True)

        # EWMA 统计回退
        ivs = atm_ivs or [None] * len(contexts)
        mats = [
            _ewma_fallback_ret_quantiles(ctx, horizon, atm_iv_pct=iv, bars_per_year=bars_per_year)
            for ctx, iv in zip(contexts, ivs)
        ]
        return mats, "stats-ewma-fallback"

    def forecast_single(
        self,
        df_weighted: pd.DataFrame,
        last_dominant_price: float,
        timeframe: str,
        feature_mode: int = 9,
        horizon: int = 12,
        options_history: Optional[Sequence[Dict[str, Any]]] = None,
        latest_option: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """对单周期加权合约执行完整特征构造 -> TimesFM 3.0 推理 -> 主力价格映射。"""
        bars_per_year_map = {"15m": 252 * 23, "1H": 252 * 6, "4H": 252 * 1.5, "1D": 252.0}
        bpy = bars_per_year_map.get(timeframe, 252.0)

        feats = build_ru_features(
            df_weighted,
            feature_mode=feature_mode,
            options_history=options_history,
            latest_option=latest_option,
            max_context=256,
        )
        cov_list = [feats["past_only_covariates"]] if feats["past_only_covariates"] is not None else None
        atm_iv_cur = (
            float(latest_option["atm_iv"])
            if (latest_option and latest_option.get("available") and latest_option.get("atm_iv") is not None)
            else None
        )
        mats, engine_used = self.predict_ret_quantiles_batch(
            contexts=[feats["target"]],
            horizon=horizon,
            past_only_covariates=cov_list,
            bars_per_year=bpy,
            atm_ivs=[atm_iv_cur if feature_mode >= 9 else None],
        )

        last_w = float(df_weighted["close"].iloc[-1])
        last_d = float(last_dominant_price) if last_dominant_price > 0 else last_w
        band_scale = estimate_fat_tail_band_scale(feats["target"])
        points = _reconstruct_price_quantiles(last_w, last_d, mats[0], band_scale=band_scale)
        end_pt = points[-1]
        band_width_pct = round((end_pt["p90"] - end_pt["p10"]) / max(last_d, 1.0) * 100.0, 3)
        expected_ret_pct = round((end_pt["p50"] - last_d) / max(last_d, 1.0) * 100.0, 3)
        long_asym, short_asym = compute_asymmetry_ratios(last_d, end_pt["p10"], end_pt["p90"])

        return {
            "timeframe": timeframe,
            "feature_mode": int(feature_mode),
            "horizon": int(horizon),
            "model_engine": engine_used,
            "feature_names": feats["feature_names"],
            "context_len": feats["context_len"],
            "options_coverage_pct": feats["options_coverage_pct"],
            "band_scale": band_scale,
            "long_asymmetry": long_asym,
            "short_asymmetry": short_asym,
            "last_weighted_price": round_tick(last_w),
            "last_dominant_price": round_tick(last_d),
            "p10_end": end_pt["p10"],
            "p50_end": end_pt["p50"],
            "p90_end": end_pt["p90"],
            "band_width_pct": band_width_pct,
            "expected_ret_pct": expected_ret_pct,
            "forecast_points": points,
        }

    def close(self) -> None:
        self._evaluator = None
        gc.collect()
