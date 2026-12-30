package com.timesfm.ru;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Random;

/**
 * TimesFM 3.0 × RU 独立对照客户端数据模型（零第三方依赖）
 */
public class TimesFMModel {

    public static class Candle {
        public String ts;
        public String label;
        public double open;
        public double high;
        public double low;
        public double close;
        public long volume;
        public long oi;
    }

    public static class ForecastPoint {
        public int step;
        public double p05;
        public double p10;
        public double p20;
        public double p50;
        public double p80;
        public double p90;
        public double p95;
    }

    public static class KronosPoint {
        public int step;
        public double close;
        public double high;
        public double low;
    }

    public static class BacktestMetric {
        public String strategy;
        public double picp = -1;
        public double pinaw = -1;
        public double dirAcc;
        public int trades;
        public double netPnl;
        public double maxDd;
        public double sharpe;
    }

    public static class BacktestRun {
        public String runTag = "";
        public String timeframe = "1D";
        public int horizon = 5;
        public String sampleStart = "";
        public String sampleEnd = "";
        public int nWindows = 0;
        public String conclusion = "";
        public List<BacktestMetric> metrics = new ArrayList<>();
    }

    public static class ArenaSummary {
        public int totalMatches;
        public int settledMatches;
        public int tfmBandHits;
        public int tfmDirHits;
        public int kronosBandHits;
        public int kronosDirHits;
        public int alignedSettled;
        public int alignedHits;
        public String latestMatchTime = "";
    }

    public static class ForecastRecord {
        public String barTime = "-";
        public String weightedSymbol = "KQ.i@SHFE.ru";
        public String dominantContract = "SHFE.ru2705";
        public String timeframe = "1H";
        public int featureMode = 9;
        public int horizon = 12;
        public String modelEngine = "offline-stats";
        public double lastWeightedPrice;
        public double lastDominantPrice;
        public double p10End;
        public double p50End;
        public double p90End;
        public double bandWidthPct;
        public double expectedRetPct;
        public int rightSideScore = 50;
        public double optionsCoveragePct;
        public String note = "";

        // 1/5/9 列横向对比终点
        public double m1P10, m1P50, m1P90;
        public double m5P10, m5P50, m5P90;
        public double m9P10, m9P50, m9P90;

        // 真实 RU 期权聚合指标
        public boolean optAvailable;
        public String optSource = "";
        public int optDte;
        public double optAtmIv;
        public double optIvRank = -1;
        public double optSkew25d;
        public double optPcrOi;
        public double optPcrVol;
        public double optCallWall;
        public double optPutWall;
        public double optMaxPain;
        public String optRegime = "BALANCED";

        // 右侧 5 因子量化指标
        public double dcHigh30, dcLow30, dcPercentile;
        public double rsi14 = 50, macdHist, atr14, stopDistAtr;
        public double volRatio = 1.0, oiChange;
        public String oiPriceState = "-";
        public double r1, r2, s1, s2;
        public double bandScale = 1.08;
        public double longAsymmetry = 1.0;
        public double shortAsymmetry = 1.0;

        // Kronos 交叉对照（只读）
        public boolean kronosAvailable;
        public String kronosBarTime = "";
        public String kronosDirection = "WAIT";
        public String kronosBias = "NEUTRAL";
        public String kronosConsensus = "";
        public double kronosPredClose;
        public boolean kronosInBand;
        public String kronosVerdict = "";
        public List<KronosPoint> kronosPaths = new ArrayList<>();

        public List<Candle> candles = new ArrayList<>();
        public List<ForecastPoint> forecastPoints = new ArrayList<>();
    }

