package com.timesfm.ru;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * TimesFM 3.0 × RU 天然橡胶独立对照客户端（红米 K70 HyperOS 原生轻量版 v2.0）
 * - 默认直连 Supabase 独立隔离表（timesfm_ru_forecasts + timesfm_ru_backtest_runs）
 * - 可选切换自托管 FastAPI `/predict` 后端（兼容 v1.0 协议）
 * - 同屏叠加 Kronos 对照轨迹、真实 RU 期权链聚合指标与同台滚动回测战绩
 */
public class MainActivity extends Activity {
    private static final String PREFS = "timesfm_ru_prefs";
    private static final String KEY_SB_URL = "supabase_url";
    private static final String KEY_SB_ANON = "supabase_anon";
    private static final String KEY_API_URL = "fastapi_url";
    private static final String KEY_API_TOKEN = "fastapi_token";
    private static final String KEY_CACHE_FORECASTS = "cache_forecasts_json";
    private static final String KEY_CACHE_BACKTEST = "cache_backtest_json";
    private static final String KEY_CACHE_ARENA = "cache_arena_json";

    private static final int BG_DARK = Color.parseColor("#0A0E17");
    private static final int CARD_BG = Color.parseColor("#131B2A");
    private static final int CARD_BORDER = Color.parseColor("#1F2A3E");
    private static final int TEXT_MAIN = Color.parseColor("#F8FAFC");
    private static final int TEXT_SUB = Color.parseColor("#94A3B8");
    private static final int ACCENT = Color.parseColor("#38BDF8");
    private static final int RED_UP = Color.parseColor("#EF4444");
    private static final int GREEN_DN = Color.parseColor("#10B981");
    private static final int GOLD = Color.parseColor("#FACC15");
    private static final int PURPLE = Color.parseColor("#C084FC");

    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private List<TimesFMModel.ForecastRecord> allRecords = new ArrayList<>();
    private TimesFMModel.BacktestRun latestBacktest = null;
    private TimesFMModel.ArenaSummary arenaSummary = new TimesFMModel.ArenaSummary();
    private TimesFMModel.ForecastRecord activeRecord = null;

    private String selectedTf = "1H";
    private int selectedMode = 9;
    private int selectedBand = TimesFMChartView.BAND_10_90;
    private boolean ovDonchian = true, ovEma = true, ovBand = true, ovKronos = true;

    private TextView statusText, contractText, engineBadge, priceText, bandSummaryText;
    private TimesFMChartView chartView;
    private TextView kronosVerdictText, modeCmpText, arenaScoreText;
    private TextView optIvVal, optSkewVal, optPcrVal, optWallVal, optRegimeText;
    private TextView indScoreVal, indDcVal, indRsiVal, indAtrVal, indOiVal, indLevelsText;
    private LinearLayout backtestCard, backtestRows;
    private TextView backtestConclusionText, noteText;

