package com.timesfm.ru;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * 双源网络客户端（原生 HttpURLConnection，零第三方依赖）：
 * 1. 默认通道：Supabase PostgREST 只读查询 timesfm_ru_forecasts / timesfm_ru_backtest_runs
 * 2. 可选通道：自托管 FastAPI POST /predict（完全兼容 v1.0 后端）
 */
public class CloudClient {

    private static String readResponse(HttpURLConnection conn) throws Exception {
        int code = conn.getResponseCode();
        InputStream stream = (code >= 200 && code < 300) ? conn.getInputStream() : conn.getErrorStream();
        StringBuilder sb = new StringBuilder();
        if (stream != null) {
            try (BufferedReader br = new BufferedReader(new InputStreamReader(stream, StandardCharsets.UTF_8))) {
                String line;
                while ((line = br.readLine()) != null) {
                    sb.append(line);
                }
            }
        }
        conn.disconnect();
        if (code < 200 || code >= 300) {
            throw new RuntimeException("HTTP " + code + ": " + sb.toString());
        }
        return sb.toString();
    }

    private static String supabaseGet(String baseUrl, String anonKey, String pathAndQuery) throws Exception {
        String cleanUrl = baseUrl.trim();
        while (cleanUrl.endsWith("/")) {
            cleanUrl = cleanUrl.substring(0, cleanUrl.length() - 1);
        }
        HttpURLConnection conn = (HttpURLConnection) new URL(cleanUrl + "/rest/v1/" + pathAndQuery).openConnection();
        conn.setRequestMethod("GET");
        conn.setConnectTimeout(10000);
        conn.setReadTimeout(15000);
        String key = anonKey.trim();
        conn.setRequestProperty("apikey", key);
        if (!key.startsWith("sb_")) {
            conn.setRequestProperty("Authorization", "Bearer " + key);
        }
        conn.setRequestProperty("Accept", "application/json");
        return readResponse(conn);
    }

    /** 拉取最近 18 条 TimesFM 预测（覆盖 1H/4H/1D × 1/5/9列 最新组合） */
    public static String fetchLatestForecasts(String baseUrl, String anonKey) throws Exception {
        return supabaseGet(baseUrl, anonKey, "timesfm_ru_forecasts?select=*&order=created_at.desc&limit=18");
    }

    /** 拉取最新一条同台滚动回测战报 */
    public static String fetchLatestBacktest(String baseUrl, String anonKey) {
        try {
            return supabaseGet(baseUrl, anonKey, "timesfm_ru_backtest_runs?select=*&order=created_at.desc&limit=1");
        } catch (Exception ignored) {
            return "[]";
        }
    }

    /** 拉取最近 30 条 TimesFM vs Kronos 实盘对战打分台账（表未创建时安全返回空数组） */
    public static String fetchArenaRecords(String baseUrl, String anonKey) {
        try {
            return supabaseGet(baseUrl, anonKey, "timesfm_vs_kronos_arena?select=*&order=created_at.desc&limit=30");
        } catch (Exception ignored) {
            return "[]";
        }
    }

    /** 可选：直连自托管 FastAPI POST /predict */
    public static String postPredictApi(
            String apiUrl, String bearerToken, String timeframe, int featureMode, int horizon, int qLow, int qHigh
    ) throws Exception {
        String endpoint = apiUrl.trim();
        if (!endpoint.endsWith("/predict")) {
            while (endpoint.endsWith("/")) endpoint = endpoint.substring(0, endpoint.length() - 1);
            endpoint = endpoint + "/predict";
        }
        HttpURLConnection conn = (HttpURLConnection) new URL(endpoint).openConnection();
        conn.setRequestMethod("POST");
        conn.setDoOutput(true);
        conn.setConnectTimeout(10000);
        conn.setReadTimeout(45000);
        conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8");
        if (bearerToken != null && !bearerToken.trim().isEmpty()) {
            conn.setRequestProperty("Authorization", "Bearer " + bearerToken.trim());
        }

        JSONObject body = new JSONObject();
        body.put("contract", "KQ.i@SHFE.ru");
        body.put("timeframe", timeframe);
        body.put("feature_mode", featureMode);
        body.put("horizon", horizon);
        body.put("q_low", qLow);
        body.put("q_high", qHigh);

        byte[] bytes = body.toString().getBytes(StandardCharsets.UTF_8);
        try (OutputStream os = conn.getOutputStream()) {
            os.write(bytes);
        }
        return readResponse(conn);
    }
}