    public static ForecastRecord fromSupabaseJson(JSONObject o) {
        ForecastRecord r = new ForecastRecord();
        r.barTime = o.optString("bar_time", "-");
        r.weightedSymbol = o.optString("weighted_symbol", "KQ.i@SHFE.ru");
        r.dominantContract = o.optString("dominant_contract", "SHFE.ru2705");
        r.timeframe = o.optString("timeframe", "1H");
        r.featureMode = o.optInt("feature_mode", 9);
        r.horizon = o.optInt("horizon", 12);
        r.modelEngine = o.optString("model_engine", "timesfm-3.0");
        r.lastWeightedPrice = o.optDouble("last_weighted_price", 0);
        r.lastDominantPrice = o.optDouble("last_dominant_price", 0);
        r.p10End = o.optDouble("p10_end", 0);
        r.p50End = o.optDouble("p50_end", 0);
        r.p90End = o.optDouble("p90_end", 0);
        r.bandWidthPct = o.optDouble("band_width_pct", 0);
        r.expectedRetPct = o.optDouble("expected_ret_pct", 0);
        r.rightSideScore = o.optInt("right_side_score", 50);
        r.optionsCoveragePct = o.optDouble("options_coverage_pct", 0);
        r.note = o.optString("note", "");

        JSONArray cArr = o.optJSONArray("recent_candles");
        if (cArr != null) {
            for (int i = 0; i < cArr.length(); i++) {
                JSONObject c = cArr.optJSONObject(i);
                if (c == null) continue;
                Candle cd = new Candle();
                cd.ts = c.optString("ts", "");
                cd.label = c.optString("label", "");
                cd.open = c.optDouble("open", 0);
                cd.high = c.optDouble("high", 0);
                cd.low = c.optDouble("low", 0);
                cd.close = c.optDouble("close", 0);
                cd.volume = c.optLong("volume", 0);
                cd.oi = c.optLong("oi", 0);
                r.candles.add(cd);
            }
        }

        JSONArray fArr = o.optJSONArray("forecast_points");
        if (fArr != null) {
            for (int i = 0; i < fArr.length(); i++) {
                JSONObject p = fArr.optJSONObject(i);
                if (p == null) continue;
                ForecastPoint fp = new ForecastPoint();
                fp.step = p.optInt("step", i + 1);
                fp.p50 = p.optDouble("p50", r.lastDominantPrice);
                fp.p10 = p.optDouble("p10", fp.p50);
                fp.p90 = p.optDouble("p90", fp.p50);
                fp.p20 = p.optDouble("p20", fp.p10 + (fp.p50 - fp.p10) * 0.35);
                fp.p80 = p.optDouble("p80", fp.p50 + (fp.p90 - fp.p50) * 0.65);
                fp.p05 = p.optDouble("p05", fp.p10 - (fp.p50 - fp.p10) * 0.28);
                fp.p95 = p.optDouble("p95", fp.p90 + (fp.p90 - fp.p50) * 0.28);
                r.forecastPoints.add(fp);
            }
        }

        JSONObject mc = o.optJSONObject("mode_comparison");
        if (mc != null) {
            JSONObject m1 = mc.optJSONObject("m1");
            if (m1 != null) {
                r.m1P10 = m1.optDouble("p10_end", 0);
                r.m1P50 = m1.optDouble("p50_end", 0);
                r.m1P90 = m1.optDouble("p90_end", 0);
            }
            JSONObject m5 = mc.optJSONObject("m5");
            if (m5 != null) {
                r.m5P10 = m5.optDouble("p10_end", 0);
                r.m5P50 = m5.optDouble("p50_end", 0);
                r.m5P90 = m5.optDouble("p90_end", 0);
            }
            JSONObject m9 = mc.optJSONObject("m9");
            if (m9 != null) {
                r.m9P10 = m9.optDouble("p10_end", 0);
                r.m9P50 = m9.optDouble("p50_end", 0);
                r.m9P90 = m9.optDouble("p90_end", 0);
            }
        }

        parseOptions(r, o.optJSONObject("options_snapshot"));
        parseIndicators(r, o.optJSONObject("indicators"));
        parseKronosCompare(r, o.optJSONObject("kronos_compare"));
        return r;
    }