    private final List<Button> tfButtons = new ArrayList<>();
    private final List<Button> modeButtons = new ArrayList<>();
    private final List<Button> bandButtons = new ArrayList<>();

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        buildUi();
        loadCacheOrOffline();
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        executor.shutdownNow();
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private GradientDrawable box(int bg, int stroke, int radiusDp) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(bg);
        d.setCornerRadius(dp(radiusDp));
        if (stroke != 0) d.setStroke(dp(1), stroke);
        return d;
    }

    private void buildUi() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(BG_DARK);
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            v.setPadding(0, insets.getSystemWindowInsetTop(), 0, insets.getSystemWindowInsetBottom());
            return insets;
        });

        // 顶部标题栏
        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        topBar.setPadding(dp(14), dp(10), dp(14), dp(8));

        LinearLayout titleCol = new LinearLayout(this);
        titleCol.setOrientation(LinearLayout.VERTICAL);
        titleCol.setLayoutParams(new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView title = new TextView(this);
        title.setText("TimesFM 3.0 × RU 波动校验");
        title.setTextColor(TEXT_MAIN);
        title.setTextSize(17f);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        titleCol.addView(title);

        statusText = new TextView(this);
        statusText.setText("离线统计分位引擎就绪");
        statusText.setTextColor(TEXT_SUB);
        statusText.setTextSize(11f);
        titleCol.addView(statusText);
        topBar.addView(titleCol);

        Button btnSync = smallBtn("刷新", ACCENT);
        btnSync.setOnClickListener(v -> syncFromCloud());
        topBar.addView(btnSync);

        View sp = new View(this);
        sp.setLayoutParams(new LinearLayout.LayoutParams(dp(8), dp(1)));
        topBar.addView(sp);

        Button btnSet = smallBtn("设置", Color.parseColor("#475569"));
        btnSet.setOnClickListener(v -> showSettingsDialog());
        topBar.addView(btnSet);
        root.addView(topBar);

        ScrollView scroll = new ScrollView(this);
        scroll.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(12), dp(2), dp(12), dp(24));

        // 1. 控制台：周期 + 特征模式 + 分位带 + 叠加开关
        LinearLayout ctrlCard = makeCard();
        LinearLayout rowTf = new LinearLayout(this);
        rowTf.setOrientation(LinearLayout.HORIZONTAL);
        for (String tf : new String[]{"1H", "4H", "1D"}) {
            Button b = chipBtn(tf, tf.equals(selectedTf));
            b.setOnClickListener(v -> {
                selectedTf = tf;
                refreshChipStates();
                selectAndRender();
            });
            tfButtons.add(b);
            rowTf.addView(b);
        }
        View gap1 = new View(this);
        gap1.setLayoutParams(new LinearLayout.LayoutParams(dp(10), dp(1)));
        rowTf.addView(gap1);
        for (int fm : new int[]{1, 5, 9}) {
            Button b = chipBtn(fm + "列", fm == selectedMode);
            b.setOnClickListener(v -> {
                selectedMode = fm;
                refreshChipStates();
                selectAndRender();
            });
            modeButtons.add(b);
            rowTf.addView(b);
        }
        ctrlCard.addView(rowTf);

        LinearLayout rowBand = new LinearLayout(this);
        rowBand.setOrientation(LinearLayout.HORIZONTAL);
        rowBand.setPadding(0, dp(8), 0, 0);
        String[] bandLabels = {"P20-80", "P10-90", "P05-95"};
        for (int i = 0; i < bandLabels.length; i++) {
            final int idx = i;
            Button b = chipBtn(bandLabels[i], idx == selectedBand);
            b.setOnClickListener(v -> {
                selectedBand = idx;
                refreshChipStates();
                chartView.setBandMode(selectedBand);
            });
            bandButtons.add(b);
            rowBand.addView(b);
        }
        ctrlCard.addView(rowBand);

        LinearLayout rowOv = new LinearLayout(this);
        rowOv.setOrientation(LinearLayout.HORIZONTAL);
        rowOv.setPadding(0, dp(8), 0, 0);
        rowOv.addView(toggleChip("唐奇安30", ovDonchian, on -> { ovDonchian = on; applyOverlays(); }));
        rowOv.addView(toggleChip("EMA", ovEma, on -> { ovEma = on; applyOverlays(); }));
        rowOv.addView(toggleChip("分位带", ovBand, on -> { ovBand = on; applyOverlays(); }));
        rowOv.addView(toggleChip("Kronos线", ovKronos, on -> { ovKronos = on; applyOverlays(); }));
        ctrlCard.addView(rowOv);
        content.addView(ctrlCard);

        // 2. 主图表卡
        LinearLayout chartCard = makeCard();
        LinearLayout cHead = new LinearLayout(this);
        cHead.setOrientation(LinearLayout.HORIZONTAL);
        cHead.setGravity(Gravity.CENTER_VERTICAL);
        contractText = new TextView(this);
        contractText.setText("KQ.i@SHFE.ru → SHFE.ru2705");
        contractText.setTextColor(TEXT_MAIN);
        contractText.setTextSize(14f);
        contractText.setTypeface(Typeface.DEFAULT_BOLD);
        contractText.setLayoutParams(new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        cHead.addView(contractText);

        engineBadge = new TextView(this);
        engineBadge.setText("offline");
        engineBadge.setTextColor(Color.WHITE);
        engineBadge.setTextSize(10.5f);
        engineBadge.setPadding(dp(8), dp(3), dp(8), dp(3));
        engineBadge.setBackground(box(Color.parseColor("#1E3A8A"), 0, 6));
        cHead.addView(engineBadge);
        chartCard.addView(cHead);

        LinearLayout pRow = new LinearLayout(this);
        pRow.setOrientation(LinearLayout.HORIZONTAL);
        pRow.setGravity(Gravity.CENTER_VERTICAL);
        pRow.setPadding(0, dp(6), 0, dp(4));
        priceText = new TextView(this);
        priceText.setText("--");
        priceText.setTextColor(TEXT_MAIN);
        priceText.setTextSize(26f);
        priceText.setTypeface(Typeface.DEFAULT_BOLD);
        priceText.setPadding(0, 0, dp(12), 0);
        pRow.addView(priceText);

        bandSummaryText = new TextView(this);
        bandSummaryText.setText("P10 -- | P50 -- | P90 --");
        bandSummaryText.setTextColor(ACCENT);
        bandSummaryText.setTextSize(12f);
        pRow.addView(bandSummaryText);
        chartCard.addView(pRow);

        chartView = new TimesFMChartView(this);
        chartView.setLayoutParams(new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(240)));
        chartCard.addView(chartView);
        content.addView(chartCard);

        // 3. TimesFM vs Kronos 交叉校验 + 1/5/9 列横向对比卡
        LinearLayout cmpCard = makeCard();
        cmpCard.addView(sectionTitle("TimesFM vs Kronos 交叉校验 & 特征列对比"));
        kronosVerdictText = new TextView(this);
        kronosVerdictText.setText("等待同步云端 Kronos 对照数据...");
        kronosVerdictText.setTextColor(GOLD);
        kronosVerdictText.setTextSize(12.5f);
        kronosVerdictText.setLineSpacing(dp(3), 1f);
        kronosVerdictText.setPadding(dp(10), dp(7), dp(10), dp(7));
        kronosVerdictText.setBackground(box(Color.parseColor("#1D1A0E"), Color.parseColor("#854D0E"), 8));
        cmpCard.addView(kronosVerdictText);

        modeCmpText = new TextView(this);
        modeCmpText.setText("1列 / 5列 / 9列横向对比：--");
        modeCmpText.setTextColor(TEXT_SUB);
        modeCmpText.setTextSize(12f);
        modeCmpText.setLineSpacing(dp(3), 1f);
        modeCmpText.setPadding(0, dp(8), 0, 0);
        cmpCard.addView(modeCmpText);

        arenaScoreText = new TextView(this);
        arenaScoreText.setText("实盘对战打分板：累计 0 场（执行 migrate_v2_1_arena.sql 后自动记录与结算）");
        arenaScoreText.setTextColor(Color.parseColor("#CBD5E1"));
        arenaScoreText.setTextSize(11.5f);
        arenaScoreText.setLineSpacing(dp(3), 1f);
        arenaScoreText.setPadding(dp(8), dp(6), dp(8), dp(6));
        arenaScoreText.setBackground(box(Color.parseColor("#0F172A"), CARD_BORDER, 7));
        LinearLayout.LayoutParams arLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        arLp.topMargin = dp(8);
        arenaScoreText.setLayoutParams(arLp);
        cmpCard.addView(arenaScoreText);
        content.addView(cmpCard);

        // 4. RU 真实期权聚合卡
        LinearLayout optCard = makeCard();
        optCard.addView(sectionTitle("RU 真实期权链聚合（Black-76 · 9列特征源）"));
        LinearLayout optRow1 = makeRow();
        optIvVal = addCell(optRow1, "ATM IV / Rank", "--");
        optSkewVal = addCell(optRow1, "25D Skew", "--");
        optCard.addView(optRow1);

        LinearLayout optRow2 = makeRow();
        optRow2.setPadding(0, dp(8), 0, 0);
        optPcrVal = addCell(optRow2, "PCR(OI) / PCR(Vol)", "--");
        optWallVal = addCell(optRow2, "Call / Put / MP", "--");
        optCard.addView(optRow2);

        optRegimeText = new TextView(this);
        optRegimeText.setText("状态：--");
        optRegimeText.setTextColor(PURPLE);
        optRegimeText.setTextSize(12f);
        optRegimeText.setPadding(0, dp(6), 0, 0);
        optCard.addView(optRegimeText);
        content.addView(optCard);

        // 5. 右侧 5 因子量化卡
        LinearLayout indCard = makeCard();
        indCard.addView(sectionTitle("右侧 5 因子确认 & 关键位"));
        LinearLayout r1 = makeRow();
        indScoreVal = addCell(r1, "右侧评分", "--");
        indDcVal = addCell(r1, "唐奇安(30)分位", "--");
        indRsiVal = addCell(r1, "RSI14 / MACD", "--");
        indCard.addView(r1);

        LinearLayout r2 = makeRow();
        r2.setPadding(0, dp(8), 0, 0);
        indAtrVal = addCell(r2, "ATR14 / 1.5xSL", "--");
        indOiVal = addCell(r2, "量比 / ΔOI状态", "--");
        indCard.addView(r2);

        indLevelsText = new TextView(this);
        indLevelsText.setText("关键位：R2 -- / R1 -- | S1 -- / S2 --");
        indLevelsText.setTextColor(TEXT_SUB);
        indLevelsText.setTextSize(12f);
        indLevelsText.setPadding(0, dp(8), 0, 0);
        indCard.addView(indLevelsText);
        content.addView(indCard);

        // 6. 同台回测战绩卡
        backtestCard = makeCard();
        backtestCard.addView(sectionTitle("云端同台回测战绩（PICP 覆盖率 & 扣费收益）"));
        backtestRows = new LinearLayout(this);
        backtestRows.setOrientation(LinearLayout.VERTICAL);
        backtestCard.addView(backtestRows);
        backtestConclusionText = new TextView(this);
        backtestConclusionText.setText("尚未运行云端同台回测（在 GitHub Actions 触发 timesfm-ru-backtest 后自动显示）。");
        backtestConclusionText.setTextColor(TEXT_SUB);
        backtestConclusionText.setTextSize(12f);
        backtestConclusionText.setLineSpacing(dp(3), 1f);
        backtestCard.addView(backtestConclusionText);
        content.addView(backtestCard);

        noteText = new TextView(this);
        noteText.setTextColor(TEXT_SUB);
        noteText.setTextSize(11.5f);
        noteText.setPadding(dp(4), dp(2), dp(4), dp(8));
        content.addView(noteText);

        scroll.addView(content);
        root.addView(scroll);
        setContentView(root);
    }

    private interface ToggleCb { void onChange(boolean on); }

    private Button toggleChip(String label, boolean initOn, ToggleCb cb) {
        final boolean[] state = {initOn};
        Button b = chipBtn(label, initOn);
        b.setOnClickListener(v -> {
            state[0] = !state[0];
            styleChip(b, state[0]);
            cb.onChange(state[0]);
        });
        return b;
    }

    private void applyOverlays() {
        chartView.setOverlays(ovDonchian, ovEma, ovBand, ovKronos);
    }

    private void refreshChipStates() {
        String[] tfs = {"1H", "4H", "1D"};
        for (int i = 0; i < tfButtons.size(); i++) styleChip(tfButtons.get(i), tfs[i].equals(selectedTf));
        int[] fms = {1, 5, 9};
        for (int i = 0; i < modeButtons.size(); i++) styleChip(modeButtons.get(i), fms[i] == selectedMode);
        for (int i = 0; i < bandButtons.size(); i++) styleChip(bandButtons.get(i), i == selectedBand);
    }

    private void styleChip(Button b, boolean active) {
        b.setBackground(box(active ? Color.parseColor("#0284C7") : Color.parseColor("#1E293B"),
                active ? ACCENT : CARD_BORDER, 7));
        b.setTextColor(active ? Color.WHITE : TEXT_SUB);
    }

    private Button chipBtn(String text, boolean active) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextSize(11.5f);
        b.setAllCaps(false);
        b.setMinHeight(0);
        b.setMinimumHeight(0);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(10), dp(5), dp(10), dp(5));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.rightMargin = dp(6);
        b.setLayoutParams(lp);
        styleChip(b, active);
        return b;
    }

    private Button smallBtn(String text, int bg) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextColor(Color.WHITE);
        b.setTextSize(12f);
        b.setAllCaps(false);
        b.setMinHeight(0);
        b.setMinimumHeight(0);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(11), dp(6), dp(11), dp(6));
        b.setBackground(box(bg, 0, 8));
        return b;
    }

    private LinearLayout makeCard() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(box(CARD_BG, CARD_BORDER, 12));
        card.setPadding(dp(12), dp(10), dp(12), dp(10));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = dp(10);
        card.setLayoutParams(lp);
        return card;
    }

    private TextView sectionTitle(String text) {
        TextView tv = new TextView(this);
        tv.setText(text);
        tv.setTextColor(TEXT_MAIN);
        tv.setTextSize(13.5f);
        tv.setTypeface(Typeface.DEFAULT_BOLD);
        tv.setPadding(0, 0, 0, dp(8));
        return tv;
    }

    private LinearLayout makeRow() {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        return row;
    }

    private TextView addCell(LinearLayout row, String label, String val) {
        LinearLayout cell = new LinearLayout(this);
        cell.setOrientation(LinearLayout.VERTICAL);
        cell.setLayoutParams(new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView l = new TextView(this);
        l.setText(label);
        l.setTextColor(TEXT_SUB);
        l.setTextSize(10.5f);
        cell.addView(l);

        TextView v = new TextView(this);
        v.setText(val);
        v.setTextColor(TEXT_MAIN);
        v.setTextSize(12.5f);
        v.setTypeface(Typeface.DEFAULT_BOLD);
        v.setPadding(0, dp(2), 0, 0);
        cell.addView(v);
        row.addView(cell);
        return v;
    }

    private void loadCacheOrOffline() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        String cFore = sp.getString(KEY_CACHE_FORECASTS, "");
        String cBt = sp.getString(KEY_CACHE_BACKTEST, "");
        String cArena = sp.getString(KEY_CACHE_ARENA, "");
        if (!cFore.isEmpty()) {
            try {
                allRecords = TimesFMModel.listFromSupabaseJson(cFore);
                latestBacktest = TimesFMModel.backtestFromSupabaseJson(cBt);
                arenaSummary = TimesFMModel.arenaFromSupabaseJson(cArena);
                selectAndRender();
                renderBacktest();
                renderArena();
            } catch (Exception ignored) {
            }
        }
        if (allRecords.isEmpty()) {
            renderRecord(TimesFMModel.buildOfflineFallback(selectedTf, selectedMode));
        }

        String sbUrl = sp.getString(KEY_SB_URL, "");
        String sbAnon = sp.getString(KEY_SB_ANON, "");
        String apiUrl = sp.getString(KEY_API_URL, "");
        if ((!sbUrl.isEmpty() && !sbAnon.isEmpty()) || !apiUrl.isEmpty()) {
            syncFromCloud();
        }
    }

    private void syncFromCloud() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        String sbUrl = sp.getString(KEY_SB_URL, "").trim();
        String sbAnon = sp.getString(KEY_SB_ANON, "").trim();
        String apiUrl = sp.getString(KEY_API_URL, "").trim();
        String apiTok = sp.getString(KEY_API_TOKEN, "").trim();

        if ((sbUrl.isEmpty() || sbAnon.isEmpty()) && apiUrl.isEmpty()) {
            showSettingsDialog();
            return;
        }

        statusText.setText("同步云端 TimesFM 3.0 数据中...");
        executor.execute(() -> {
            try {
                if (!sbUrl.isEmpty() && !sbAnon.isEmpty()) {
                    String fJson = CloudClient.fetchLatestForecasts(sbUrl, sbAnon);
                    String bJson = CloudClient.fetchLatestBacktest(sbUrl, sbAnon);
                    String aJson = CloudClient.fetchArenaRecords(sbUrl, sbAnon);
                    List<TimesFMModel.ForecastRecord> list = TimesFMModel.listFromSupabaseJson(fJson);
                    TimesFMModel.BacktestRun bt = TimesFMModel.backtestFromSupabaseJson(bJson);
                    TimesFMModel.ArenaSummary ar = TimesFMModel.arenaFromSupabaseJson(aJson);
                    sp.edit()
                            .putString(KEY_CACHE_FORECASTS, fJson)
                            .putString(KEY_CACHE_BACKTEST, bJson)
                            .putString(KEY_CACHE_ARENA, aJson)
                            .apply();
                    mainHandler.post(() -> {
                        allRecords = list;
                        latestBacktest = bt;
                        arenaSummary = ar;
                        selectAndRender();
                        renderBacktest();
                        renderArena();
                        statusText.setText("Supabase 已同步 · " + list.size() + " 条分位记录");
                    });
                } else {
                    int h = "1D".equals(selectedTf) ? 10 : 12;
                    String resp = CloudClient.postPredictApi(apiUrl, apiTok, selectedTf, selectedMode, h, 10, 90);
                    TimesFMModel.ForecastRecord rec = TimesFMModel.fromFastApiJson(new JSONObject(resp), selectedTf, selectedMode);
                    mainHandler.post(() -> {
                        renderRecord(rec);
                        statusText.setText("FastAPI /predict 已刷新 · " + rec.barTime);
                    });
                }
            } catch (Exception e) {
                mainHandler.post(() -> {
                    statusText.setText("云端拉取失败，已保留离线回退");
                    Toast.makeText(MainActivity.this, "拉取失败: " + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            }
        });
    }

    private void selectAndRender() {
        for (TimesFMModel.ForecastRecord r : allRecords) {
            if (selectedTf.equals(r.timeframe) && selectedMode == r.featureMode) {
                renderRecord(r);
                return;
            }
        }
        // 若所选模式暂缺，回退同周期任意记录，否则离线兜底
        for (TimesFMModel.ForecastRecord r : allRecords) {
            if (selectedTf.equals(r.timeframe)) {
                renderRecord(r);
                return;
            }
        }
        renderRecord(TimesFMModel.buildOfflineFallback(selectedTf, selectedMode));
    }

    private void renderRecord(TimesFMModel.ForecastRecord r) {
        activeRecord = r;
        contractText.setText(r.weightedSymbol + " → " + r.dominantContract + " · " + r.barTime);
        engineBadge.setText(r.modelEngine.contains("timesfm-3.0") ? "TimesFM 3.0" : r.modelEngine);
        priceText.setText(fmtInt(r.lastDominantPrice));
        bandSummaryText.setText(String.format(
                Locale.CHINA, "P10 %s | P50 %s (%+.2f%%) | P90 %s (宽%.2f%%)",
                fmtInt(r.p10End), fmtInt(r.p50End), r.expectedRetPct, fmtInt(r.p90End), r.bandWidthPct
        ));

        chartView.setRecord(r);
        chartView.setBandMode(selectedBand);
        applyOverlays();

        if (r.kronosAvailable) {
            kronosVerdictText.setText(String.format(
                    Locale.CHINA, "%s\nKronos(%s): %s / %s -> 目标 %s（%s）",
                    r.kronosVerdict, r.kronosBarTime, r.kronosDirection, r.kronosBias,
                    fmtInt(r.kronosPredClose), r.kronosInBand ? "在P10-90带内" : "突破分位带"
            ));
        } else {
            kronosVerdictText.setText("暂无 Kronos 对照记录（需配置 Supabase 读取同库 ru_signals）。");
        }

        if (r.m1P50 > 0 || r.m5P50 > 0 || r.m9P50 > 0) {
            modeCmpText.setText(String.format(
                    Locale.CHINA,
                    "1列 P50=%s [%s~%s]\n5列 P50=%s [%s~%s]\n9列 P50=%s [%s~%s]（真实期权覆盖 %.0f%%）",
                    fmtInt(r.m1P50), fmtInt(r.m1P10), fmtInt(r.m1P90),
                    fmtInt(r.m5P50), fmtInt(r.m5P10), fmtInt(r.m5P90),
                    fmtInt(r.m9P50), fmtInt(r.m9P10), fmtInt(r.m9P90), r.optionsCoveragePct
            ));
        } else {
            modeCmpText.setText("特征模式：" + r.featureMode + "列（切换上方 1列/5列/9列 查看分位带差异）");
        }

        if (r.optAvailable) {
            String rankStr = r.optIvRank >= 0 ? String.format(Locale.CHINA, " / %.0f%%", r.optIvRank) : "";
            optIvVal.setText(String.format(Locale.CHINA, "%.2f%%%s", r.optAtmIv, rankStr));
            optSkewVal.setText(String.format(Locale.CHINA, "%+.2f%%", r.optSkew25d));
            optPcrVal.setText(String.format(Locale.CHINA, "%.2f / %.2f", r.optPcrOi, r.optPcrVol));
            optWallVal.setText(fmtInt(r.optCallWall) + " / " + fmtInt(r.optPutWall) + " / " + fmtInt(r.optMaxPain));
            optRegimeText.setText(String.format(Locale.CHINA, "来源：%s · DTE %d天 · 状态：%s", r.optSource, r.optDte, r.optRegime));
        } else {
            optIvVal.setText("--");
            optSkewVal.setText("--");
            optPcrVal.setText("--");
            optWallVal.setText("--");
            optRegimeText.setText("来源：离线模式（同步 Supabase 获取真实 TqSdk/SHFE 期权链）");
        }

        indScoreVal.setText(r.rightSideScore + " / 100");
        indScoreVal.setTextColor(r.rightSideScore >= 60 ? RED_UP : (r.rightSideScore <= 40 ? GREEN_DN : GOLD));
        indDcVal.setText(String.format(Locale.CHINA, "%.0f%%", r.dcPercentile));
        indRsiVal.setText(String.format(Locale.CHINA, "%.1f / %+.1f", r.rsi14, r.macdHist));
        indAtrVal.setText(fmtInt(r.atr14) + " / " + fmtInt(r.stopDistAtr));
        indOiVal.setText(String.format(Locale.CHINA, "%.2fx · %s", r.volRatio, r.oiPriceState));
        indLevelsText.setText(String.format(
                Locale.CHINA,
                "关键位：R2 %s / R1 %s | S1 %s / S2 %s\n保形尺度：%.2fx | 多/空赔率空间：%.2f / %.2f",
                fmtInt(r.r2), fmtInt(r.r1), fmtInt(r.s1), fmtInt(r.s2),
                r.bandScale, r.longAsymmetry, r.shortAsymmetry
        ));
        noteText.setText(r.note);
    }

    private void renderArena() {
        if (arenaSummary == null || arenaSummary.totalMatches == 0) {
            arenaScoreText.setText("实盘对战打分板：暂未累计对战记录（云端同步后自动归档并结算）");
            return;
        }
        if (arenaSummary.settledMatches == 0) {
            arenaScoreText.setText(String.format(
                    Locale.CHINA,
                    "实盘对战打分板：已归档 %d 场（最新 %s），待走满 12H 后自动结算胜负",
                    arenaSummary.totalMatches, arenaSummary.latestMatchTime
            ));
            return;
        }
        int st = arenaSummary.settledMatches;
        double tfmBand = arenaSummary.tfmBandHits * 100.0 / st;
        double tfmDir = arenaSummary.tfmDirHits * 100.0 / st;
        double kBand = arenaSummary.kronosBandHits * 100.0 / st;
        double kDir = arenaSummary.kronosDirHits * 100.0 / st;
        String alignStr = arenaSummary.alignedSettled > 0
                ? String.format(Locale.CHINA, " | 共振胜率 %.0f%%(%d场)",
                arenaSummary.alignedHits * 100.0 / arenaSummary.alignedSettled, arenaSummary.alignedSettled)
                : "";
        arenaScoreText.setText(String.format(
                Locale.CHINA,
                "实盘对战(%d/%d已结算)：TimesFM 区间%.0f%%/方向%.0f%% vs Kronos 区间%.0f%%/方向%.0f%%%s",
                st, arenaSummary.totalMatches, tfmBand, tfmDir, kBand, kDir, alignStr
        ));
    }

    private void renderBacktest() {
        backtestRows.removeAllViews();
        if (latestBacktest == null || latestBacktest.metrics.isEmpty()) {
            return;
        }
        for (TimesFMModel.BacktestMetric m : latestBacktest.metrics) {
            TextView tv = new TextView(this);
            String picp = m.picp >= 0 ? String.format(Locale.CHINA, "覆盖%.1f%% | ", m.picp) : "";
            tv.setText(String.format(
                    Locale.CHINA, "• %s\n  %s胜率%.1f%% | 扣费%+.0f元 | 回撤%.0f | 夏普%.2f",
                    m.strategy, picp, m.dirAcc, m.netPnl, m.maxDd, m.sharpe
            ));
            tv.setTextColor(m.netPnl > 0 ? Color.parseColor("#FCA5A5") : TEXT_MAIN);
            tv.setTextSize(11.5f);
            tv.setLineSpacing(dp(2), 1f);
            tv.setPadding(0, dp(3), 0, dp(5));
            backtestRows.addView(tv);
        }
        backtestConclusionText.setText(String.format(
                Locale.CHINA, "[%s · %d窗口] %s",
                latestBacktest.runTag, latestBacktest.nWindows, latestBacktest.conclusion
        ));
    }

    private void showSettingsDialog() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        LinearLayout lay = new LinearLayout(this);
        lay.setOrientation(LinearLayout.VERTICAL);
        lay.setPadding(dp(18), dp(10), dp(18), dp(4));

        EditText etSbUrl = new EditText(this);
        etSbUrl.setHint("Supabase URL（推荐，如 https://xxx.supabase.co）");
        etSbUrl.setText(sp.getString(KEY_SB_URL, "https://izfqqdjrglsqxoikoqqy.supabase.co"));
        etSbUrl.setSingleLine(true);
        lay.addView(etSbUrl);

        EditText etSbAnon = new EditText(this);
        etSbAnon.setHint("Supabase Anon Key（只读公钥）");
        etSbAnon.setText(sp.getString(KEY_SB_ANON, ""));
        etSbAnon.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        etSbAnon.setSingleLine(true);
        lay.addView(etSbAnon);

        EditText etApiUrl = new EditText(this);
        etApiUrl.setHint("可选：自托管 FastAPI URL（留空走 Supabase）");
        etApiUrl.setText(sp.getString(KEY_API_URL, ""));
        etApiUrl.setSingleLine(true);
        lay.addView(etApiUrl);

        EditText etApiTok = new EditText(this);
        etApiTok.setHint("可选：FastAPI Bearer Token");
        etApiTok.setText(sp.getString(KEY_API_TOKEN, ""));
        etApiTok.setSingleLine(true);
        lay.addView(etApiTok);

        new AlertDialog.Builder(this)
                .setTitle("数据源设置（Supabase 优先）")
                .setView(lay)
                .setPositiveButton("保存并同步", (d, w) -> {
                    sp.edit()
                            .putString(KEY_SB_URL, etSbUrl.getText().toString().trim())
                            .putString(KEY_SB_ANON, etSbAnon.getText().toString().trim())
                            .putString(KEY_API_URL, etApiUrl.getText().toString().trim())
                            .putString(KEY_API_TOKEN, etApiTok.getText().toString().trim())
                            .apply();
                    syncFromCloud();
                })
                .setNegativeButton("取消", null)
                .show();
    }

    private String fmtInt(double v) {
        return v > 0 ? String.valueOf(Math.round(v)) : "--";
    }
}
