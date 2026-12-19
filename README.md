# BDG Collector / Predictor

WinGo draw collector, pattern-analysis dashboard and read-only prediction
API. Canonical code lives in `bdg_predictor/`; the former duplicate root
`core/` package and Flask server were removed.

> **Scores are uncalibrated model scores, not measured accuracy and not
> betting advice.** Treat WinGo outcomes as random unless a backtest on
> large real history (see below) shows otherwise. BDG is **read-only**:
> it collects draws, analyses patterns and can send alerts; it has no
> bet-placement capability (the former auto-betting code was removed).
> Discord alerts are **disabled by default** and require explicit opt-in.

## Security first

A Discord webhook URL was previously committed to this public repo.
**Rotate it in Discord now** (delete the old webhook, create a new one);
removing it from the tree does not remove it from Git history. Put the
new value only in `.env` / platform variables as `DISCORD_WEBHOOK_URL`.
Also enable GitHub secret scanning + push protection in repo settings,
and check Firebase security rules. (The dashboard contains no Firebase
web config or credentials; the service-account JSON stays server-side,
git- and Docker-ignored, and the security rules are what protect the
stored data.)

## Run locally (read-only)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in only what you need; never commit .env
python bdg_predictor/model_api_server.py        # API on 127.0.0.1:8787
python bdg_predictor/start_frontend.py          # dashboard on 127.0.0.1:8000
# open http://127.0.0.1:8000/dashboard.html
```

<!-- dashboard-api-config:start -->
### Dashboard API base (hosted caveat)

The dashboard defaults to `http://127.0.0.1:8787`, which only works when
the API runs on the same machine as the browser. When the API is
unreachable — for example the single `dashboard.html` file opened alone
on a phone, where `127.0.0.1` is the phone itself — it automatically
falls back to **Direct mode** (shown in the header): draws are fetched
in the browser from the draw endpoint
(`draw.ar-lottery01.com/WinGo/<game>/GetHistoryIssuePage.json`, game
allowlisted in code), history accumulates per game in `localStorage`
(capped at 500 draws), and predictions come from a simplified,
deterministic client-side model whose scores are uncalibrated relative
weights, not probabilities. The dashboard file itself has no external
assets (no web fonts or scripts), so it renders standalone and
offline; only the draw/API fetches need a network. Accuracy for
client-model predictions (Direct mode, and the client fallback used
when the prediction API fails in Server mode) is counted locally in
the browser and resets on reload and on game switch; Server-mode
accuracy otherwise comes from the API's global stats. Direct mode
depends on that endpoint
allowing cross-origin browser fetches; if it blocks them (CORS/network),
the dashboard shows an explicit error/no-prediction state instead of
inventing results. From an https hosted copy, a `file://` open (phone),
or an http LAN/non-loopback origin (e.g. the dashboard served at a
`192.168.x.x` address while the API base still defaults to loopback),
Direct mode is tried first — the loopback API base would point at the
visitor's own device and be blocked as mixed-content/private-network —
while on a localhost/loopback origin (`localhost`, `*.localhost`,
`127.0.0.0/8`, `::1`, `0.0.0.0`), or with an explicitly configured API
base, Server mode goes first. Whichever mode last succeeded sticks
first on the next poll; if it fails, the other mode is tried in the
same poll before giving up. The status line names both failures when
neither source works (e.g. `Direct: HTTP 403 · Server: unreachable
(network/CORS blocked)`).
Sandboxed file-preview panels may block the dashboard's external
fetches entirely; if Direct mode errors there, open `dashboard.html`
in a real browser tab or on the phone instead of the preview. Server
mode additionally needs the API host to reach the draw endpoint: some
datacenter IPs get HTTP 403 from it, in which case `/api/history`
honestly returns 502 and predictions report `insufficient_data`. To use the full server model from a hosted copy,
point it at a reachable API by the operator, in this order:
`window.BDG_CONFIG = {apiBase: 'https://…'}` set before the dashboard
script, or `localStorage` key `bdg_api_base`. Only http/https URLs are
accepted. Query-string parameters are never consulted for the API
origin, so a shared link cannot redirect the dashboard to an
attacker's API. The API must be reachable over HTTPS from
visitors' browsers and its CORS allowlist (`ALLOWED_ORIGINS`) must include
the dashboard origin; do not expose notification tokens publicly
just to make a hosted dashboard load.
<!-- dashboard-api-config:end -->

Single prediction / collector:

```bash
python bdg_predictor/main.py --sample   # explicit offline sample mode
python bdg_predictor/main.py            # live fetch; fails honestly if down
python bdg_predictor/multi_game_collector.py   # needs Firebase credentials
```

Firebase: place the service-account JSON at
`bdg_predictor/firebase-adminsdk.json` (git- and Docker-ignored) or set
`FIREBASE_SERVICE_ACCOUNT_PATH`. Draws are stored in Firestore
`bdg_history` under game-scoped IDs (`WinGo_1M_<period>`).

## Optional features (all off by default)

| Feature | Enable with | Notes |
|---|---|---|
| Discord monitor alerts | `DISCORD_MONITOR_ENABLED=true` + `DISCORD_WEBHOOK_URL` | Read-only alerts; score threshold `DISCORD_ALERT_MIN_SCORE`; no @everyone unless `DISCORD_ALERT_MENTION` set |
| Discord notify endpoint | `DISCORD_NOTIFY_ENABLED=true` + `DISCORD_NOTIFY_TOKEN` | Token required per request; read-only prediction notification |
| Telegram | `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | No-op if unset |
| LSTM (torch) | `pip install -r requirements-optional.txt` | Falls back to Markov/pattern engine without it |

CORS reflects only `ALLOWED_ORIGINS` (default local dashboard origins).

## Tests & backtest

```bash
pip install -r requirements-dev.txt
python -m pytest -q                       # no live services contacted
python bdg_predictor/tools/backtest.py --fixture
python bdg_predictor/tools/backtest.py --input draws.json   # oldest-first
```

The backtest is walk-forward with chance baselines. A fixture run only
proves the harness works; confidence stays uncalibrated until run on
large real history.

## Deploy (pick one)

- **Docker / Render**: `Dockerfile` + `render.yaml` (secrets are
  `sync: false`; set them in the dashboard). The API binds
  `0.0.0.0:$PORT` when `PORT` is injected.
- **Railway / Procfile**: `worker` = collector, `web` = API.
- **Netlify**: publishes only the static dashboard (`public/` build
  output), never the Python source.

Python 3.12 everywhere (`runtime.txt`, `Dockerfile`, CI).

## Layout

```
bdg_predictor/
  wingo.py            colour/size single source of truth
  data_fetcher.py     upstream history client (backoff, validation)
  pattern_detector.py / probability_engine.py / predictor.py
  model_api_server.py canonical read-only API
  multi_game_collector.py  backfilling collector
  firebase_client.py  Firestore/RTDB helpers
  core/discord_notifier.py  env-configured alerts
  dashboard.html      dashboard UI (single file; Server + Direct modes)
  tools/backtest.py   walk-forward backtest harness
tests/                pytest suite, no live services
```
