# Quant agent → Telegram

Every morning (`05:47 WIB` / `22:47 UTC`), a deterministic Python quant engine reads your **Investment_Tracker** Google Sheet, computes portfolio reconciliation, performance, risk, carry, and allocation metrics from clean market/FX data, renders phone-readable charts, and hands verified outputs to Claude Code to synthesize news, catalysts, and a concise Telegram report.

- **Daily Brief (Mon–Sat WIB)**: Rebuilt vs sheet snapshot, reconciled 1D move, `|z_60d| > 1.5` movers, FX percentiles/regimes, last-72h news with links, next-14d catalysts, delta-only sheet checks, and `out/chart_overview.png`.
- **Weekly Quant Deep-Dive (Sunday WIB or manual `mode=weekly`)**: Adds 20d/60d/252d look-through volatility, Euler Weight vs `%RC`, 1D/1M 95%/99% Historical & Parametric VaR/CVaR, 5 tail stress tests, carry & idle-cash drag + FX breakeven, split-adjusted dividend calendar, Meucci PCA `N_eff`, 252d factor betas, descriptive 2027 cash-flow target-drift projection (`CHF` hold rule), plus `out/chart_risk.png` and `out/chart_plan.png`.

## Architecture (v2 Pipeline)

```
Google Sheet (Sheets API v4 UNFORMATTED_VALUE + SERIAL_NUMBER, Drive .xlsx fallback)
  └─▶ fetch_sheet.py ──▶ work/portfolio.json + work/portfolio.md
                           │
Yahoo Finance v8 + Frankfurter ECB FX + open.er-api.com
  └─▶ market_data.py ──┐
instruments.yaml     ──┼─▶ analytics.py ──▶ work/quant_summary.json
prev quant-state     ──┘                 ├─ work/analytics_summary.md
                                         └─ state/daily_snapshot.json
                                              │
charts.py ──▶ out/chart_overview.png (Daily + Weekly)
              out/chart_risk.png     (Weekly only)
              out/chart_plan.png     (Weekly only)
                                              │
Claude Code (prompts/daily-report.md | prompts/weekly-report.md)
  └─▶ out/telegram.txt (<=3500 chars, plain text) + out/report.md
                                              │
quant_agent.py send out ──▶ Telegram + 30d portfolio-report + 90d quant-state
```

| File | Purpose |
|---|---|
| `fetch_sheet.py` | Reads `Dashboard`, `Holdings`, `Transactions`, `Prices`, `Monthly`, `PnL_History`, `Lists` + cell notes via Google Sheets API v4 (with automatic Drive `.xlsx` fallback and `--xlsx` local mode) |
| `market_data.py` | Fetches Yahoo Finance v8 (`1h` + `regularMarketPrice` trailing-bar patch, `events=div,split`), spike-free Frankfurter ECB FX, `open.er-api.com` spot fallback, MAD cross-rate cleaner, and `--offline-cache` support |
| `analytics.py` | Deterministic quant engine: transaction replay, equity curve & TWR/XIRR, IDR benchmarks, look-through covariance, Euler `%RC`, VaR/CVaR, stress tests, carry/drag, dividend calendar, Meucci `N_eff`, factor betas, regimes, 2027 inflow schedule, and snapshot anomaly diffing |
| `charts.py` | Colorblind-safe (Okabe-Ito), phone-readable Matplotlib charts (`dpi=180`) |
| `instruments.yaml` | Instrument registry (Yahoo/proxy mappings, economic currency/class, carry APRs, durations, WHT rates, benchmark definitions, `no_new_buys_currencies`) |
| `prompts/daily-report.md` | Daily Brief synthesis prompt |
| `prompts/weekly-report.md` | Weekly Quant Deep-Dive synthesis prompt |
| `.github/workflows/daily-report.yml` | Scheduled + `workflow_dispatch` CI workflow with `quant-state` persistence |
| `quant_agent.py` | `send` delivers `telegram.txt` (newline-aware 4096-char splitting), sorted `*.png` charts, and WIB-dated `report.md` to Telegram |

## Setup

