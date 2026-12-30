package com.timesfm.ru;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.DashPathEffect;
import android.graphics.Paint;
import android.graphics.Path;
import android.view.MotionEvent;
import android.view.View;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * 原生 Canvas 红涨绿跌 K 线 + TimesFM 概率分位扇形图 + Kronos 对照轨迹图
 * 支持按住左右滑动十字光标检查任意历史 K 线或未来分位点位
 */
public class TimesFMChartView extends View {
    public static final int BAND_20_80 = 0;
    public static final int BAND_10_90 = 1;
    public static final int BAND_05_95 = 2;

    private TimesFMModel.ForecastRecord record;
    private int bandMode = BAND_10_90;
    private boolean showDonchian = true;
    private boolean showEma = true;
    private boolean showBand = true;
    private boolean showKronos = true;

    private int touchIndex = -1; // >=0 时显示十字光标

    private final Paint gridPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint upPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint downPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint bandFillPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint p50Paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint dcPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint ema12Paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint ema26Paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint kronosPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint crossPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint textPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint tipBgPaint = new Paint(Paint.ANTI_ALIAS_FLAG);

    public TimesFMChartView(Context context) {
        super(context);
        float d = context.getResources().getDisplayMetrics().density;

        gridPaint.setColor(Color.parseColor("#1E293B"));
        gridPaint.setStrokeWidth(1f * d);

        // 国内习惯：红涨绿跌
        upPaint.setColor(Color.parseColor("#EF4444"));
        upPaint.setStrokeWidth(1.2f * d);
        downPaint.setColor(Color.parseColor("#10B981"));
        downPaint.setStrokeWidth(1.2f * d);

        bandFillPaint.setColor(Color.parseColor("#3838BDF8"));
        bandFillPaint.setStyle(Paint.Style.FILL);

        p50Paint.setColor(Color.parseColor("#38BDF8"));
        p50Paint.setStrokeWidth(2.4f * d);
        p50Paint.setStyle(Paint.Style.STROKE);

        dcPaint.setColor(Color.parseColor("#64748B"));
        dcPaint.setStrokeWidth(1.1f * d);
        dcPaint.setStyle(Paint.Style.STROKE);
        dcPaint.setPathEffect(new DashPathEffect(new float[]{6f * d, 4f * d}, 0));

        ema12Paint.setColor(Color.parseColor("#F59E0B"));
        ema12Paint.setStrokeWidth(1.2f * d);
        ema12Paint.setStyle(Paint.Style.STROKE);

        ema26Paint.setColor(Color.parseColor("#A855F7"));
        ema26Paint.setStrokeWidth(1.2f * d);
        ema26Paint.setStyle(Paint.Style.STROKE);

        kronosPaint.setColor(Color.parseColor("#F43F5E"));
        kronosPaint.setStrokeWidth(2.0f * d);
        kronosPaint.setStyle(Paint.Style.STROKE);
        kronosPaint.setPathEffect(new DashPathEffect(new float[]{8f * d, 5f * d}, 0));

        crossPaint.setColor(Color.parseColor("#94A3B8"));
        crossPaint.setStrokeWidth(1f * d);
        crossPaint.setPathEffect(new DashPathEffect(new float[]{4f * d, 4f * d}, 0));

        textPaint.setColor(Color.parseColor("#94A3B8"));
        textPaint.setTextSize(10f * d);

        tipBgPaint.setColor(Color.parseColor("#E60F172A"));
        tipBgPaint.setStyle(Paint.Style.FILL);
    }

    public void setRecord(TimesFMModel.ForecastRecord rec) {
        this.record = rec;
        this.touchIndex = -1;
        invalidate();
    }

    public void setBandMode(int mode) {
        this.bandMode = mode;
        invalidate();
    }

    public void setOverlays(boolean donchian, boolean ema, boolean band, boolean kronos) {
        this.showDonchian = donchian;
        this.showEma = ema;
        this.showBand = band;
        this.showKronos = kronos;
        invalidate();
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        if (record == null) return false;
        int nCandles = record.candles.size();
        int nFore = record.forecastPoints.size();
        int total = nCandles + nFore;
        if (total <= 1) return false;

        int action = event.getAction();
        if (action == MotionEvent.ACTION_DOWN || action == MotionEvent.ACTION_MOVE) {
            getParent().requestDisallowInterceptTouchEvent(true);
            float d = getResources().getDisplayMetrics().density;
            float padL = 50f * d;
            float padR = 12f * d;
            float plotW = Math.max(1f, getWidth() - padL - padR);
            float rel = (event.getX() - padL) / plotW;
            int idx = Math.round(rel * (total - 1));
            touchIndex = Math.max(0, Math.min(total - 1, idx));
            invalidate();
            return true;
        } else if (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_CANCEL) {
            getParent().requestDisallowInterceptTouchEvent(false);
            touchIndex = -1;
            invalidate();
            return true;
        }
        return super.onTouchEvent(event);
    }

    private double getBandLow(TimesFMModel.ForecastPoint fp) {
        if (bandMode == BAND_20_80) return fp.p20;
        if (bandMode == BAND_05_95) return fp.p05;
        return fp.p10;
    }