    public static ForecastRecord fromFastApiJson(JSONObject o, String tf, int featureMode) {
        ForecastRecord r = new ForecastRecord();
        r.timeframe = tf;
        r.featureMode = featureMode;
        r.dominantContract = o.optString("dominant_contract", "SHFE.ru2705");
        r.modelEngine = o.optString("model_engine", o.optString("source", "FastAPI"));
        r.note = o.optString("note", "");

        JSONArray cArr = o.optJSONArray("candles");
        if (cArr != null) {
            for (int i = 0; i < cArr.length(); i++) {
                JSONObject c = cArr.optJSONObject(i);
                if (c == null) continue;
                Candle cd = new Candle();
                cd.ts = c.optString("ts", "");
                cd.label = c.optString("label", "");
                cd.open = c.optDouble("open", 0);
                cd.high = c.optDouble("high", 0);
                cd.low = c.optDouble("low", 0);
                cd.close = c.optDouble("close", 0);
                cd.volume = c.optLong("volume", 0);
                cd.oi = c.optLong("oi", 0);
                r.candles.add(cd);
            }
            if (!r.candles.isEmpty()) {
                Candle last = r.candles.get(r.candles.size() - 1);
                r.barTime = last.ts;
                r.lastDominantPrice = last.close;
                r.lastWeightedPrice = last.close;
            }
        }

        JSONArray fArr = o.optJSONArray("forecast");
        if (fArr != null) {
            for (int i = 0; i < fArr.length(); i++) {
                JSONObject p = fArr.optJSONObject(i);
                if (p == null) continue;
                ForecastPoint fp = new ForecastPoint();
                fp.step = p.optInt("step", i + 1);
                fp.p50 = p.optDouble("p50", r.lastDominantPrice);
                fp.p10 = p.optDouble("p10", p.optDouble("p_low", fp.p50));
                fp.p90 = p.optDouble("p90", p.optDouble("p_high", fp.p50));
                fp.p20 = fp.p10 + (fp.p50 - fp.p10) * 0.35;
                fp.p80 = fp.p50 + (fp.p90 - fp.p50) * 0.65;
                fp.p05 = fp.p10 - (fp.p50 - fp.p10) * 0.28;
                fp.p95 = fp.p90 + (fp.p90 - fp.p50) * 0.28;
                r.forecastPoints.add(fp);
            }
            if (!r.forecastPoints.isEmpty()) {
                ForecastPoint end = r.forecastPoints.get(r.forecastPoints.size() - 1);
                r.p10End = end.p10;
                r.p50End = end.p50;
                r.p90End = end.p90;
                if (r.lastDominantPrice > 0) {
                    r.bandWidthPct = (r.p90End - r.p10End) / r.lastDominantPrice * 100.0;
                    r.expectedRetPct = (r.p50End - r.lastDominantPrice) / r.lastDominantPrice * 100.0;
                }
            }
        }
        parseOptions(r, o.optJSONObject("options"));
        parseIndicators(r, o.optJSONObject("indicators"));
        return r;
    }

    private static void parseOptions(ForecastRecord r, JSONObject opt) {
        if (opt == null) return;
        r.optAvailable = opt.optBoolean("available", opt.has("atm_iv") && !opt.isNull("atm_iv"));
        r.optSource = opt.optString("source", "");
        r.optDte = opt.optInt("dte", 0);
        r.optAtmIv = opt.optDouble("atm_iv", 0);
        r.optIvRank = opt.isNull("iv_rank") ? -1 : opt.optDouble("iv_rank", -1);
        r.optSkew25d = opt.optDouble("skew_25d", 0);
        r.optPcrOi = opt.optDouble("pcr_oi", 0);
        r.optPcrVol = opt.optDouble("pcr_vol", 0);
        r.optCallWall = opt.optDouble("call_wall", 0);
        r.optPutWall = opt.optDouble("put_wall", 0);
        r.optMaxPain = opt.optDouble("max_pain", 0);
        r.optRegime = opt.optString("regime", "BALANCED");
    }

    private static void parseIndicators(ForecastRecord r, JSONObject ind) {
        if (ind == null) return;
        r.dcHigh30 = ind.optDouble("dc_high_30", 0);
        r.dcLow30 = ind.optDouble("dc_low_30", 0);
        r.dcPercentile = ind.optDouble("dc_percentile", 50);
        r.rsi14 = ind.optDouble("rsi_14", 50);
        r.macdHist = ind.optDouble("macd_hist", 0);
        r.atr14 = ind.optDouble("atr_14", 0);
        r.stopDistAtr = ind.optDouble("stop_dist_1_5_atr", r.atr14 * 1.5);
        r.volRatio = ind.optDouble("vol_ratio", 1.0);
        r.oiChange = ind.optDouble("oi_change", 0);
        r.oiPriceState = ind.optString("oi_price_state", "-");
        r.rightSideScore = ind.optInt("right_side_score", r.rightSideScore);
        r.r1 = ind.optDouble("r1", 0);
        r.r2 = ind.optDouble("r2", 0);
        r.s1 = ind.optDouble("s1", 0);
        r.s2 = ind.optDouble("s2", 0);
        r.bandScale = ind.optDouble("band_scale", 1.08);
        r.longAsymmetry = ind.optDouble("long_asymmetry", 1.0);
        r.shortAsymmetry = ind.optDouble("short_asymmetry", 1.0);
    }

