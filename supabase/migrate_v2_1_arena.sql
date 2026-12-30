-- v2.1 增量迁移：新增独立隔离表 timesfm_vs_kronos_arena（双模型实盘对战台账，零改动旧表）

create table if not exists public.timesfm_vs_kronos_arena (
    id bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    match_key text not null unique,           -- 例如 SHFE.ru2705|1H|2026-12-30 15:00
    contract text not null,
    timeframe text not null default '1H',
    bar_time text not null,
    entry_price numeric(10, 2) not null,

    -- TimesFM 3.0 (9列 + 保形校准)
    tfm_p10 numeric(10, 2),
    tfm_p50 numeric(10, 2),
    tfm_p90 numeric(10, 2),
    tfm_band_scale numeric(6, 3),
    tfm_bias text not null default 'NEUTRAL',

    -- Kronos 实盘预测（只读镜像自 ru_signals，绝不回写旧表）
    kronos_bar_time text,
    kronos_direction text,
    kronos_bias text not null default 'NEUTRAL',
    kronos_pred_close numeric(10, 2),
    kronos_pred_low numeric(10, 2),
    kronos_pred_high numeric(10, 2),

    -- 当期共识与期权上下文
    bias_aligned boolean not null default false,
    kronos_in_tfm_band boolean not null default false,
    opt_atm_iv numeric(8, 3),
    opt_skew_25d numeric(8, 3),
    right_side_score integer default 50,

    -- 事后自动结算字段（走过 12 根 1H K 线后由 Worker 自动回填真实收盘价与胜负）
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
