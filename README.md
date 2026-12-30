# TimesFM × RU 天然橡胶独立对比套件 (`timesfm-ru-suite`)

与现有生产仓 `kronos-ru-suite` **完全物理隔离**，专用于验证与交叉对照：
- **TimesFM 3.0**（3.3 亿参数，原生多变量 `past_only_covariates` + 9 分位区间）
- **vs Kronos**（只读拉取 `ru_signals` 做同屏共振/偏差对照，绝不写入旧表）
- **vs 右侧趋势规则基准**（Donchian 30 + OI + 量比 + MACD + RSI）

---

## 核心架构（零常驻高内存主机，充分利用免费云端算力）

| 模块 | 运行载体 | 说明 |
| :--- | :--- | :--- |
| **行情 & 期权源** | 免费天勤 `TqSdk` + SHFE 官方期权日报双源 | 仅上期所 `RU` 单品种；默认加权合约 `KQ.i@SHFE.ru` 消除换月跳空，实盘映射至主力合约（如 `SHFE.ru2705`）；DTE ≤ 5 自动切换次主力月期权 |
| **特征工程 (1/5/9列)** | `backend/timesfm_engine.py` | 1列：`log_ret`；5列：+振幅/实体强弱/`ΔOI`/量比；9列：+真实 RU 期权 `ATM IV`/`25D Skew`/`PCR_OI`/`PCR_Vol` |
| **云端推理与回测** | GitHub Actions (`ubuntu-latest`, 16GB RAM) | 免费算力运行 `google/timesfm-3.0-pytorch` + 60 日 SHFE 期权历史回填 + 滚动同台回测，不给 ThinkPad T410 (8GB RAM) 或 AX1800 Pro 添负担 |
| **数据中台** | Supabase 免费版（3 张独立 `timesfm_*` 表） | RLS 保护：云端 `service_role` 写入，红米 K70 `anon` 只读；仅只读引用旧表 `ru_signals` 做同屏对比 |
| **移动端对照面板** | 红米 K70 原生 Java APK（无 Gradle，`< 80KB`） | 自绘 Canvas 红涨绿跌 K 线 + P10–P90 扇形带 + Kronos 轨迹叠加对比 + 真实期权微结构 + 同台回测战绩 + 离线兜底 + 可选 FastAPI `/predict` 直连 |

---

## 快速上线步骤

### 1. 初始化 Supabase 隔离表
在 Supabase SQL Editor 执行 [supabase/schema.sql](supabase/schema.sql)（仅新建 3 张 `timesfm_ru_*` 表，**不改动任何旧表**）。

### 2. 配置 GitHub Actions Secrets
在新仓库 `Settings -> Secrets and variables -> Actions` 配置与 `kronos-ru-suite` 相同的 4 个基础密钥：
- `TQ_USER` / `TQ_PASS`（天勤免费账号密码）
- `SUPABASE_URL` / `SUPABASE_SERVICE_KEY`

### 3. 运行云端流水线
- `TimesFM RU 云端推演同步`（`.github/workflows/timesfm-ru-sync.yml`）：抓取 `KQ.i@SHFE.ru` + 真实期权链，跑 `1H / 4H / 1D` × `1/5/9列` TimesFM 3.0 推理并写入 Supabase。
- `TimesFM vs Kronos 同台滚动回测`（`.github/workflows/timesfm-ru-backtest.yml`）：输出 P10–P90 覆盖率（PICP）、区间宽度（PINAW）、Pinball Loss、方向胜率及扣费收益对比表。
- `Build TimesFM-RU Android APK`（`.github/workflows/build-android.yml`）：无 Gradle 云端编译并签名 `TimesFM-RU-release.apk`。

### 4. 可选：本地 T410 运行 FastAPI `/predict` 服务
```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
cp .env.example .env
uvicorn timesfm_ru_server:app --host 0.0.0.0 --port 8089 --workers 1
```
