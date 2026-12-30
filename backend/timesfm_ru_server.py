#!/usr/bin/env python3
"""
TimesFM 3.0 × 上期所天然橡胶 (RU) FastAPI 推理服务端（兼容 v1.0 APK `/predict` 协议）

核心升级（相比 v1.0）：
1. 补齐真实 RU 期权链聚合（TqSdk 实时盘口 + SHFE 官方日报双源，Black-76 真实 ATM IV / 25D Skew / PCR_OI / PCR_Vol）
2. 接入真实 TimesFM 3.0 (google/timesfm-3.0-pytorch) 原生多变量 past_only_covariates 推理，失败自动回退 EWMA 分位引擎
3. 针对 ThinkPad T410 (8GB RAM / CPU-only) 增加同 K 线周期 TTL 缓存与单锁保护，避免并发 OOM 或重复推理
"""

from __future__ import annotations

import datetime
import gc
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from ru_options_chain import (
    SHANGHAI_TZ,
    build_mock_options_series,
    fetch_live_ru_options,
    round_tick,
)
from supabase_store import SupabaseStore
from timesfm_engine import TimesFM3RuForecaster, compute_right_side_indicators
from timesfm_worker import DOMINANT_SYMBOL, WEIGHTED_SYMBOL, _clean_tq_klines, generate_mock_market

load_dotenv(Path(__file__).resolve().parent / ".env")

app = FastAPI(title="TimesFM 3.0 RU 推理服务", version="2.0.0")

API_TOKEN = os.getenv("API_BEARER_TOKEN", "").strip()
TQ_USER = os.getenv("TQ_USER", "").strip()
TQ_PASS = os.getenv("TQ_PASS", "").strip()
STORE = SupabaseStore(os.getenv("SUPABASE_URL", ""), os.getenv("SUPABASE_SERVICE_KEY", ""))

FORECASTER = TimesFM3RuForecaster(
    checkpoint_path=os.getenv("TIMESFM_MODEL_ID", "google/timesfm-3.0-pytorch"),
    device=os.getenv("TIMESFM_DEVICE", "cpu"),
    enabled=os.getenv("TIMESFM_ENABLED", "true").lower() == "true",
    batch_size=2,
)