    private double getBandHigh(TimesFMModel.ForecastPoint fp) {
        if (bandMode == BAND_20_80) return fp.p80;
        if (bandMode == BAND_05_95) return fp.p95;
        return fp.p90;
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        float w = getWidth();
        float h = getHeight();
        float d = getResources().getDisplayMetrics().density;

        if (record == null || record.candles.isEmpty()) {
            canvas.drawText("暂无 K 线与分位预测数据", 16f * d, h / 2f, textPaint);
            return;
        }

        float padL = 50f * d;
        float padR = 12f * d;
        float padT = 22f * d;
        float padB = 22f * d;
        float plotW = Math.max(1f, w - padL - padR);
        float plotH = Math.max(1f, h - padT - padB);

        int nC = record.candles.size();
        int nF = record.forecastPoints.size();
        int total = nC + nF;
        float stepX = plotW / Math.max(1, total - 1);

        double minV = Double.MAX_VALUE;
        double maxV = Double.MIN_VALUE;
        for (TimesFMModel.Candle c : record.candles) {
            minV = Math.min(minV, c.low);
            maxV = Math.max(maxV, c.high);
        }
        for (TimesFMModel.ForecastPoint fp : record.forecastPoints) {
            minV = Math.min(minV, showBand ? getBandLow(fp) : fp.p50);
            maxV = Math.max(maxV, showBand ? getBandHigh(fp) : fp.p50);
        }
        if (showKronos && record.kronosAvailable && !record.kronosPaths.isEmpty()) {
            int kLimit = Math.min(nF, record.kronosPaths.size());
            for (int i = 0; i < kLimit; i++) {
                double kc = record.kronosPaths.get(i).close;
                if (kc > 0) {
                    minV = Math.min(minV, kc);
                    maxV = Math.max(maxV, kc);
                }
            }
        }

        double span = Math.max(maxV - minV, 80.0);
        minV -= span * 0.08;
        maxV += span * 0.08;
        final double fRange = maxV - minV;

        // 水平网格与价格刻度
        for (int i = 0; i <= 4; i++) {
            float y = padT + plotH * (i / 4f);
            canvas.drawLine(padL, y, w - padR, y, gridPaint);
            double v = maxV - fRange * (i / 4.0);
            canvas.drawText(String.valueOf(Math.round(v)), 4f * d, y + 3.5f * d, textPaint);
        }

        // 历史 / 预测分割线
        float splitX = padL + (nC - 1) * stepX;
        canvas.drawLine(splitX, padT, splitX, h - padB, crossPaint);

        // 唐奇安(30) 上下轨
        if (showDonchian && nC >= 5) {
            Path dcUp = new Path();
            Path dcDn = new Path();
            for (int i = 0; i < nC; i++) {
                int s = Math.max(0, i - 29);
                double hi = -1, lo = Double.MAX_VALUE;
                for (int j = s; j <= i; j++) {
                    hi = Math.max(hi, record.candles.get(j).high);
                    lo = Math.min(lo, record.candles.get(j).low);
                }
                float x = padL + i * stepX;
                float yU = padT + (float) ((maxV - hi) / fRange * plotH);
                float yD = padT + (float) ((maxV - lo) / fRange * plotH);
                if (i == 0) {
                    dcUp.moveTo(x, yU);
                    dcDn.moveTo(x, yD);
                } else {
                    dcUp.lineTo(x, yU);
                    dcDn.lineTo(x, yD);
                }
            }
            canvas.drawPath(dcUp, dcPaint);
            canvas.drawPath(dcDn, dcPaint);
        }

        // EMA12 / EMA26
        if (showEma && nC >= 3) {
            Path e12Path = new Path();
            Path e26Path = new Path();
            double e12 = record.candles.get(0).close;
            double e26 = e12;
            double k12 = 2.0 / 13.0;
            double k26 = 2.0 / 27.0;
            for (int i = 0; i < nC; i++) {
                double c = record.candles.get(i).close;
                e12 = (i == 0) ? c : (c * k12 + e12 * (1.0 - k12));
                e26 = (i == 0) ? c : (c * k26 + e26 * (1.0 - k26));
                float x = padL + i * stepX;
                float y1 = padT + (float) ((maxV - e12) / fRange * plotH);
                float y2 = padT + (float) ((maxV - e26) / fRange * plotH);
                if (i == 0) {
                    e12Path.moveTo(x, y1);
                    e26Path.moveTo(x, y2);
                } else {
                    e12Path.lineTo(x, y1);
                    e26Path.lineTo(x, y2);
                }
            }
            canvas.drawPath(e12Path, ema12Paint);
            canvas.drawPath(e26Path, ema26Paint);
        }

        // 绘制红涨绿跌 K 线
        float halfBody = Math.max(1.5f * d, stepX * 0.32f);
        for (int i = 0; i < nC; i++) {
            TimesFMModel.Candle c = record.candles.get(i);
            float x = padL + i * stepX;
            float yH = padT + (float) ((maxV - c.high) / fRange * plotH);
            float yL = padT + (float) ((maxV - c.low) / fRange * plotH);
            float yO = padT + (float) ((maxV - c.open) / fRange * plotH);
            float yC = padT + (float) ((maxV - c.close) / fRange * plotH);
            Paint p = (c.close >= c.open) ? upPaint : downPaint;
            canvas.drawLine(x, yH, x, yL, p);
            float top = Math.min(yO, yC);
            float bot = Math.max(yO, yC);
            if (bot - top < 1.2f * d) bot = top + 1.2f * d;
            canvas.drawRect(x - halfBody, top, x + halfBody, bot, p);
        }

        // TimesFM 未来概率分位扇形带与 P50 中位线
        if (nF > 0) {
            double anchor = record.candles.get(nC - 1).close;
            float anchorX = padL + (nC - 1) * stepX;
            float anchorY = padT + (float) ((maxV - anchor) / fRange * plotH);

            if (showBand) {
                Path fan = new Path();
                fan.moveTo(anchorX, anchorY);
                for (int i = 0; i < nF; i++) {
                    float x = padL + (nC + i) * stepX;
                    float y = padT + (float) ((maxV - getBandHigh(record.forecastPoints.get(i))) / fRange * plotH);
                    fan.lineTo(x, y);
                }
                for (int i = nF - 1; i >= 0; i--) {
                    float x = padL + (nC + i) * stepX;
                    float y = padT + (float) ((maxV - getBandLow(record.forecastPoints.get(i))) / fRange * plotH);
                    fan.lineTo(x, y);
                }
                fan.close();
                canvas.drawPath(fan, bandFillPaint);
            }

            Path med = new Path();
            med.moveTo(anchorX, anchorY);
            for (int i = 0; i < nF; i++) {
                float x = padL + (nC + i) * stepX;
                float y = padT + (float) ((maxV - record.forecastPoints.get(i).p50) / fRange * plotH);
                med.lineTo(x, y);
            }
            canvas.drawPath(med, p50Paint);

            // 叠加 Kronos 对比路径（粉红虚线）
            if (showKronos && record.kronosAvailable && !record.kronosPaths.isEmpty()) {
                Path kPath = new Path();
                kPath.moveTo(anchorX, anchorY);
                int kLim = Math.min(nF, record.kronosPaths.size());
                for (int i = 0; i < kLim; i++) {
                    float x = padL + (nC + i) * stepX;
                    float y = padT + (float) ((maxV - record.kronosPaths.get(i).close) / fRange * plotH);
                    kPath.lineTo(x, y);
                }
                canvas.drawPath(kPath, kronosPaint);
            }
        }

        // 顶部图例
        String bandLabel = (bandMode == BAND_20_80) ? "P20-80" : (bandMode == BAND_05_95 ? "P05-95" : "P10-90");
        textPaint.setColor(Color.parseColor("#38BDF8"));
        canvas.drawText("━ TimesFM P50/" + bandLabel, padL, 13f * d, textPaint);
        if (showKronos && record.kronosAvailable) {
            textPaint.setColor(Color.parseColor("#F43F5E"));
            canvas.drawText("┅ Kronos对比", padL + 135f * d, 13f * d, textPaint);
        }
        textPaint.setColor(Color.parseColor("#94A3B8"));

        // 底部 X 轴标签
        canvas.drawText(record.candles.get(0).label, padL, h - 5f * d, textPaint);
        canvas.drawText("现", splitX - 5f * d, h - 5f * d, textPaint);
        if (nF > 0) {
            canvas.drawText("+" + nF + "步", w - padR - 28f * d, h - 5f * d, textPaint);
        }

        // 触摸十字光标提示条
        if (touchIndex >= 0 && touchIndex < total) {
            float cx = padL + touchIndex * stepX;
            canvas.drawLine(cx, padT, cx, h - padB, crossPaint);
            String tip;
            if (touchIndex < nC) {
                TimesFMModel.Candle c = record.candles.get(touchIndex);
                tip = String.format(Locale.CHINA, "%s 开%.0f 高%.0f 低%.0f 收%.0f 量%d",
                        c.label, c.open, c.high, c.low, c.close, c.volume);
            } else {
                int fi = touchIndex - nC;
                TimesFMModel.ForecastPoint fp = record.forecastPoints.get(fi);
                tip = String.format(Locale.CHINA, "+%d步 %s:[%.0f~%.0f] P50:%.0f",
                        fp.step, bandLabel, getBandLow(fp), getBandHigh(fp), fp.p50);
                if (showKronos && record.kronosAvailable && fi < record.kronosPaths.size()) {
                    tip += String.format(Locale.CHINA, " | Kronos:%.0f", record.kronosPaths.get(fi).close);
                }
            }
            float tw = textPaint.measureText(tip) + 14f * d;
            float bx = Math.min(w - padR - tw, Math.max(padL, cx - tw / 2f));
            canvas.drawRoundRect(bx, padT + 2f * d, bx + tw, padT + 20f * d, 5f * d, 5f * d, tipBgPaint);
            textPaint.setColor(Color.WHITE);
            canvas.drawText(tip, bx + 7f * d, padT + 14f * d, textPaint);
            textPaint.setColor(Color.parseColor("#94A3B8"));
        }
    }
}
