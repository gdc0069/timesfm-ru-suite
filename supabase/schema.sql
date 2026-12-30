-- TimesFM × RU 天然橡胶独立对比套件 Schema（Supabase PostgreSQL 17）
-- 与 kronos-ru-suite 完全隔离：仅新建 3 张 timesfm_ru_* 表，绝不改动任何已有表结构或数据。

-- 1. RU 真实期权链聚合快照表（供 TimesFM 9 列特征历史对齐、IV Rank 计算与移动端展示）
create table if not exists public.timesfm_ru_options_snapshots (
    id bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    snapshot_time text not null,              -- 日线 YYYY-MM-DD 或小时线 YYYY-MM-DD HH:00（北京时间）
    granularity text not null default '1D' check (granularity in ('1H', '4H', '1D')),
    contract text not null,                   -- 标的期货合约，如 SHFE.ru2705（DTE<=5 自动切次主力月）
    source text not null default 'SHFE',      -- TqSdk实时期权链 / SHFE官方期权日报
    spot_price numeric(10, 2) not null,
    dte integer not null default 0,
    atm_iv numeric(8, 3),                     -- 平值隐含波动率（%，如 23.45）
    iv_rank numeric(6, 2),                    -- 近 60 期 IV Rank（0-100）
    skew_25d numeric(8, 3),                   -- 精确 25Δ 插值偏度：IV(25Δ Put) - IV(25Δ Call)（%）
    iv_25d_put numeric(8, 3),
    iv_25d_call numeric(8, 3),
    pcr_oi numeric(8, 4),                     -- 持仓量 Put/Call Ratio
    pcr_vol numeric(8, 4),                    -- 成交量 Put/Call Ratio
    call_wall numeric(10, 2),
    put_wall numeric(10, 2),
    max_pain numeric(10, 2),
    gamma_trigger numeric(10, 2),
    regime text not null default 'NEUTRAL',
    raw_summary jsonb not null default '{}'::jsonb,
    unique (granularity, snapshot_time, contract)
);

create index if not exists idx_timesfm_ru_opt_lookup
    on public.timesfm_ru_options_snapshots (granularity, snapshot_time desc);

alter table public.timesfm_ru_options_snapshots enable row level security;

drop policy if exists "Allow anon read timesfm_ru_options_snapshots" on public.timesfm_ru_options_snapshots;
create policy "Allow anon read timesfm_ru_options_snapshots"
    on public.timesfm_ru_options_snapshots
    for select
    to anon, authenticated
    using (true);

grant select on public.timesfm_ru_options_snapshots to anon, authenticated;

-- 2. TimesFM 3.0 波动分位预测表（基于加权合约 KQ.i@SHFE.ru，同时记录主力合约映射价与 Kronos 对比摘要）
create table if not exists public.timesfm_ru_forecasts (
    id bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    bar_time text not null,                   -- 最新已收盘 K 线时间（北京时间）
    weighted_symbol text not null default 'KQ.i@SHFE.ru',
    dominant_contract text not null,          -- 当前主力合约映射，如 SHFE.ru2705
    timeframe text not null check (timeframe in ('15m', '1H', '4H', '1D')),
    feature_mode integer not null check (feature_mode in (1, 5, 9)),
    horizon integer not null default 12,
    model_engine text not null,               -- timesfm-3.0-pytorch / stats-ewma-fallback
    last_weighted_price numeric(10, 2) not null,
    last_dominant_price numeric(10, 2) not null,
    p10_end numeric(10, 2),                   -- 终点 P10（主力映射价）
    p50_end numeric(10, 2),                   -- 终点 P50（主力映射价）
    p90_end numeric(10, 2),                   -- 终点 P90（主力映射价）
    band_width_pct numeric(8, 3),             -- (P90 - P10) / last_dominant_price * 100
    expected_ret_pct numeric(8, 3),           -- (P50 - last_dominant_price) / last_dominant_price * 100
    right_side_score integer not null default 50 check (right_side_score >= 0 and right_side_score <= 100),
    options_coverage_pct numeric(6, 2) not null default 0,
    recent_candles jsonb not null default '[]'::jsonb,    -- 最近 48 根 K 线（主力映射价，供移动端直接画红涨绿跌图）
    forecast_points jsonb not null default '[]'::jsonb,   -- [{step, p10, p20, p50, p80, p90, w_p50}]
    mode_comparison jsonb not null default '{}'::jsonb,   -- 1列/5列/9列横向对比摘要
    options_snapshot jsonb not null default '{}'::jsonb,  -- 当期真实期权聚合指标
    indicators jsonb not null default '{}'::jsonb,        -- Donchian30/EMA12/26/RSI/MACD/ATR/ΔOI/量比
    kronos_compare jsonb not null default '{}'::jsonb,    -- 只读抓取最新 ru_signals 形成的同屏交叉对照摘要
    note text not null default '',
    unique (timeframe, feature_mode, bar_time)
);

