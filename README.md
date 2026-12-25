# Mobile Growth Automation (VK Ads + Google Ads)

An open-source, self-hosted automated user acquisition & ad-ops engine for mobile apps, supporting **VK Ads API v2** (e.g., RuStore / RU) and **Google Ads API** (e.g., Google Play / BR) side by side.

Built from first principles around **Unit Economics (`LTV - CAC`)**, combining real-time ad spend & creative A/B performance with Firebase BigQuery activation/retention/host-depth telemetry, automated guardrail actions, Telegram reporting & Kill Switch, and a lightweight built-in Web Operations Console.

## Key Features

- **Multi-Platform Ad Adapters (`app/ads/`)**:
  - **VK Ads API v2 (`VkAdsAdapter`)**: OAuth2 `client_credentials` + persisted `refresh_token` reuse (avoids exhausting VK's 5-token limit), Moscow timezone (`UTC+3`) stats alignment, live wallet balance & runway, live creative A/B stats (`banners.json`), daily 7-day trends, pause/resume/budget/bid-fallback controls.
  - **Google Ads API (`GoogleAdsAdapter`)**: App Campaigns (UAC) spend & conversion polling, prepaid `account_budget` balance query, pause/resume/budget/target-CPA updates.
- **First-Principles Rules Engine (`app/rules_engine.py`)**:
  - Account-wide daily spend hard fuse (`DAILY_HARD_STOP_RMB` / `DAILY_BUDGET_CAP_RMB`).
  - Hard activation CPA stop (`ACTIVATION_HARD_CAP_RMB`), product quality floor (`MIN_CLONE_SUCCESS_RATE`), soft CPI cap with Ad-LTV elasticity, D1 retention filter, cooldown anti-flap guardrails, and stepwise auto-scaling.
  - Supports `channel_aggregate` attribution mode for app stores without Install Referrer / MMP trackers so campaigns never trigger false zero-activation pauses.
- **Built-in Web Operations & Config Console (`app/dashboard.py`)**:
  - Dual-market cards (Russia & Brazil) with live wallet balance, runway days, and 7-day BigQuery funnel metrics.
  - Automated funnel bottleneck diagnosis (`Impressions -> Clicks -> Installs -> Success -> Activations -> D1 Retention`).
  - Live Creative A/B comparison (16:9 preview cards & sortable comparison table with CTR/CPC/spend share & winner/fatigue badges).
  - Per-campaign Start/Pause toggle + Global Kill Switch + Web-editable runtime guardrails (persisted in SQLite without editing `.env`; secrets are never exposed to the UI).
- **Telegram Bot & AI Creative Compliance Pipeline**:
  - Scheduled daily reports, real-time guardrail alerts, `/status`, `/demo`, `/gen`, `/kill`, `/resume`.
  - OpenAI-compatible LLM creative generator with strict trademark & policy compliance pre-checks.

## Quick Start (Offline Demo & Unit Tests)

No API keys are required to run unit tests or the offline simulation:

```bash
python3 -m unittest discover -s tests -v
python3 -m app.main --demo
python3 -m app.main --export-creatives
```

## Configuration & Deployment

1. Copy `.env.example` to `.env` and fill in your own credentials (`.env`, `data/`, and `secrets/` are gitignored):

```bash
cp .env.example .env
```

2. Run a strictly read-only VK Ads check:

```bash
python3 -m app.main --vk-check
```

3. Start the local Web Operations Console (`DRY_RUN=true` recommended for the first 24-48h):

```bash
python3 -m app.main --serve
```

4. Production deployment with Docker Compose or `systemd`:

```bash
docker compose up -d --build
```

## Security Notes

- Keep `DRY_RUN=true` until you verify spend, attribution, and Telegram alerts.
- Set a strong `DASHBOARD_PASSWORD` whenever exposing the dashboard behind HTTPS (e.g., Caddy / Nginx reverse proxy).
- Never commit `.env`, `secrets/`, or `data/growth_state.db`.

## License

MIT License — Author: **starlemon**