_INFER_LOCK = threading.Lock()
_CACHE: Dict[Tuple[str, str, int, int, int, int], Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL = {"15m": 180.0, "1H": 600.0, "4H": 1200.0, "日线": 1800.0, "1D": 1800.0}

TF_MAP = {
    "15m": ("15m", 900, 220),
    "1H": ("1H", 3600, 320),
    "4H": ("4H", 14400, 220),
    "日线": ("1D", 86400, 180),
    "1D": ("1D", 86400, 180),
}


class PredictRequest(BaseModel):
    contract: str = Field(default=WEIGHTED_SYMBOL, description="默认 KQ.i@SHFE.ru，支持具体主力如 SHFE.ru2705")
    timeframe: str = Field(default="日线", description="15m / 1H / 4H / 日线 / 1D")
    feature_mode: int = Field(default=9, ge=1, le=9)
    horizon: int = Field(default=12, ge=3, le=32)
    q_low: int = Field(default=10, ge=5, le=20)
    q_high: int = Field(default=90, ge=80, le=95)


def _fetch_single_tf_tqsdk(contract: str, dur_sec: int, length: int) -> Tuple[str, float, pd.DataFrame, Dict[str, Any]]:
    from tqsdk import TqApi, TqAuth

    symbol = contract if ("@" in contract or "." in contract) else f"SHFE.{contract.lower()}"
    hist_opt = STORE.fetch_options_snapshots("1D", limit=90) if STORE.enabled else []
    hist_ivs = [float(r["atm_iv"]) for r in hist_opt if r.get("atm_iv") is not None]

    api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
    try:
        dom_q = api.get_quote(DOMINANT_SYMBOL)
        kl = api.get_kline_serial(symbol, dur_sec, data_length=length)
        deadline = time.time() + 20.0
        while time.time() < deadline:
            api.wait_update(deadline=deadline)
            if (kl["datetime"] > 0).sum() >= min(80, length // 2) and bool(getattr(dom_q, "underlying_symbol", "")):
                break
        dom_contract = str(getattr(dom_q, "underlying_symbol", "") or "SHFE.ru2705")
        df = _clean_tq_klines(kl)
        last_px = float(df["close"].iloc[-1])
        dom_px = next(
            (
                float(v)
                for v in (
                    getattr(dom_q, "last_price", None),
                    getattr(dom_q, "settlement", None),
                    getattr(dom_q, "pre_close", None),
                )
                if v is not None and not np.isnan(v) and float(v) > 0
            ),
            last_px,
        )
        target_price = last_px if symbol != WEIGHTED_SYMBOL else dom_px
        live_opt = fetch_live_ru_options(dom_contract, target_price, api=api, historical_ivs=hist_ivs)
    finally:
        api.close()
        gc.collect()

    return dom_contract, round_tick(target_price), df, live_opt


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "model_engine": FORECASTER.engine_name,
        "tqsdk_configured": bool(TQ_USER and TQ_PASS),
        "supabase_configured": STORE.enabled,
    }


@app.post("/predict")
def predict(req: PredictRequest, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if API_TOKEN:
        expected = f"Bearer {API_TOKEN}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="Invalid bearer token")

    tf_norm, dur_sec, length = TF_MAP.get(req.timeframe, ("1D", 86400, 180))
    fm = 9 if req.feature_mode >= 9 else (5 if req.feature_mode >= 5 else 1)
    cache_key = (req.contract, tf_norm, fm, req.horizon, req.q_low, req.q_high)

    now_ts = time.time()
    cached = _CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _CACHE_TTL.get(tf_norm, 600.0):
        return cached[1]

    with _INFER_LOCK:
        cached = _CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < _CACHE_TTL.get(tf_norm, 600.0):
            return cached[1]

        opt_history: List[Dict[str, Any]] = STORE.fetch_options_snapshots("1D", limit=90) if STORE.enabled else []
        if TQ_USER and TQ_PASS:
            dom_contract, dom_price, df, live_opt = _fetch_single_tf_tqsdk(req.contract, dur_sec, length)
            source_tag = f"TqSdk({req.contract}) + {FORECASTER.engine_name}"
        else:
            dom_contract, dom_price, tf_dfs, mock_opts = generate_mock_market()
            df = tf_dfs.get(tf_norm, tf_dfs["1D"])
            opt_history = mock_opts
            live_opt = mock_opts[-1]
            source_tag = f"MockData + {FORECASTER.engine_name}"

        res = FORECASTER.forecast_single(
            df_weighted=df,
            last_dominant_price=dom_price,
            timeframe=tf_norm,
            feature_mode=fm,
            horizon=req.horizon,
            options_history=opt_history,
            latest_option=live_opt,
        )
        ind = compute_right_side_indicators(df)

        # 按请求的 q_low / q_high 挑选分位字段（兼容 v1.0 APK）
        ql_key = "p05" if req.q_low <= 5 else ("p20" if req.q_low >= 20 else "p10")
        qh_key = "p95" if req.q_high >= 95 else ("p80" if req.q_high <= 80 else "p90")

        last_w = float(df["close"].iloc[-1])
        dom_ratio = dom_price / max(last_w, 1.0)
        candles = []
        for _, row in df.tail(60).iterrows():
            ts = pd.to_datetime(row["timestamps"])
            candles.append(
                {
                    "ts": ts.strftime("%Y-%m-%d %H:%M"),
                    "label": ts.strftime("%m-%d %H:%M") if tf_norm in ("15m", "1H", "4H") else ts.strftime("%m-%d"),
                    "open": round_tick(float(row["open"]) * dom_ratio),
                    "high": round_tick(float(row["high"]) * dom_ratio),
                    "low": round_tick(float(row["low"]) * dom_ratio),
                    "close": round_tick(float(row["close"]) * dom_ratio),
                    "volume": int(round(float(row["volume"]))),
                    "oi": int(round(float(row["close_oi"]))),
                }
            )

        forecast_compat = [
            {
                "step": pt["step"],
                "p_low": pt[ql_key],
                "p50": pt["p50"],
                "p_high": pt[qh_key],
                "p10": pt["p10"],
                "p90": pt["p90"],
            }
            for pt in res["forecast_points"]
        ]

        payload = {
            "source": source_tag,
            "dominant_contract": dom_contract,
            "model_engine": res["model_engine"],
            "candles": candles,
            "forecast": forecast_compat,
            "options": {
                "available": bool(live_opt.get("available")),
                "source": live_opt.get("source", ""),
                "contract": live_opt.get("contract", dom_contract),
                "dte": live_opt.get("dte", 0),
                "atm_iv": live_opt.get("atm_iv"),
                "iv_rank": live_opt.get("iv_rank"),
                "skew_25d": live_opt.get("skew_25d"),
                "pcr_oi": live_opt.get("pcr_oi"),
                "pcr_vol": live_opt.get("pcr_vol"),
                "call_wall": live_opt.get("call_wall"),
                "put_wall": live_opt.get("put_wall"),
                "max_pain": live_opt.get("max_pain"),
                "regime": live_opt.get("regime", "BALANCED"),
            },
            "indicators": ind,
            "note": (
                f"{req.contract} -> 映射主力 {dom_contract} | {fm}列特征 | "
                f"期权覆盖 {res['options_coverage_pct']}% | 引擎 {res['model_engine']}"
            ),
        }
        _CACHE[cache_key] = (time.time(), payload)
        return payload