create index if not exists idx_timesfm_ru_forecasts_latest
    on public.timesfm_ru_forecasts (timeframe, feature_mode, created_at desc);

alter table public.timesfm_ru_forecasts enable row level security;

drop policy if exists "Allow anon read timesfm_ru_forecasts" on public.timesfm_ru_forecasts;
create policy "Allow anon read timesfm_ru_forecasts"
    on public.timesfm_ru_forecasts
    for select
    to anon, authenticated
    using (true);

grant select on public.timesfm_ru_forecasts to anon, authenticated;

-- 3. 同台滚动回测结果表（TimesFM 1/5/9列 vs 右侧趋势规则 vs 融合策略 vs Kronos 历史记录）
create table if not exists public.timesfm_ru_backtest_runs (
    id bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    run_tag text not null unique,             -- 例如 2026-12-30_1D_h5
    timeframe text not null,
    horizon integer not null,
    weighted_symbol text not null default 'KQ.i@SHFE.ru',
    dominant_symbol text not null default 'KQ.m@SHFE.ru',
    sample_start text not null,
    sample_end text not null,
    n_windows integer not null,
    fee_per_lot numeric(8, 2) not null default 3.0,
    slippage_pts numeric(8, 2) not null default 10.0,
    metrics jsonb not null default '[]'::jsonb,
    summary_markdown text not null default '',
    conclusion text not null default ''
);

create index if not exists idx_timesfm_ru_backtest_created
    on public.timesfm_ru_backtest_runs (created_at desc);

alter table public.timesfm_ru_backtest_runs enable row level security;

drop policy if exists "Allow anon read timesfm_ru_backtest_runs" on public.timesfm_ru_backtest_runs;
create policy "Allow anon read timesfm_ru_backtest_runs"
    on public.timesfm_ru_backtest_runs
    for select
    to anon, authenticated
    using (true);

grant select on public.timesfm_ru_backtest_runs to anon, authenticated;

-- 4. TimesFM 3.0 vs Kronos 实盘对战台账（成对存档并事后自动结算真实收益与覆盖率）
create table if not exists public.timesfm_vs_kronos_arena (
    id bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    match_key text not null unique,
    contract text not null,
    timeframe text not null default '1H',
    bar_time text not null,
    entry_price numeric(10, 2) not null,
    tfm_p10 numeric(10, 2),
    tfm_p50 numeric(10, 2),
    tfm_p90 numeric(10, 2),
    tfm_band_scale numeric(6, 3),
    tfm_bias text not null default 'NEUTRAL',
    kronos_bar_time text,
    kronos_direction text,
    kronos_bias text not null default 'NEUTRAL',
    kronos_pred_close numeric(10, 2),
    kronos_pred_low numeric(10, 2),
    kronos_pred_high numeric(10, 2),
    bias_aligned boolean not null default false,
    kronos_in_tfm_band boolean not null default false,
    opt_atm_iv numeric(8, 3),
    opt_skew_25d numeric(8, 3),
    right_side_score integer default 50,
    settled boolean not null default false,
    settled_at timestamptz,
    settle_bar_time text,
    actual_close numeric(10, 2),
    actual_ret_pct numeric(8, 3),
    tfm_dir_hit boolean,
    tfm_band_hit boolean,
    kronos_dir_hit boolean,
    kronos_band_hit boolean
);

create index if not exists idx_timesfm_arena_settled
    on public.timesfm_vs_kronos_arena (settled, created_at desc);

alter table public.timesfm_vs_kronos_arena enable row level security;

drop policy if exists "Allow anon read timesfm_vs_kronos_arena" on public.timesfm_vs_kronos_arena;
create policy "Allow anon read timesfm_vs_kronos_arena"
    on public.timesfm_vs_kronos_arena
    for select
    to anon, authenticated
    using (true);

grant select on public.timesfm_vs_kronos_arena to anon, authenticated;
