# bdg_predictor

Canonical implementation. See the root `README.md` for setup, security,
optional-feature flags, tests/backtest and deployment.

Key points:

- Dashboard is `dashboard.html`, a single self-contained file (CSS
  inlined; `dashboard.css` is kept identical by tests) served by
  `start_frontend.py` on 127.0.0.1:8000 or opened alone on a phone.
  It has two data modes: Server (the model API) and Direct (browser
  fetch from the draw endpoint, history accumulated in
  `localStorage`, simplified uncalibrated client-side predictor).
  Which goes first depends on the origin: https, `file://` and http
  LAN/non-loopback origins try Direct first (the default loopback API
  base would be the visitor's own device), while localhost/loopback
  origins (`localhost`, `*.localhost`, `127.0.0.0/8`, `::1`,
  `0.0.0.0`) or an explicitly configured API base keep Server first.
  Whichever mode last succeeded sticks first on the next poll, and a
  failure falls back to the other mode in the same poll. Sandboxed
  file-preview panels may block external fetches — open the file in a
  real browser tab/on the phone. Server mode needs the API host to
  reach the draw endpoint (some datacenter IPs get HTTP 403 there,
  surfacing as honest 502/`insufficient_data`). API is `model_api_server.py` (127.0.0.1:8787 locally,
  `0.0.0.0:$PORT` on platforms that inject `PORT`).
- Colour/size mapping lives in `wingo.py`; the dashboard's inline
  `COLOR_MAP`/`COLOR_FULL_MAP` mirror it and tests enforce parity.
  (The dead `assets/js/app.js` was deleted.)
- Scores are uncalibrated. Insufficient data returns an explicit
  `insufficient_data` error, never a mock prediction; stats come from
  recorded hit/miss data or report `insufficient_data`.
- Read-only scope: collector, predictions, dashboard and alerts only;
  there is no bet-placement code. Discord monitor/notify and Telegram
  are off unless explicitly enabled via environment (see
  `.env.example`).
- `startup.sh` / `run.sh --dashboard` start API + dashboard locally.
  `check_env.py`, `install_deps.py` (check-only unless `--install`) and
  `health_monitor.py --once` are the helper scripts they call.

## Firestore history index & legacy migration

`fetch_firestore_history(game_code=...)` queries `bdg_history` with
`game_code == <mode>` ordered by numeric `period_num` descending
(string ordering + `limit()` selects the wrong docs when period
lengths vary; write-time `ts` is never used for ordering). That needs
the composite index declared in the repo-root
`firestore.indexes.json` (`game_code` ASC, `period_num` DESC):

- Deploy it with `firebase deploy --only firestore:indexes` from the
  repo root (`firebase.json` points at `firestore.indexes.json`), or
  create the index from the link in the Firestore error / in the
  Firebase console (Firestore → Indexes → Composite).
- Until the index exists and finishes building, history reads raise
  `firebase_client.FirestoreIndexError` (logged distinctly) instead
  of silently returning empty history; callers fall back to the API
  window only.
- Legacy migration: new writes store `period_num` (int). Docs missing
  `period_num` are excluded by the `order_by` until backfilled with
  `period_num = int(period)`. Pre-fix docs may also lack `game_code`
  and have unscoped document IDs (just `<period>`, no game prefix) —
  for those, set `game_code` from your own records (it cannot be
  inferred from the ID); game-scoped docs (`<game_code>_<period>`)
  can take it from the ID prefix. Duplicate legacy+scoped docs for
  the same period are deduped on read, preferring the scoped doc.
  Duplicate writes preserve the original `ts`; do not overwrite it
  during backfill either.

## Sample mode

`python3 main.py --sample` (add `--continuous --max-runs=N` for
polling) runs fully offline on sample data: output is marked
`[SAMPLE DATA]` / `sample_data: true`, and no Firestore, Firebase
RTDB, Telegram, self-learning or prediction-file writes happen, and
the live LSTM checkpoint is not used for inference.
`python3 main.py --help` prints CLI help and exits.