    private static void parseKronosCompare(ForecastRecord r, JSONObject kc) {
        if (kc == null || !kc.optBoolean("available", false)) return;
        r.kronosAvailable = true;
        r.kronosBarTime = kc.optString("kronos_bar_time", "");
        r.kronosDirection = kc.optString("kronos_direction", "WAIT");
        r.kronosBias = kc.optString("kronos_bias", "NEUTRAL");
        r.kronosConsensus = kc.optString("kronos_consensus", "");
        r.kronosPredClose = kc.optDouble("kronos_pred_close", 0);
        r.kronosInBand = kc.optBoolean("kronos_in_timesfm_p10_p90", false);
        r.kronosVerdict = kc.optString("verdict", "");
        JSONArray kpArr = kc.optJSONArray("kronos_paths");
        if (kpArr != null) {
            for (int i = 0; i < kpArr.length(); i++) {
                JSONObject p = kpArr.optJSONObject(i);
                if (p == null) continue;
                KronosPoint kp = new KronosPoint();
                kp.step = p.optInt("step", i + 1);
                kp.close = p.optDouble("close", r.lastDominantPrice);
                kp.high = p.optDouble("high", kp.close);
                kp.low = p.optDouble("low", kp.close);
                r.kronosPaths.add(kp);
            }
        }
    }

    public static List<ForecastRecord> listFromSupabaseJson(String jsonStr) throws Exception {
        List<ForecastRecord> out = new ArrayList<>();
        JSONArray arr = new JSONArray(jsonStr);
        for (int i = 0; i < arr.length(); i++) {
            JSONObject obj = arr.optJSONObject(i);
            if (obj != null) out.add(fromSupabaseJson(obj));
        }
        return out;
    }

    public static BacktestRun backtestFromSupabaseJson(String jsonStr) {
        if (jsonStr == null || jsonStr.trim().isEmpty()) return null;
        try {
            JSONArray arr = new JSONArray(jsonStr);
            if (arr.length() == 0) return null;
            JSONObject o = arr.getJSONObject(0);
            BacktestRun run = new BacktestRun();
            run.runTag = o.optString("run_tag", "");
            run.timeframe = o.optString("timeframe", "1D");
            run.horizon = o.optInt("horizon", 5);
            run.sampleStart = o.optString("sample_start", "");
            run.sampleEnd = o.optString("sample_end", "");
            run.nWindows = o.optInt("n_windows", 0);
            run.conclusion = o.optString("conclusion", "");
            JSONArray mArr = o.optJSONArray("metrics");
            if (mArr != null) {
                for (int i = 0; i < mArr.length(); i++) {
                    JSONObject m = mArr.optJSONObject(i);
                    if (m == null) continue;
                    BacktestMetric bm = new BacktestMetric();
                    bm.strategy = m.optString("strategy", "");
                    bm.picp = m.isNull("picp_p10_p90_pct") ? -1 : m.optDouble("picp_p10_p90_pct", -1);
                    bm.pinaw = m.isNull("pinaw_pct") ? -1 : m.optDouble("pinaw_pct", -1);
                    bm.dirAcc = m.optDouble("dir_accuracy_pct", 0);
                    bm.trades = m.optInt("trades", 0);
                    bm.netPnl = m.optDouble("net_pnl_cny", 0);
                    bm.maxDd = m.optDouble("max_drawdown_cny", 0);
                    bm.sharpe = m.optDouble("sharpe", 0);
                    run.metrics.add(bm);
                }
            }
            return run;
        } catch (Exception ignored) {
            return null;
        }
    }