### 1. Telegram bot
1. In Telegram, message **@BotFather** → `/newbot` → copy the token.
2. Send your new bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id`.

### 2. Claude subscription token
On your own computer, with Claude Code installed (`npm install -g @anthropic-ai/claude-code`), run:

```bash
claude setup-token
```

Log in with your Pro/Max account. It prints a long-lived token that starts with `sk-ant-oat`.

Then install the Claude GitHub App on this repo: **https://github.com/apps/claude**.

### 3. GitHub secrets
In **Settings → Secrets and variables → Actions → Repository secrets**, add:

| Name | Value |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | the token from `claude setup-token` |
| `TELEGRAM_BOT_TOKEN` | from BotFather |
| `TELEGRAM_CHAT_ID` | from `getUpdates` |

### 4. Google Sheet access (private robot account)
1. **https://console.cloud.google.com** → create or select a GCP project.
2. **APIs & Services → Library** → enable **Google Sheets API** (recommended primary; preserves full precision and avoids `.xlsx` `GOOGLEFINANCE` `#N/A` errors) and **Google Drive API** (automatic `.xlsx` export fallback).
3. **IAM & Admin → Service Accounts → Create service account** → name it `portfolio-reader` → **Done** (no project roles needed).
4. Open it → **Keys → Add key → Create new key → JSON**. A `.json` file downloads.
5. Copy the service account's email (`portfolio-reader@<project>.iam.gserviceaccount.com`), open your Google Sheet → **Share** → paste that email → **Viewer** → untick "Notify" → **Share**.
6. Add two more repository secrets:

| Name | Value |
|---|---|
| `GOOGLE_SERVICE_ACCOUNT_JSON` | the whole content of the downloaded `.json` file |
| `GOOGLE_SHEET_ID` | the ID in the sheet URL: `docs.google.com/spreadsheets/d/<ID>/edit` |

Then delete the `.json` file from your computer.

### 5. Cadence, state persistence & manual runs
- **Automatic cadence**: Runs daily at `22:47 UTC` (`05:47 WIB`). On Sunday WIB (`TZ=Asia/Jakarta date +%u == 7`), `REPORT_MODE` automatically switches to `weekly`; Mon–Sat WIB runs `daily`.
- **Manual run (`workflow_dispatch`)**: Open **Actions → Daily portfolio report → Run workflow** and choose `mode`: `auto`, `daily`, or `weekly`.
- **Artifacts**:
  - `portfolio-report` (30-day retention): `out/telegram.txt`, `out/report.md`, and generated `out/chart_*.png`.
  - `quant-state` (90-day retention): `state/daily_snapshot.json`, restored from the latest successful run so Sheet Checks alert only on new, materially changed, or resolved anomalies.

## Customizing `instruments.yaml`
Edit `instruments.yaml` (never commit personal balances, tokens, or spreadsheet IDs) to adjust:
- `settings.risk_free_rate_idr` / `risk_free_rate_usd` / `target_currency_weights` / `no_new_buys_currencies` / `benchmarks`
- Per-holding `yahoo` symbols, `quote_ccy`, `econ_ccy`, `econ_class`, `risk_mode`, `carry_apr`, `wht`, `proxy_yahoo` + `is_proxy`, and `duration_years` / `convexity` / `ytm_apr`.

## Local usage & testing

Run the local pipeline against an exported `.xlsx` workbook or offline cache:

```bash
python fetch_sheet.py work/portfolio.md --json work/portfolio.json --xlsx path/to/tracker.xlsx
python analytics.py --portfolio work/portfolio.json --instruments instruments.yaml \
  --out-json work/quant_summary.json --out-md work/analytics_summary.md \
  --snapshot-out state/daily_snapshot.json --mode weekly
python charts.py --summary work/quant_summary.json --out-dir out --mode auto
python quant_agent.py send out --dry-run
```

Run the test suite:

```bash
.venv/bin/pytest -v
```

## Notes
- Runs count against your Claude subscription's usage limits. Pre-computing all quant math and charts in Python keeps Claude sessions focused on verification, news, and synthesis.
- Market prices come from Yahoo Finance v8 (`1h` + `regularMarketPrice` backfill) and FX rates primarily from Frankfurter ECB (`api.frankfurter.dev`) with `open.er-api.com` and MAD-cleaned Yahoo FX fallbacks.
- This is research output, not investment advice. Any 2027 cash-flow schedule is descriptive arithmetic under your sheet's stated Base Plan and constraints.

## Alternative: API credits (Managed Agents)
Legacy Managed Agent definitions (`config.yaml`, `agents/quant-analyst/`, and `python quant_agent.py daily` / `ask`) remain available if you run with `ANTHROPIC_API_KEY` and `ant apply`.
