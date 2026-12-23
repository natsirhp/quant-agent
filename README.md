# Quant agent → Telegram

Every morning (`05:47 WIB` / `Asia/Jakarta`), **Antigravity** runs a deterministic Python quant engine on your **Investment_Tracker** Google Sheet, computes portfolio reconciliation, performance, risk, carry, and allocation metrics from clean market/FX data, renders phone-readable charts, searches fresh 72h news and 14d catalysts, and sends the report to Telegram.

- **Daily Brief (Mon–Sat WIB)**: Rebuilt vs sheet snapshot, reconciled 1D move, `|z_60d| > 1.5` movers, FX percentiles/regimes, last-72h news with links, next-14d catalysts, delta-only sheet checks, and `out/chart_overview.png`.
- **Weekly Quant Deep-Dive (Sunday WIB or manual `mode=weekly`)**: Adds 20d/60d/252d look-through volatility, Euler Weight vs `%RC`, 1D/1M 95%/99% Historical & Parametric VaR/CVaR, 5 tail stress tests, carry & idle-cash drag + FX breakeven, split-adjusted dividend calendar, Meucci PCA `N_eff`, 252d factor betas, descriptive 2027 cash-flow target-drift projection (`CHF` hold rule), plus `out/chart_risk.png` and `out/chart_plan.png`.

## Architecture (v2 Antigravity Pipeline)

```
Google Sheet (Antigravity gsheets CLI or Sheets API v4 UNFORMATTED_VALUE, Drive .xlsx fallback)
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
Antigravity Scheduled Task (prompts/daily-report.md | prompts/weekly-report.md)
  └─▶ out/telegram.txt (<=3500 chars, plain text) + out/report.md
                                              │
quant_agent.py send out ──▶ Telegram (summary + charts + full report)
```

| File | Purpose |
|---|---|
| `fetch_sheet.py` | Reads `Dashboard`, `Holdings`, `Transactions`, `Prices`, `Monthly`, `PnL_History`, `Lists` + cell notes via `--gsheets-cli` (Antigravity OAuth), Google Sheets API v4 (service account, with Drive `.xlsx` fallback), or `--xlsx` local mode |
| `market_data.py` | Fetches Yahoo Finance v8 (`1h` + `regularMarketPrice` trailing-bar patch, `events=div,split`), spike-free Frankfurter ECB FX, `open.er-api.com` spot fallback, MAD cross-rate cleaner, and `--offline-cache` support |
| `analytics.py` | Deterministic quant engine: transaction replay, equity curve & TWR/XIRR, IDR benchmarks, look-through covariance, Euler `%RC`, VaR/CVaR, stress tests, carry/drag, dividend calendar, Meucci `N_eff`, factor betas, regimes, 2027 inflow schedule, and snapshot anomaly diffing |
| `charts.py` | Colorblind-safe (Okabe-Ito), phone-readable Matplotlib charts (`dpi=180`) |
| `instruments.yaml` | Instrument registry (Yahoo/proxy mappings, economic currency/class, carry APRs, durations, WHT rates, benchmark definitions, `no_new_buys_currencies`) |
| `prompts/daily-report.md` | Daily Brief synthesis prompt |
| `prompts/weekly-report.md` | Weekly Quant Deep-Dive synthesis prompt |
| `.github/workflows/daily-report.yml` | Manual `workflow_dispatch` deterministic quant-only workflow (no Claude Code) |
| `quant_agent.py` | `send` delivers `telegram.txt` (newline-aware 4096-char splitting), sorted `*.png` charts, and WIB-dated `report.md` to Telegram |

## Setup (Antigravity Native)

### 1. Connect Plugins in Antigravity
Connect **GitHub**, **Google Sheets (`gsheets`)**, and **Google Drive (`gdrive`)** plugins, and attach this repository + your `Investment_Tracker` Google Sheet to your Antigravity project.

### 2. Telegram credentials
Save `TELEGRAM_BOT_TOKEN` (from **@BotFather**) and `TELEGRAM_CHAT_ID` (from `getUpdates`) securely in Antigravity credentials (never commit tokens to the repo).

### 3. Schedule (`05:47 WIB` daily)
Create a recurring Antigravity scheduled task (`cron: "47 5 * * *"`, timezone `Asia/Jakarta`) that:
1. Pulls the live sheet via `python fetch_sheet.py work/portfolio.md --json work/portfolio.json --gsheets-cli <SHEET_ID>`
2. Runs `analytics.py` + `charts.py` (`daily` Mon–Sat WIB, `weekly` Sun WIB)
3. Synthesizes news/catalysts following `prompts/daily-report.md` or `prompts/weekly-report.md`
4. Delivers via `python quant_agent.py send out`

### Optional: Manual GitHub Actions run (deterministic quant-only)
If you also want to trigger deterministic runs from GitHub Actions without any LLM, keep `GOOGLE_SERVICE_ACCOUNT_JSON`, `GOOGLE_SHEET_ID`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID` in Repository Secrets, enable **Google Sheets API** on your service account's GCP project, and run **Actions → Daily portfolio report → Run workflow** (`auto`, `daily`, or `weekly`).

## Customizing `instruments.yaml`
Edit `instruments.yaml` (never commit personal balances, tokens, or spreadsheet IDs) to adjust:
- `settings.risk_free_rate_idr` / `risk_free_rate_usd` / `target_currency_weights` / `no_new_buys_currencies` / `benchmarks`
- Per-holding `yahoo` symbols, `quote_ccy`, `econ_ccy`, `econ_class`, `risk_mode`, `carry_apr`, `wht`, `proxy_yahoo` + `is_proxy`, and `duration_years` / `convexity` / `ytm_apr`.

## Local usage & testing

Run the local pipeline against a connected `gsheets` sheet ID or an exported `.xlsx` workbook:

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
- Market prices come from Yahoo Finance v8 (`1h` + `regularMarketPrice` backfill) and FX rates primarily from Frankfurter ECB (`api.frankfurter.dev`) with `open.er-api.com` and MAD-cleaned Yahoo FX fallbacks.
- This is research output, not investment advice. Any 2027 cash-flow schedule is descriptive arithmetic under your sheet's stated Base Plan and constraints.