    public static ArenaSummary arenaFromSupabaseJson(String jsonStr) {
        ArenaSummary s = new ArenaSummary();
        if (jsonStr == null || jsonStr.trim().isEmpty()) return s;
        try {
            JSONArray arr = new JSONArray(jsonStr);
            s.totalMatches = arr.length();
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.optJSONObject(i);
                if (o == null) continue;
                if (i == 0) s.latestMatchTime = o.optString("bar_time", "");
                if (!o.optBoolean("settled", false)) continue;
                s.settledMatches++;
                if (o.optBoolean("tfm_band_hit", false)) s.tfmBandHits++;
                if (o.optBoolean("tfm_dir_hit", false)) s.tfmDirHits++;
                if (o.optBoolean("kronos_band_hit", false)) s.kronosBandHits++;
                if (o.optBoolean("kronos_dir_hit", false)) s.kronosDirHits++;
                if (o.optBoolean("bias_aligned", false)) {
                    s.alignedSettled++;
                    if (o.optBoolean("kronos_dir_hit", false)) s.alignedHits++;
                }
            }
        } catch (Exception ignored) {
        }
        return s;
    }

    /**
     * 开箱离线统计分位兜底引擎：首次打开未连云端或离线时提供立即可读的 RU 演示扇形图，永不白屏。
     */
    public static ForecastRecord buildOfflineFallback(String timeframe, int featureMode) {
        ForecastRecord r = new ForecastRecord();
        r.barTime = "离线演示";
        r.timeframe = timeframe;
        r.featureMode = featureMode;
        r.horizon = "1D".equals(timeframe) ? 10 : 12;
        r.modelEngine = "offline-ewma-demo";
        r.dominantContract = "SHFE.ru2705";

        Random rng = new Random(timeframe.hashCode() + featureMode * 31L);
        double px = 19650.0;
        double sigma = "1D".equals(timeframe) ? 140.0 : ("4H".equals(timeframe) ? 75.0 : 40.0);
        for (int i = 0; i < 42; i++) {
            double open = px;
            double close = Math.round((open + rng.nextGaussian() * sigma + 6.0) / 5.0) * 5.0;
            double high = Math.max(open, close) + Math.round(Math.abs(rng.nextGaussian() * sigma * 0.5) / 5.0) * 5.0;
            double low = Math.min(open, close) - Math.round(Math.abs(rng.nextGaussian() * sigma * 0.5) / 5.0) * 5.0;
            Candle c = new Candle();
            c.ts = "T-" + (42 - i);
            c.label = "T-" + (42 - i);
            c.open = open;
            c.high = high;
            c.low = low;
            c.close = close;
            c.volume = 18000 + rng.nextInt(12000);
            c.oi = 210000 + i * 120;
            r.candles.add(c);
            px = close;
        }

        r.lastWeightedPrice = px;
        r.lastDominantPrice = px;
        for (int h = 1; h <= r.horizon; h++) {
            double half90 = 1.2816 * sigma * Math.sqrt(h);
            double half80 = 0.8416 * sigma * Math.sqrt(h);
            double half95 = 1.6449 * sigma * Math.sqrt(h);
            double mid = Math.round((px + h * 12.0) / 5.0) * 5.0;
            ForecastPoint fp = new ForecastPoint();
            fp.step = h;
            fp.p50 = mid;
            fp.p10 = Math.round((mid - half90) / 5.0) * 5.0;
            fp.p90 = Math.round((mid + half90) / 5.0) * 5.0;
            fp.p20 = Math.round((mid - half80) / 5.0) * 5.0;
            fp.p80 = Math.round((mid + half80) / 5.0) * 5.0;
            fp.p05 = Math.round((mid - half95) / 5.0) * 5.0;
            fp.p95 = Math.round((mid + half95) / 5.0) * 5.0;
            r.forecastPoints.add(fp);
        }
        ForecastPoint end = r.forecastPoints.get(r.forecastPoints.size() - 1);
        r.p10End = end.p10;
        r.p50End = end.p50;
        r.p90End = end.p90;
        r.bandWidthPct = (r.p90End - r.p10End) / px * 100.0;
        r.expectedRetPct = (r.p50End - px) / px * 100.0;
        r.rightSideScore = 58;
        r.atr14 = Math.round(sigma * 1.15 / 5.0) * 5.0;
        r.stopDistAtr = Math.round(r.atr14 * 1.5 / 5.0) * 5.0;
        r.r1 = px + 250;
        r.r2 = px + 500;
        r.s1 = px - 250;
        r.s2 = px - 500;
        r.note = "当前为离线演示模式，点击右上角「设置」填入 Supabase URL 与 Anon Key 即可同步云端 TimesFM 3.0 真实数据。";
        return r;
    }
}
