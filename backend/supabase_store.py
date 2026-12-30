#!/usr/bin/env python3
"""
Supabase PostgREST 读写封装（严格隔离：仅写入 timesfm_ru_* 独立表，仅只读引用 ru_signals 做 Kronos 对比）
"""

from __future__ import annotations

import sys
from typing import Any, Dict, List, Optional

import requests


class SupabaseStore:
    def __init__(self, url: str, api_key: str) -> None:
        self.base_url = url.strip().rstrip("/")
        self.api_key = api_key.strip()

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self, prefer: str = "return=minimal") -> Dict[str, str]:
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
            "Prefer": prefer,
        }
        if not self.api_key.startswith("sb_"):
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def fetch_options_snapshots(self, granularity: str = "1D", limit: int = 120) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        url = f"{self.base_url}/rest/v1/timesfm_ru_options_snapshots"
        try:
            resp = requests.get(
                url,
                headers=self._headers("return=representation"),
                params={
                    "select": "*",
                    "granularity": f"eq.{granularity}",
                    "order": "snapshot_time.desc",
                    "limit": str(limit),
                },
                timeout=15,
            )
            if resp.status_code == 200 and isinstance(resp.json(), list):
                rows = resp.json()
                rows.reverse()  # 按时间正序返回
                return rows
        except Exception as exc:
            print(f"[Supabase 警告] 拉取期权历史快照失败: {exc}", file=sys.stderr, flush=True)
        return []

    def upsert_options_snapshots(self, rows: List[Dict[str, Any]], granularity: str = "1D") -> int:
        if not self.enabled or not rows:
            return 0
        url = f"{self.base_url}/rest/v1/timesfm_ru_options_snapshots"
        payload = []
        for r in rows:
            if not r.get("available"):
                continue
            payload.append(
                {
                    "snapshot_time": str(r["snapshot_time"]),
                    "granularity": granularity,
                    "contract": str(r["contract"]),
                    "source": str(r.get("source", "SHFE")),
                    "spot_price": float(r["spot_price"]),
                    "dte": int(r.get("dte") or 0),
                    "atm_iv": r.get("atm_iv"),
                    "iv_rank": r.get("iv_rank"),
                    "skew_25d": r.get("skew_25d"),
                    "iv_25d_put": r.get("iv_25d_put"),
                    "iv_25d_call": r.get("iv_25d_call"),
                    "pcr_oi": r.get("pcr_oi"),
                    "pcr_vol": r.get("pcr_vol"),
                    "call_wall": r.get("call_wall"),
                    "put_wall": r.get("put_wall"),
                    "max_pain": r.get("max_pain"),
                    "gamma_trigger": r.get("gamma_trigger"),
                    "regime": str(r.get("regime", "BALANCED")),
                    "raw_summary": r,
                }
            )
        if not payload:
            return 0
        resp = requests.post(
            url,
            headers=self._headers("resolution=merge-duplicates,return=minimal"),
            params={"on_conflict": "granularity,snapshot_time,contract"},
            json=payload,
            timeout=20,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"写入 timesfm_ru_options_snapshots 失败 ({resp.status_code}): {resp.text}")
        return len(payload)

    def upsert_forecast(self, record: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        url = f"{self.base_url}/rest/v1/timesfm_ru_forecasts"
        resp = requests.post(
            url,
            headers=self._headers("resolution=merge-duplicates,return=minimal"),
            params={"on_conflict": "timeframe,feature_mode,bar_time"},
            json=record,
            timeout=20,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"写入 timesfm_ru_forecasts 失败 ({resp.status_code}): {resp.text}")

    def upsert_backtest_run(self, record: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        url = f"{self.base_url}/rest/v1/timesfm_ru_backtest_runs"
        resp = requests.post(
            url,
            headers=self._headers("resolution=merge-duplicates,return=minimal"),
            params={"on_conflict": "run_tag"},
            json=record,
            timeout=20,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"写入 timesfm_ru_backtest_runs 失败 ({resp.status_code}): {resp.text}")

    def fetch_latest_kronos_signals(self, limit: int = 5) -> List[Dict[str, Any]]:
        """只读拉取 kronos-ru-suite 的 ru_signals 表做交叉对照，绝不写入或修改旧表。"""
        if not self.enabled:
            return []
        url = f"{self.base_url}/rest/v1/ru_signals"
        try:
            resp = requests.get(
                url,
                headers=self._headers("return=representation"),
                params={
                    "select": (
                        "id,created_at,bar_time,contract,timeframe,mode,direction,confidence,"
                        "last_price,kronos_bias,kronos_consensus,kronos_pred_close,"
                        "kronos_pred_high,kronos_pred_low,kronos_paths,r1,r2,s1,s2,stop_loss,tp1"
                    ),
                    "order": "created_at.desc,id.desc",
                    "limit": str(limit),
                },
                timeout=15,
            )
            if resp.status_code == 200 and isinstance(resp.json(), list):
                return resp.json()
        except Exception as exc:
            print(f"[Supabase 警告] 只读拉取 Kronos 对比信号失败（忽略继续）: {exc}", file=sys.stderr, flush=True)
        return []

    def upsert_arena_pair(self, record: Dict[str, Any]) -> bool:
        """写入双模型实盘对战记录（若表尚未建则安全降级，绝不中断主流程）。"""
        if not self.enabled:
            return False
        url = f"{self.base_url}/rest/v1/timesfm_vs_kronos_arena"
        try:
            resp = requests.post(
                url,
                headers=self._headers("resolution=merge-duplicates,return=minimal"),
                params={"on_conflict": "match_key"},
                json=record,
                timeout=15,
            )
            if resp.status_code in (200, 201, 204):
                return True
            print(f"[对战台账提示] 暂未写入 timesfm_vs_kronos_arena ({resp.status_code}): {resp.text[:160]}", flush=True)
        except Exception as exc:
            print(f"[对战台账警告] 写入异常（忽略继续）: {exc}", flush=True)
        return False

    def fetch_unsettled_arena(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        url = f"{self.base_url}/rest/v1/timesfm_vs_kronos_arena"
        try:
            resp = requests.get(
                url,
                headers=self._headers("return=representation"),
                params={"select": "*", "settled": "eq.false", "order": "created_at.asc", "limit": str(limit)},
                timeout=15,
            )
            if resp.status_code == 200 and isinstance(resp.json(), list):
                return resp.json()
        except Exception:
            pass
        return []

    def settle_arena_row(self, row_id: int, updates: Dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        url = f"{self.base_url}/rest/v1/timesfm_vs_kronos_arena"
        try:
            resp = requests.patch(
                url,
                headers=self._headers("return=minimal"),
                params={"id": f"eq.{row_id}"},
                json=updates,
                timeout=15,
            )
            return resp.status_code in (200, 204)
        except Exception:
            return False
