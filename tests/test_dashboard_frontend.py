"""Offline tests for the dashboard and static frontend server.

No live services are contacted: the frontend server is exercised in-process
on an ephemeral loopback port, and JS helpers are executed with node (when
available) against code extracted from the shipped files.
"""
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Import start_frontend ourselves (unittest discover does not run conftest).
sys.path.insert(0, str(ROOT / "bdg_predictor"))
import start_frontend  # noqa: E402

DASHBOARD = (ROOT / "bdg_predictor" / "dashboard.html").read_text(encoding="utf-8")
DASHBOARD_CSS = (ROOT / "bdg_predictor" / "dashboard.css").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
PREDICTOR_README = (ROOT / "bdg_predictor" / "README.md").read_text(
    encoding="utf-8")

PRIMARY = {0: "Red", 1: "Green", 2: "Red", 3: "Green", 4: "Red",
           5: "Green", 6: "Red", 7: "Green", 8: "Red", 9: "Green"}
FULL = {**PRIMARY, 0: "Red-Violet", 5: "Green-Violet"}


def parse_colour_map(text, name):
    match = re.search(rf"const {name} = \{{(.*?)\}};", text, re.S)
    assert match, f"{name} not found"
    return {int(k): v for k, v in
            re.findall(r"(\d+)\s*:\s*'([^']+)'", match.group(1))}


def extract_js(text, start_marker):
    """Extract a top-level ``function name(...) { ... }`` by brace balance."""
    start = text.index(start_marker)
    brace = text.index("{", start)
    depth = 0
    for i in range(brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"unbalanced braces for {start_marker}")


def run_node(script):
    proc = subprocess.run(["node", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


class ColourMapTests(unittest.TestCase):
    def test_dashboard_maps_are_canonical(self):
        self.assertEqual(parse_colour_map(DASHBOARD, "COLOR_MAP"), PRIMARY)
        self.assertEqual(parse_colour_map(DASHBOARD, "COLOR_FULL_MAP"), FULL)

    def test_dead_app_js_deleted(self):
        self.assertFalse((ROOT / "bdg_predictor/assets/js/app.js").exists())
        self.assertFalse((ROOT / "bdg_predictor/assets/css/styles.css").exists())

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_colour_hit_logic_both_files(self):
        cases = [
            ("Violet", 0, True), ("Violet", 5, True), ("Violet", 2, False),
            ("Red", 0, True), ("Red", 5, False), ("Red", 2, True),
            ("Green", 5, True), ("Green", 0, False), ("Green", 1, True),
            ("Red-Violet", 0, True), ("Red-Violet", 5, False),
            ("Green-Violet", 5, True), ("Green-Violet", 0, False),
            ("", 0, False), ("Blue", 1, False),
        ]
        for text, primary_name, full_name in (
                (DASHBOARD, "COLOR_MAP", "COLOR_FULL_MAP"),):
            script = (
                f"const {primary_name} = {json.dumps(PRIMARY)};\n"
                f"const {full_name} = {json.dumps(FULL)};\n"
                # json keys are strings; JS object access coerces, fine.
                + extract_js(text, "function colorPredictionHits")
                + f"\nconst cases = {json.dumps([[c, n] for c, n, _ in cases])};"
                + "\nconsole.log(JSON.stringify("
                  "cases.map(([c, n]) => colorPredictionHits(c, n))));"
            )
            self.assertEqual(run_node(script), [expected for _, _, expected in cases])


class DashboardHonestyTests(unittest.TestCase):
    def test_no_bot_dispatch_or_local_random_prediction(self):
        self.assertNotIn("dispatchBotCommand", DASHBOARD)
        self.assertNotIn("localHybridPredict", DASHBOARD)
        self.assertNotIn("Math.random", DASHBOARD)

    def test_no_auto_betting_or_staking_ui(self):
        # Bet placement was removed entirely: no toggle/dispatch, no
        # staking UI, no simulated balance/settlement.
        # ("Betting outcomes are random" disclaimers are the only allowed
        # betting references; "justify-between" is a CSS utility.)
        for text in (DASHBOARD, DASHBOARD_CSS):
            self.assertNotRegex(
                text, r"(?i)autobot|auto-bet|martingale|broker|stake|"
                      r"balance|wager|bet[- ]plan|settleBet|capStake|fg_bet")
            self.assertNotRegex(text, r'id="bet-')
        # What remains is a read-only hit/miss accuracy tracker.
        self.assertIn('id="accuracy-last"', DASHBOARD)
        self.assertIn("ACCURACY TRACKER (READ-ONLY)", DASHBOARD)
        self.assertIn("Betting outcomes are random", DASHBOARD)

    def test_no_prediction_state_on_error_and_insufficient_data(self):
        self.assertIn("function clearPrediction", DASHBOARD)
        self.assertIn("insufficient_data", DASHBOARD)
        self.assertIn("No prediction", DASHBOARD)
        clear = extract_js(DASHBOARD, "function clearPrediction")
        self.assertIn("activePred = null", clear)
        self.assertIn("pred-ball", clear)

    def test_ml_panel_has_no_fabricated_values(self):
        self.assertNotIn("LSTM prob", DASHBOARD)
        self.assertNotRegex(DASHBOARD, r"\bmp\s*=\s*0\.25")
        panel = extract_js(DASHBOARD, "function renderMLScore")
        self.assertIn("not available", panel)
        self.assertIn("serverScore", panel)

    def test_stats_show_insufficient_data_not_zero_percent(self):
        for element_id in ("stat-num-acc", "stat-size-acc", "stat-color-acc"):
            self.assertRegex(DASHBOARD, rf'id="{element_id}">—<')
        render = extract_js(DASHBOARD, "function renderStats")
        self.assertIn("insufficient data", render)
        self.assertIn("'—'", render)

    def test_configurable_api_markers(self):
        # The API origin comes only from operator-injected BDG_CONFIG,
        # localStorage written by the explicit UI setting, or the loopback
        # default. A shared link (?api=...) must not switch the origin:
        # query parameters are never consulted at all.
        self.assertNotIn("api_confirm", DASHBOARD)
        self.assertNotIn("get('api')", DASHBOARD)
        self.assertNotIn("URLSearchParams", DASHBOARD)
        self.assertNotIn("location.search", DASHBOARD)
        self.assertIn("BDG_CONFIG", DASHBOARD)
        self.assertIn("bdg_api_base", DASHBOARD)
        self.assertIn("http://127.0.0.1:8787", DASHBOARD)
        self.assertIn('id="api-base-input"', DASHBOARD)
        self.assertIn("function saveApiBase", DASHBOARD)
        self.assertIn("function clearApiBase", DASHBOARD)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_resolve_model_api_precedence_and_validation(self):
        # resolveModelApi(config, stored): no query-string input exists.
        script = (
            extract_js(DASHBOARD, "function safeStoredApiBase") + "\n"
            + extract_js(DASHBOARD, "function validatedApiBase") + "\n"
            + extract_js(DASHBOARD, "function resolveModelApi") + "\n"
            + "console.log(JSON.stringify(["
              "resolveModelApi('https://cfg.example/', 'https://stored.example'),"
              "resolveModelApi('', 'https://stored.example/base/'),"
              "resolveModelApi('', ''),"
              "resolveModelApi('javascript:alert(1)', 'https://stored.example'),"
              "resolveModelApi('ftp://x.example', ''),"
              "resolveModelApi('https://user:pass@x.example', ''),"
              "resolveModelApi('not a url', 'https://stored.example'),"
              "resolveModelApi(null, null)"
              "]));"
        )
        self.assertEqual(run_node(script), [
            "https://cfg.example",
            "https://stored.example/base",
            "http://127.0.0.1:8787",
            "https://stored.example",
            "http://127.0.0.1:8787",
            "http://127.0.0.1:8787",
            "https://stored.example",
            "http://127.0.0.1:8787",
        ])

    def test_generation_guards_static(self):
        # gameGen is incremented only by switchGame; fetchSeq is per-poll
        # and must not gate predictions.
        self.assertEqual(DASHBOARD.count("gameGen++"), 1)
        self.assertIn("gameGen++", extract_js(DASHBOARD, "function switchGame"))
        self.assertEqual(DASHBOARD.count("++fetchSeq"), 1)
        self.assertIn("++fetchSeq", extract_js(DASHBOARD, "async function fetchData"))
        pred = extract_js(DASHBOARD, "async function fetchAndRenderPrediction")
        self.assertNotIn("fetchSeq", pred.split("const stale")[1].split(";")[0])
        self.assertIn("myGen !== gameGen", pred)
        # A stale poll must not clear isFetching for the current poll.
        fetch = extract_js(DASHBOARD, "async function fetchData")
        self.assertIn("if (seq === fetchSeq) isFetching = false", fetch)
        # Stats fetches carry their own generation guard.
        stats = extract_js(DASHBOARD, "async function fetchGlobalStats")
        self.assertIn("++statsSeq", stats)
        self.assertIn("seq !== statsSeq", stats)
        self.assertIn("gen !== gameGen", stats)
        # Success cancels pending retry timers (history and prediction).
        self.assertIn("clearTimeout(predRetryTimer)", fetch)
        self.assertIn("clearTimeout(predRetryTimer)", pred)

    def test_evaluate_captures_and_clears_before_scoring(self):
        ev = extract_js(DASHBOARD, "function evaluatePrediction")
        self.assertLess(ev.index("const pred = activePred"),
                        ev.index("activePred = null"))
        self.assertLess(ev.index("activePred = null"),
                        ev.index("rowResults.unshift"))

    def test_payload_validation_markers(self):
        self.assertIn("function validDrawNumber", DASHBOARD)
        self.assertIn("function sanitizeDraws", DASHBOARD)
        self.assertIn("Array.isArray(json.top3)", DASHBOARD)
        self.assertIn("Array.isArray(patterns.recent_colors)", DASHBOARD)
        self.assertIn("escapeHtml(r.time", DASHBOARD)
        self.assertIn("comparePeriods(latest, activePred.targetPeriod) > 0",
                      DASHBOARD)

    def test_dashboard_is_single_file_with_inlined_css(self):
        # No external assets: the one HTML file opened alone on a phone
        # renders fully styled. Inlined CSS must match dashboard.css.
        refs = re.findall(r'(?:href|src)="([^"]+)"', DASHBOARD)
        self.assertEqual(refs, [])
        # No external assets at all (web-font @import included), in
        # either copy of the CSS.
        for text in (DASHBOARD, DASHBOARD_CSS):
            self.assertNotIn("@import", text)
            self.assertNotIn("fonts.googleapis.com", text)
            self.assertNotIn("http://", text.split("</style>")[0]
                             .split("<style>")[-1])
        self.assertIn("CONFIDENCE (UNCALIBRATED SCORE)", DASHBOARD)
        inline = re.search(r"<style>\n(.*?)\n</style>", DASHBOARD, re.S)
        self.assertIsNotNone(inline)
        self.assertEqual(inline.group(1).strip(), DASHBOARD_CSS.strip())

    def test_readme_documents_hosted_api_caveat(self):
        self.assertIn("dashboard-api-config:start", README)
        self.assertIn("bdg_api_base", README)
        self.assertIn("127.0.0.1:8787", README)
        # The example status line must match describeFetchError's text.
        self.assertIn(
            "Direct: HTTP 403 · Server: unreachable (network/CORS blocked)",
            " ".join(README.split()))
        # http LAN/non-loopback origins are direct-first too, and a
        # proved mode sticks first on the next poll; both READMEs must
        # say so instead of a plain reachable/unreachable split.
        for text in (README, PREDICTOR_README):
            self.assertIn("LAN", text)
            self.assertIn("sticks", text)


@unittest.skipUnless(shutil.which("node"), "node not available")
class DashboardBehaviourHarnessTests(unittest.TestCase):
    """Run the shipped inline script in node with stubbed DOM/fetch/timers.

    Covers the deferred-prediction-spanning-a-poll regression, double
    evaluation, ?api= being ignored, malformed payloads, the stats
    generation guard, retry-timer cancellation and the stale-finally
    isFetching guard.
    """

    def test_dashboard_behaviour(self):
        scripts = re.findall(r"<script>(.*?)</script>", DASHBOARD, re.S)
        self.assertEqual(len(scripts), 2)
        stub = r"""
const __elements = {};
function __el(id) {
  if (!__elements[id]) __elements[id] = {
    id, className: '', textContent: '', innerHTML: '', value: '',
    checked: false, style: {}, classList: { add() {}, remove() {} } };
  return __elements[id];
}
globalThis.document = { getElementById: __el, querySelectorAll: () => [], hidden: false, addEventListener: () => {} };
const __store = new Map();
globalThis.localStorage = {
  getItem: k => (__store.has(k) ? __store.get(k) : null),
  setItem: (k, v) => __store.set(k, String(v)),
  removeItem: k => __store.delete(k) };
// A shared link trying to switch the API origin; must be ignored.
globalThis.window = {
  location: { search: '?api=https://evil.example&api_confirm=1',
              origin: 'https://dash.example' },
  BDG_CONFIG: {} };
globalThis.requestAnimationFrame = () => {};
globalThis.setInterval = () => 0;
function __deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
function __json(payload, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => payload };
}
const __draws = [
  { issueNumber: '20261218000010001', number: 3 },
  { issueNumber: '20261218000010000', number: '7' }];
const __predDeferred = __deferred();
let __fetchHandler = url => {
  if (url.includes('/api/history'))
    return Promise.resolve(__json({ data: { list: __draws } }));
  if (url.includes('/api/advanced/predict')) return __predDeferred.promise;
  if (url.includes('/api/stats'))
    return Promise.resolve(__json({ status: 'insufficient_data' }));
  return Promise.reject(new Error('unexpected ' + url));
};
const __fetchUrls = [];
globalThis.fetch = url => {
  __fetchUrls.push(String(url));
  return __fetchHandler(String(url));
};
"""
        driver = r"""
(async () => {
  const out = {};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  await sleep(10);  // boot poll done; prediction still deferred
  out.modelApi = MODEL_API;
  out.fetchUrlsLoopback =
    __fetchUrls.every(u => u.startsWith('http://127.0.0.1:8787/'));
  out.predPending = activePred === null;

  // Regression: a poll (fetchSeq++) while the prediction is in flight
  // must not discard it for the same game.
  const seqBefore = fetchSeq;
  await fetchData();
  out.pollAdvancedSeq = fetchSeq > seqBefore;
  out.stillPending = activePred === null;
  let predRetryFired = false;
  predRetryTimer = setTimeout(() => { predRetryFired = true; }, 5);
  __predDeferred.resolve(__json({
    status: 'ok', draws_used: 50, calibrated: false,
    top3: [{ number: 99, score: 0.99 }, { number: 7, score: 0.42 },
           'junk', { number: 'x', score: 0.9 },
           { number: 2, score: 0.31 }, { number: 5 }],
    patterns: { recent_colors: 'Red',
                color_patterns: { pattern_type: 'Alt' } },
    sources: ['model', 42] }));
  await sleep(10);
  out.predRetryFired = predRetryFired;  // prediction success cancels it
  out.predRetryTimer = predRetryTimer;
  out.appliedAfterPoll = !!activePred;
  out.predNumber = activePred && activePred.number;
  out.predNumbers = activePred && activePred.numbers;
  // Probabilities stay aligned with the numbers they arrived with,
  // despite the malformed entries filtered out between them.
  out.predProbabilities = activePred && activePred.probabilities;
  out.targetPeriod = activePred && activePred.targetPeriod;

  // Double-evaluate must not double-count (capture-and-clear).
  const target = activePred.targetPeriod;
  evaluatePrediction(7, target);
  evaluatePrediction(7, target);
  out.rowResultsAfterDouble = rowResults.length;
  out.activeAfterEvaluate = activePred;
  out.tracker = __el('accuracy-last').textContent;

  // Malformed prediction payload: no crash, no retry timer.
  __fetchHandler = () => Promise.resolve(__json({
    top3: 'nope',
    patterns: { recent_colors: { a: 1 }, color_patterns: 'x' } }));
  await fetchAndRenderPrediction([], target, gameGen, currentGame);
  out.malformedPredActive = activePred;
  out.malformedPredRetry = predRetryTimer;

  // Malformed history payload: no crash, no retry-loop timer.
  __fetchHandler = () => Promise.resolve(__json({ data: { list: [
    { number: 99, issueNumber: 'x' }, null, 'junk',
    { number: 2.5, issueNumber: '20261218000010002' }] } }));
  await fetchData();
  out.malformedHistRetry = predRetryTimer !== null;
  out.malformedHistFetching = isFetching;

  // Prediction resolving after its target was drawn: expired, not
  // displayed as current.
  __fetchHandler = () => Promise.resolve(__json({
    status: 'ok', draws_used: 50, calibrated: false,
    top3: [{ number: 7, score: 0.42 }], patterns: {} }));
  lastIssue = target;
  await fetchAndRenderPrediction([], target, gameGen, currentGame);
  out.expiredPredActive = activePred;
  out.expiredPredIssue = __el('pred-issue').textContent;
  out.expiredPredPattern = __el('pred-pattern').textContent;
  lastIssue = __draws[0].issueNumber;

  out.sanitized = sanitizeDraws([
    { number: 10, issueNumber: '1' },
    { number: '3', issueNumber: '20261218000010002' },
    null, { number: true, issueNumber: '2' },
    { number: 4, issueNumber: 'abc' }]);
  out.nextPeriodRollover = nextPeriod('20261231123459999');
  out.compareRollover =
    comparePeriods('20270101123450001', '20261231123459999');
  out.compareShorter = comparePeriods('999', '1000');

  // Stats generation guard: the older response must not overwrite.
  const statsDeferreds = [];
  __fetchHandler = () => {
    const d = __deferred(); statsDeferreds.push(d); return d.promise;
  };
  const s1 = fetchGlobalStats();
  const s2 = fetchGlobalStats();
  statsDeferreds[1].resolve(__json({ data: {
    total_predictions: 10, number_hit: 4, number_miss: 6,
    color_hit: 5, color_miss: 5, size_hit: 5, size_miss: 5 } }));
  await s2;
  statsDeferreds[0].resolve(__json({ data: {
    total_predictions: 999, number_hit: 999, number_miss: 0,
    color_hit: 0, color_miss: 0, size_hit: 0, size_miss: 0 } }));
  await s1;
  out.statsTotalAfterStale = stats.total;

  // A successful poll cancels a pending retry timer.
  let retryFired = false;
  predRetryTimer = setTimeout(() => { retryFired = true; }, 5);
  __fetchHandler = url => url.includes('/api/history')
    ? Promise.resolve(__json({ data: { list: __draws } }))
    : Promise.resolve(__json({ status: 'insufficient_data' }));
  lastIssue = __draws[0].issueNumber;
  await fetchData();
  await sleep(20);
  out.retryFired = retryFired;
  out.retryTimerAfterSuccess = predRetryTimer;

  // Explicit operator API setting: invalid values are not stored, a
  // valid value is, and Clear removes it. MODEL_API itself only changes
  // on reload.
  __el('api-base-input').value = 'https://user:pass@x.example';
  saveApiBase();
  out.apiSaveRejected = !__store.has('bdg_api_base');
  __el('api-base-input').value = 'https://api.example.com/';
  saveApiBase();
  out.apiSaved = __store.get('bdg_api_base');
  clearApiBase();
  out.apiCleared = !__store.has('bdg_api_base');

  // A stale poll's finally must not clear the new game's isFetching.
  const histDeferreds = [];
  __fetchHandler = url => {
    if (url.includes('/api/history')) {
      const d = __deferred(); histDeferreds.push(d); return d.promise;
    }
    return Promise.resolve(__json({ status: 'insufficient_data' }));
  };
  lastIssue = null;
  const oldPoll = fetchData();
  switchGame('WinGo_3M', { classList: { add() {}, remove() {} } });
  out.histFetches = histDeferreds.length;
  histDeferreds[0].resolve(__json({ data: { list: __draws } }));
  await oldPoll;
  await sleep(5);
  out.fetchingAfterStaleFinally = isFetching;
  histDeferreds[1].resolve(__json({ data: { list: [
    { issueNumber: '20261218000020001', number: 1 }] } }));
  for (let i = 0; i < 50 && isFetching; i++) await sleep(5);
  out.fetchingAfterNewPoll = isFetching;
  out.gameAfterSwitch = currentGame;
  out.gameGenAfterSwitch = gameGen;

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""
        result = run_node(stub + "\n" + "\n".join(scripts) + "\n" + driver)
        self.assertEqual(result["modelApi"], "http://127.0.0.1:8787")
        self.assertTrue(result["fetchUrlsLoopback"])
        self.assertTrue(result["predPending"])
        self.assertTrue(result["pollAdvancedSeq"])
        self.assertTrue(result["stillPending"])
        self.assertFalse(result["predRetryFired"])
        self.assertIsNone(result["predRetryTimer"])
        self.assertTrue(result["appliedAfterPoll"])
        self.assertEqual(result["predNumber"], 7)
        self.assertEqual(result["predNumbers"], [7, 2, 5])
        self.assertEqual(result["predProbabilities"], [42, 31, None])
        self.assertEqual(result["targetPeriod"], "20261218000010002")
        self.assertEqual(result["rowResultsAfterDouble"], 1)
        self.assertIsNone(result["activeAfterEvaluate"])
        self.assertIn("number hit", result["tracker"])
        self.assertIsNone(result["malformedPredActive"])
        self.assertIsNone(result["malformedPredRetry"])
        self.assertTrue(result["malformedHistRetry"])  # backoff retry
        self.assertIsNone(result["expiredPredActive"])
        self.assertEqual(result["expiredPredIssue"], "No prediction")
        self.assertIn("expired", result["expiredPredPattern"])
        self.assertFalse(result["malformedHistFetching"])
        self.assertEqual(result["sanitized"],
                         [{"issueNumber": "20261218000010002", "number": 3}])
        # Date-aware next period preserved across the year rollover.
        self.assertEqual(result["nextPeriodRollover"], "20270101123450001")
        self.assertEqual(result["compareRollover"], 1)
        self.assertEqual(result["compareShorter"], -1)
        self.assertEqual(result["statsTotalAfterStale"], 10)
        self.assertFalse(result["retryFired"])
        self.assertIsNone(result["retryTimerAfterSuccess"])
        self.assertTrue(result["apiSaveRejected"])
        self.assertEqual(result["apiSaved"], "https://api.example.com")
        self.assertTrue(result["apiCleared"])
        self.assertEqual(result["histFetches"], 2)
        self.assertTrue(result["fetchingAfterStaleFinally"])
        self.assertFalse(result["fetchingAfterNewPoll"])
        self.assertEqual(result["gameAfterSwitch"], "WinGo_3M")
        self.assertEqual(result["gameGenAfterSwitch"], 1)


    def test_scoring_keyed_to_prediction_origin_not_mode(self):
        # Regression: accuracy used the mode at evaluation time, so a
        # Direct prediction flipping to Server was never counted (and
        # overwritten by global stats), a Server prediction flipping
        # to Direct inflated local stats, and client-model fallback
        # predictions in Server mode were never counted.
        scripts = re.findall(r"<script>(.*?)</script>", DASHBOARD, re.S)
        stub = r"""
const __elements = {};
function __el(id) {
  if (!__elements[id]) __elements[id] = {
    id, className: '', textContent: '', innerHTML: '', value: '',
    style: {}, classList: { add() {}, remove() {} } };
  return __elements[id];
}
globalThis.document = { getElementById: __el,
  querySelectorAll: () => [], hidden: false, addEventListener: () => {} };
const __store = new Map();
globalThis.localStorage = {
  getItem: k => (__store.has(k) ? __store.get(k) : null),
  setItem: (k, v) => __store.set(k, String(v)),
  removeItem: k => __store.delete(k) };
globalThis.window = { location: { search: '', origin: 'https://x' },
                      BDG_CONFIG: {} };
globalThis.requestAnimationFrame = () => {};
globalThis.setInterval = () => 0;
function __json(payload, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => payload };
}
const __base = '2026121800001';
const __draws = Array.from({ length: 15 }, (_, i) => ({
  issueNumber: __base + String(15 - i).padStart(4, '0'),
  number: (15 - i) % 10 }));
let __historyFetches = 0;
globalThis.fetch = url => {
  url = String(url);
  if (url.includes('/api/history')) {
    __historyFetches++;
    return Promise.resolve(__json({ data: { list: __draws } }));
  }
  if (url.includes('/api/advanced/predict'))
    return Promise.resolve(__json({ status: 'ok', draws_used: 50,
      calibrated: false, top3: [{ number: 7, score: 0.42 }],
      patterns: {} }));
  if (url.includes('/api/stats'))
    return Promise.resolve(__json({ data: {
      total_predictions: 10, number_hit: 4, number_miss: 6,
      color_hit: 5, color_miss: 5, size_hit: 5, size_miss: 5 } }));
  return Promise.reject(new Error('unexpected ' + url));
};
"""
        driver = r"""
(async () => {
  const out = {};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  await sleep(20);  // boot: server history + prediction + stats
  out.bootMode = dataMode;
  out.serverOrigin = activePred && activePred.origin;
  out.globalTotal = stats.total;

  // Server prediction, mode flips to Direct before scoring: must not
  // increment local stats.
  const target = activePred.targetPeriod;
  setDataMode('direct');
  evaluatePrediction(7, target);
  out.clientAfterServerFlip = clientStats.total;

  // Client-model fallback prediction made in Server mode: counted
  // locally, and a later global-stats fetch must not overwrite it.
  setDataMode('server');
  renderClientPrediction(__draws, target, currentGame);
  out.clientOrigin = activePred && activePred.origin;
  evaluatePrediction(activePred.number, target);
  out.clientAfterFallback = clientStats.total;
  await fetchGlobalStats();
  out.displayedServer = String(__el('stat-total').textContent);
  out.labelServer = __el('stat-total-sub').textContent;

  // Direct mode display: local only, labelled as session stats.
  setDataMode('direct');
  renderStats();
  out.displayedDirect = String(__el('stat-total').textContent);
  out.labelDirect = __el('stat-total-sub').textContent;

  // Direct prediction flipping to Server before scoring: still
  // counted locally.
  renderClientPrediction(__draws, target, currentGame);
  const n = activePred.number;
  setDataMode('server');
  evaluatePrediction(n, target);
  out.clientAfterDirectFlip = clientStats.total;

  // Error-retry timer must not fetch while the tab is hidden, and
  // must fetch when visible.
  const before = __historyFetches;
  document.hidden = true;
  scheduleFetchRetry(5);
  await sleep(30);
  out.fetchesWhileHidden = __historyFetches - before;
  out.retryTimerAfterHidden = predRetryTimer;
  clearTimeout(pollTimer); pollTimer = null;
  document.hidden = false;
  scheduleFetchRetry(5);
  await sleep(40);
  out.fetchesWhenVisible = __historyFetches - before;
  clearTimeout(pollTimer); pollTimer = null;

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""
        result = run_node(stub + "\n" + "\n".join(scripts) + "\n" + driver)
        self.assertEqual(result["bootMode"], "server")
        self.assertEqual(result["serverOrigin"], "server")
        self.assertEqual(result["globalTotal"], 10)
        self.assertEqual(result["clientAfterServerFlip"], 0)
        self.assertEqual(result["clientOrigin"], "client")
        self.assertEqual(result["clientAfterFallback"], 1)
        # Global 10 + local client-model 1, not overwritten to 10.
        self.assertEqual(result["displayedServer"], "11")
        self.assertIn("local client-model", result["labelServer"])
        self.assertEqual(result["displayedDirect"], "1")
        self.assertIn("Local accuracy", result["labelDirect"])
        self.assertIn("resets on reload", result["labelDirect"])
        self.assertEqual(result["clientAfterDirectFlip"], 2)
        self.assertEqual(result["fetchesWhileHidden"], 0)
        self.assertIsNone(result["retryTimerAfterHidden"])
        self.assertGreaterEqual(result["fetchesWhenVisible"], 1)


    def _run_dashboard(self, protocol, hostname, config=None, stored=None,
                       handler=None, driver=""):
        """Boot the shipped inline script with a chosen origin/config.

        ``handler`` is JS assigned to __fetchHandler (url -> promise);
        ``driver`` runs inside an async function with ``out``/``sleep``
        defined and must fill ``out`` (printed as JSON).
        """
        scripts = re.findall(r"<script>(.*?)</script>", DASHBOARD, re.S)
        self.assertEqual(len(scripts), 2)
        stub = """
const __elements = {};
function __el(id) {
  if (!__elements[id]) __elements[id] = {
    id, className: '', textContent: '', innerHTML: '', value: '',
    checked: false, style: {}, classList: { add() {}, remove() {} } };
  return __elements[id];
}
globalThis.document = { getElementById: __el,
  querySelectorAll: () => [], hidden: false, addEventListener: () => {} };
const __store = new Map(Object.entries(%s));
globalThis.localStorage = {
  getItem: k => (__store.has(k) ? __store.get(k) : null),
  setItem: (k, v) => __store.set(k, String(v)),
  removeItem: k => __store.delete(k) };
globalThis.location = { protocol: %s, hostname: %s, search: '',
                        origin: %s };
globalThis.window = { location: globalThis.location,
                      BDG_CONFIG: %s };
globalThis.requestAnimationFrame = () => {};
globalThis.setInterval = () => 0;
function __json(payload, ok = true, status = 200) {
  return { ok, status, json: async () => payload };
}
const __draws = [
  { issueNumber: '20261218000010001', number: 3 },
  { issueNumber: '20261218000010000', number: 7 }];
let __fetchHandler = %s;
const __fetchUrls = [];
globalThis.fetch = url => {
  __fetchUrls.push(String(url));
  return __fetchHandler(String(url));
};
""" % (
            json.dumps(stored or {}),
            json.dumps(protocol), json.dumps(hostname),
            json.dumps(f"{protocol}//{hostname}"),
            json.dumps(config or {}),
            handler or """url => {
  if (url.includes('draw.ar-lottery01.com') || url.includes('/api/history'))
    return Promise.resolve(__json({ data: { list: __draws } }));
  return Promise.resolve(__json({ status: 'insufficient_data' }));
}""",
        )
        wrapped = (
            "(async () => {\n  const out = {};\n"
            "  const sleep = ms => new Promise(r => setTimeout(r, ms));\n"
            + driver
            + "\n  console.log(JSON.stringify(out));\n"
              "})().catch(e => { console.error(e); process.exit(1); });")
        return run_node(stub + "\n" + "\n".join(scripts) + "\n" + wrapped)

    def test_explicit_api_base_wiring(self):
        # API_BASE_EXPLICIT is computed once at boot from BDG_CONFIG /
        # stored setting (no boolean injected by the test): it decides
        # MODEL_API and whether an https/LAN origin still goes
        # server-first. Invalid values fail closed to direct-first.
        driver = """
  await sleep(25);  // boot poll settles
  out.explicit = API_BASE_EXPLICIT;
  out.hasExplicit = hasExplicitApiBase();
  out.modelApi = MODEL_API;
  out.mode = dataMode;
  out.firstUrl = __fetchUrls[0] || null;
  clearTimeout(pollTimer); clearTimeout(predRetryTimer);
"""
        scenarios = [
            # (protocol, hostname, config, stored,
            #  explicit, model_api, first_url_prefix, mode)
            ("https:", "example.com", {}, {},
             False, "http://127.0.0.1:8787",
             "https://draw.ar-lottery01.com/", "direct"),
            ("https:", "example.com",
             {"apiBase": "https://api.example.com/base/"}, {},
             True, "https://api.example.com/base",
             "https://api.example.com/base/api/history", "server"),
            ("https:", "example.com", {},
             {"bdg_api_base": "https://stored.example"},
             True, "https://stored.example",
             "https://stored.example/api/history", "server"),
            # Invalid config falls through to a valid stored value.
            ("https:", "example.com",
             {"apiBase": "https://user:pass@x.example"},
             {"bdg_api_base": "https://stored.example"},
             True, "https://stored.example",
             "https://stored.example/api/history", "server"),
            # Nothing valid configured: not explicit, direct-first.
            ("https:", "example.com",
             {"apiBase": "https://user:pass@x.example"},
             {"bdg_api_base": "javascript:alert(1)"},
             False, "http://127.0.0.1:8787",
             "https://draw.ar-lottery01.com/", "direct"),
            ("http:", "192.168.1.5", {}, {},
             False, "http://127.0.0.1:8787",
             "https://draw.ar-lottery01.com/", "direct"),
            ("http:", "127.0.0.2", {}, {},
             False, "http://127.0.0.1:8787",
             "http://127.0.0.1:8787/api/history", "server"),
            ("http:", "localhost.", {}, {},
             False, "http://127.0.0.1:8787",
             "http://127.0.0.1:8787/api/history", "server"),
        ]
        for protocol, hostname, config, stored, explicit, model, \
                first_prefix, mode in scenarios:
            with self.subTest(protocol=protocol, hostname=hostname,
                              config=config, stored=stored):
                result = self._run_dashboard(
                    protocol, hostname, config=config, stored=stored,
                    driver=driver)
                self.assertEqual(result["explicit"], explicit)
                self.assertEqual(result["hasExplicit"], explicit)
                self.assertEqual(result["modelApi"], model)
                self.assertTrue(
                    result["firstUrl"].startswith(first_prefix),
                    result["firstUrl"])
                self.assertEqual(result["mode"], mode)

    def test_fetch_data_mode_order_errors_and_stickiness(self):
        # fetchData integration on an https origin: direct first, both
        # failures composed into the status line with the prediction
        # cleared; then a direct success sticks, a direct failure
        # falls back to the server in the same poll, and the proved
        # server mode goes first on the next poll.
        handler = """url => {
  if (url.includes('draw.ar-lottery01.com'))
    return Promise.resolve(__json({}, false, 403));
  if (url.includes('/api/history'))
    return Promise.reject(new TypeError('Failed to fetch'));
  return Promise.resolve(__json({ status: 'insufficient_data' }));
}"""
        driver = r"""
  const kinds = () => __fetchUrls
    .filter(u => u.includes('draw.ar-lottery01.com') ||
                 u.includes('/api/history'))
    .map(u => u.includes('draw.ar-lottery01.com') ? 'direct' : 'server');
  await sleep(25);  // boot poll: both modes fail
  out.bootKinds = kinds();
  out.bootMode = dataMode;
  out.conn = __el('conn-txt').textContent;
  out.connDot = __el('conn-dot').className;
  out.predIssue = __el('pred-issue').textContent;
  out.predPattern = __el('pred-pattern').textContent;
  out.activePred = activePred;
  out.isFetching = isFetching;
  out.retryScheduled = predRetryTimer !== null;
  out.backoff = pollBackoffMs;

  // Direct recovers: tried first (undecided order), then sticks.
  clearTimeout(predRetryTimer); predRetryTimer = null;
  __fetchHandler = url => {
    if (url.includes('draw.ar-lottery01.com') ||
        url.includes('/api/history'))
      return Promise.resolve(__json({ data: { list: __draws } }));
    return Promise.resolve(__json({ status: 'insufficient_data' }));
  };
  await fetchData(); await sleep(10);
  out.afterDirectKinds = kinds();
  out.afterDirectMode = dataMode;

  // Direct now fails deterministically (403, no retry): the server
  // is tried in the same poll and becomes the proved mode.
  __fetchHandler = url => {
    if (url.includes('draw.ar-lottery01.com'))
      return Promise.resolve(__json({}, false, 403));
    if (url.includes('/api/history'))
      return Promise.resolve(__json({ data: { list: __draws } }));
    return Promise.resolve(__json({ status: 'insufficient_data' }));
  };
  await fetchData(); await sleep(10);
  out.afterFallbackKinds = kinds();
  out.afterFallbackMode = dataMode;

  // Proved server mode goes first; direct is not tried at all.
  __fetchHandler = url => {
    if (url.includes('draw.ar-lottery01.com') ||
        url.includes('/api/history'))
      return Promise.resolve(__json({ data: { list: __draws } }));
    return Promise.resolve(__json({ status: 'insufficient_data' }));
  };
  await fetchData(); await sleep(10);
  out.finalKinds = kinds();
  out.finalMode = dataMode;
  clearTimeout(pollTimer); clearTimeout(predRetryTimer);
"""
        result = self._run_dashboard(
            "https:", "example.com", handler=handler, driver=driver)
        self.assertEqual(result["bootKinds"], ["direct", "server"])
        self.assertIsNone(result["bootMode"])
        self.assertEqual(
            result["conn"],
            "Direct: HTTP 403 · "
            "Server: unreachable (network/CORS blocked)")
        self.assertIn("err", result["connDot"])
        self.assertEqual(result["predIssue"], "No prediction")
        self.assertIn(result["conn"], result["predPattern"])
        self.assertIsNone(result["activePred"])
        self.assertFalse(result["isFetching"])
        self.assertTrue(result["retryScheduled"])
        self.assertEqual(result["backoff"], 5000)
        self.assertEqual(result["afterDirectKinds"],
                         ["direct", "server", "direct"])
        self.assertEqual(result["afterDirectMode"], "direct")
        self.assertEqual(result["afterFallbackKinds"],
                         ["direct", "server", "direct", "direct", "server"])
        self.assertEqual(result["afterFallbackMode"], "server")
        self.assertEqual(
            result["finalKinds"],
            ["direct", "server", "direct", "direct", "server", "server"])
        self.assertEqual(result["finalMode"], "server")


@unittest.skipUnless(shutil.which("node"), "node not available")
class DirectModeTests(unittest.TestCase):
    """Standalone/phone mode: direct fetch parsing, local history,
    client predictor, mode selection and poll intervals."""

    def _script(self, driver):
        consts = []
        for name in ("DIRECT_GAMES", "HISTORY_CAP", "MIN_CLIENT_DRAWS",
                     "MAX_PAYLOAD_DRAWS", "FETCHED_LATEST_SLACK",
                     "SIZE_MAP", "COLOR_MAP", "COLOR_FULL_MAP"):
            m = re.search(rf"const {name}\s*= .*?;", DASHBOARD, re.S)
            assert m, name
            consts.append(m.group(0))
        funcs = []
        for name in ("escapeHtml", "normalisePeriod", "comparePeriods",
                     "nextPeriod", "validPeriod", "validDrawNumber",
                     "sanitizeDraws", "directHistoryUrl",
                     "parseDirectPayload", "prevPeriod", "mergeDrawHistory",
                     "dropBeyondFetched", "consecutiveDraws",
                     "historyStorageKey",
                     "loadStoredDraws", "saveStoredDraws", "clientPredict",
                     "chooseDataMode", "pollIntervalMs",
                     "isLoopbackHostname", "originPrefersDirect",
                     "dataModeOrder", "describeFetchError",
                     "composeFetchError", "fetchWithTimeout",
                     "fetchDirectOnce", "isRetryableDirectError",
                     "fetchDirectHistory"):
            code = extract_js(DASHBOARD, f"function {name}")
            if name in ("fetchWithTimeout", "fetchDirectOnce",
                        "fetchDirectHistory"):
                code = "async " + code  # extractor drops the async prefix
            funcs.append(code)
        stub = """
const __store = new Map();
globalThis.localStorage = {
  getItem: k => (__store.has(k) ? __store.get(k) : null),
  setItem: (k, v) => __store.set(k, String(v)),
  removeItem: k => __store.delete(k) };
"""
        return stub + "\n".join(consts + funcs) + "\n" + driver

    def test_direct_url_allowlist_and_payload_parsing(self):
        out = run_node(self._script(r"""
const payload = { data: { list: [
  { issueNumber: '20261218100050977', number: '7', color: '<script>' },
  { issueNumber: '20261218100050976', number: 0 },
  { issueNumber: 'bad', number: 3 },
  { issueNumber: '20261218100050975', number: 99 },
  null, 'junk'] } };
console.log(JSON.stringify({
  url30: directHistoryUrl('WinGo_30S', 1700000000000),
  urlEvil: directHistoryUrl('../../etc'),
  urlNull: directHistoryUrl(null),
  parsed: parseDirectPayload(payload),
  parsedBad: parseDirectPayload({ data: { list: 'x' } }),
  parsedNull: parseDirectPayload(null),
  escaped: escapeHtml('<img src=x onerror=alert(1)>'),
}));"""))
        self.assertEqual(
            out["url30"],
            "https://draw.ar-lottery01.com/WinGo/WinGo_30S/"
            "GetHistoryIssuePage.json?pageNo=1&pageSize=10&ts=1700000000000")
        self.assertIsNone(out["urlEvil"])
        self.assertIsNone(out["urlNull"])
        self.assertEqual(out["parsed"], [
            {"issueNumber": "20261218100050977", "number": 7},
            {"issueNumber": "20261218100050976", "number": 0}])
        self.assertEqual(out["parsedBad"], [])
        self.assertEqual(out["parsedNull"], [])
        self.assertNotIn("<img", out["escaped"])

    def test_merge_dedupe_conflict_cap_and_storage(self):
        out = run_node(self._script(r"""
const base = '20261218100050';
const mk = (seq, n) => ({ issueNumber: base + String(seq).padStart(3, '0'),
                          number: n });
const existing = [mk(792, 8), mk(791, 8), mk(790, 4)];
const incoming = [mk(794, 1), mk(793, 2), mk(792, 9)]; // 792 conflicts
const merged = mergeDrawHistory(existing, incoming, 500);
const capped = mergeDrawHistory([], Array.from({length: 600},
  (_, i) => mk(i, i % 10)), 500);
saveStoredDraws('WinGo_30S', merged);
saveStoredDraws('evil', merged);
console.log(JSON.stringify({
  merged,
  cappedLen: capped.length,
  cappedNewest: capped[0].issueNumber,
  stored: loadStoredDraws('WinGo_30S'),
  storedEvil: loadStoredDraws('evil'),
  key: historyStorageKey('WinGo_1M'),
  prevRollover: prevPeriod('20270101123450001'),
  consecutive: consecutiveDraws([mk(795,1), mk(794,2), mk(792,8)]).length,
}));"""))
        # Freshly fetched wins the 792 conflict (9, not stored 8): a
        # stored entry must never veto fresher data.
        self.assertEqual([d["number"] for d in out["merged"]], [1, 2, 9, 8, 4])
        self.assertEqual(out["cappedLen"], 500)
        self.assertTrue(out["cappedNewest"].endswith("599"))
        self.assertEqual(out["stored"], out["merged"])
        self.assertEqual(out["storedEvil"], [])
        self.assertEqual(out["key"], "bdg_draws_WinGo_1M")
        self.assertEqual(out["prevRollover"], "20261231123459999")
        self.assertEqual(out["consecutive"], 2)

    def test_bogus_future_period_cannot_wedge(self):
        # Regression: one far-future/bogus period used to become the
        # permanent latest draw (stored, existing-wins merge), wedging
        # the dashboard across reloads and polluting Server mode.
        out = run_node(self._script(r"""
const now = Date.UTC(2026, 11, 18, 12, 0, 0);
const base = '20261218100050';
const mk = (seq, n) => ({ issueNumber: base + String(seq).padStart(3, '0'),
                          number: n });
const fetched = [mk(794, 1), mk(793, 2), mk(792, 9)];
// Stored history poisoned ahead of the fetch, plus a stale conflict.
const stored = [mk(900, 5), mk(796, 6), mk(795, 7), mk(792, 8), mk(791, 8)];
const reconciled = mergeDrawHistory(dropBeyondFetched(stored, fetched),
                                    fetched);
const huge = Array.from({ length: 5000 }, (_, i) => mk(100 + (i % 800), 1));
console.log(JSON.stringify({
  validToday: validPeriod('20261218100050977', now),
  validTomorrow: validPeriod('20261219100050001', now),
  future: validPeriod('20990101100050001', now),
  dayAfterTomorrow: validPeriod('20261220100050001', now),
  bareDigits: validPeriod('99999999999999999', now),
  seqZero: validPeriod('20261218100050000', now),
  feb30: validPeriod('20260230100050001', now),
  short: validPeriod('2026121810005', now),
  sanitizedBogus: sanitizeDraws([
    { issueNumber: '20990101100050001', number: 5 },
    { issueNumber: '9'.repeat(100000), number: 5 },
    mk(794, 1)]),
  cappedPayload: sanitizeDraws(huge).length,
  reconciled,
  latest: reconciled[0].issueNumber,
}));"""))
        self.assertTrue(out["validToday"])
        self.assertTrue(out["validTomorrow"])  # timezone slack
        for key in ("future", "dayAfterTomorrow", "bareDigits", "seqZero",
                    "feb30", "short"):
            self.assertFalse(out[key], key)
        self.assertEqual(len(out["sanitizedBogus"]), 1)
        self.assertLessEqual(out["cappedPayload"], 1000)
        # 900 (far ahead) dropped; 795/796 within slack of fetched
        # latest 794 kept; fetched 792=9 corrects stored 792=8.
        self.assertEqual([d["number"] for d in out["reconciled"]],
                         [6, 7, 1, 2, 9, 8])
        self.assertTrue(out["latest"].endswith("796"))

    def test_client_predictor_deterministic_and_honest(self):
        out = run_node(self._script(r"""
const base = '20261218100050';
const nums = [7,7,7,0,2,4,7,9,8,6,1,3,5,7,2,9,0,4,6,8];
const draws = nums.map((n, i) => ({
  issueNumber: base + String(900 - i).padStart(3, '0'), number: n }));
const a = clientPredict(draws);
const b = clientPredict(draws);
const few = clientPredict(draws.slice(0, 5));
const gapped = clientPredict(draws.filter((_, i) => i !== 3));
console.log(JSON.stringify({ a, same: JSON.stringify(a) === JSON.stringify(b),
                             few, gappedDraws: gapped.drawsUsed }));"""))
        self.assertTrue(out["same"])
        self.assertEqual(out["a"]["status"], "ok")
        self.assertFalse(out["a"]["calibrated"])
        self.assertEqual(len(out["a"]["top3"]), 3)
        self.assertEqual(len({x["number"] for x in out["a"]["top3"]}), 3)
        for entry in out["a"]["top3"]:
            self.assertIn(entry["number"], range(10))
            self.assertGreaterEqual(entry["score"], 0)
            self.assertLessEqual(entry["score"], 1)
        self.assertEqual(out["few"]["status"], "insufficient_data")
        self.assertEqual(out["few"]["top3"], [])
        # Gap after 3 newest draws: only the consecutive run is used.
        self.assertEqual(out["gappedDraws"], 3)
        self.assertNotIn("Math.random", DASHBOARD)

    def test_mode_selection_and_poll_intervals(self):
        out = run_node(self._script(r"""
console.log(JSON.stringify({
  serverFirst: chooseDataMode(null, true, false),
  fallback: chooseDataMode(null, false, true),
  bothFail: chooseDataMode(null, false, false),
  directSticks: chooseDataMode('direct', true, true),
  directFailsBack: chooseDataMode('direct', true, false),
  intervals: ['WinGo_30S','WinGo_1M','WinGo_3M','WinGo_5M','x']
    .map(pollIntervalMs),
}));"""))
        self.assertEqual(out["serverFirst"], "server")
        self.assertEqual(out["fallback"], "direct")
        self.assertEqual(out["bothFail"], "server")
        self.assertEqual(out["directSticks"], "direct")
        self.assertEqual(out["directFailsBack"], "server")
        self.assertEqual(out["intervals"], [12000, 20000, 30000, 45000, 20000])

    def test_origin_mode_order(self):
        # Regression: from https/file origins the dashboard tried the
        # loopback API first (mixed-content/private-network blocked,
        # slow timeout) and showed a bare "API Error" for every mode.
        out = run_node(self._script(r"""
console.log(JSON.stringify({
  httpsHosted: dataModeOrder(null, 'https:', 'example.com', false),
  httpsLocalhost: dataModeOrder(null, 'https:', 'localhost', false),
  httpLoopback: dataModeOrder(null, 'http:', '127.0.0.1', false),
  httpLocalhost: dataModeOrder(null, 'http:', 'localhost', false),
  httpLan: dataModeOrder(null, 'http:', '192.168.1.5', false),
  fileOrigin: dataModeOrder(null, 'file:', '', false),
  explicitHttps: dataModeOrder(null, 'https:', 'example.com', true),
  explicitFile: dataModeOrder(null, 'file:', '', true),
  directSticks: dataModeOrder('direct', 'http:', '127.0.0.1', false),
  serverSticks: dataModeOrder('server', 'https:', 'example.com', false),
  httpLoopbackRange: dataModeOrder(null, 'http:', '127.0.0.2', false),
  httpLocalhostDot: dataModeOrder(null, 'http:', 'localhost.', false),
  httpZero: dataModeOrder(null, 'http:', '0.0.0.0', false),
  httpsLoopbackRange: dataModeOrder(null, 'https:', '127.5.0.9', false),
  httpOutsideRange: dataModeOrder(null, 'http:', '128.0.0.1', false),
  loopbackTrue: ['localhost', 'localhost.', 'app.localhost',
              'app.localhost.', 'deep.app.localhost', 'LOCALHOST',
              'App.LocalHost', '127.0.0.1', '127.0.0.2', '127.1.2.3',
              '127.255.255.254', '127.0.0.1.', '0.0.0.0', '::1', '[::1]']
    .map(isLoopbackHostname),
  loopbackFalse: ['example.com', '127.0.0.1.evil.com',
              'evil-localhost.com', 'localhost.evil.com', '128.0.0.1',
              '126.255.255.255', '127.0.0.256', '127.0.0', '127.0.0.1.2',
              '127..0.1', '127.00.0.1', '127.0.0.01', '0.0.0.1',
              '0.0.0.0.0', '::2', '::', '[::1', '::1]', '.localhost',
              'a..localhost', '-app.localhost', 'app-.localhost',
              'localhost..', '', null, undefined]
    .map(isLoopbackHostname),
}));"""))
        self.assertEqual(out["httpsHosted"], ["direct", "server"])
        self.assertEqual(out["httpsLocalhost"], ["server", "direct"])
        self.assertEqual(out["httpLoopback"], ["server", "direct"])
        self.assertEqual(out["httpLocalhost"], ["server", "direct"])
        self.assertEqual(out["httpLan"], ["direct", "server"])
        self.assertEqual(out["fileOrigin"], ["direct", "server"])
        # Explicitly configured API base keeps server-first anywhere.
        self.assertEqual(out["explicitHttps"], ["server", "direct"])
        self.assertEqual(out["explicitFile"], ["server", "direct"])
        self.assertEqual(out["directSticks"], ["direct", "server"])
        self.assertEqual(out["serverSticks"], ["server", "direct"])
        # Trailing-dot localhost, the full 127/8 range and 0.0.0.0 are
        # loopback origins: the local server model goes first there.
        self.assertEqual(out["httpLoopbackRange"], ["server", "direct"])
        self.assertEqual(out["httpLocalhostDot"], ["server", "direct"])
        self.assertEqual(out["httpZero"], ["server", "direct"])
        self.assertEqual(out["httpsLoopbackRange"], ["server", "direct"])
        self.assertEqual(out["httpOutsideRange"], ["direct", "server"])
        self.assertEqual(out["loopbackTrue"], [True] * 15)
        self.assertEqual(out["loopbackFalse"], [False] * 26)

    def test_direct_url_shape_all_games(self):
        out = run_node(self._script(r"""
console.log(JSON.stringify({
  urls: DIRECT_GAMES.map(g => directHistoryUrl(g, 123456789)),
  badTs: directHistoryUrl('WinGo_1M', 'x'),
}));"""))
        for game, url in zip(
                ("WinGo_30S", "WinGo_1M", "WinGo_3M", "WinGo_5M"),
                out["urls"]):
            self.assertEqual(
                url,
                f"https://draw.ar-lottery01.com/WinGo/{game}/"
                "GetHistoryIssuePage.json?pageNo=1&pageSize=10&ts=123456789")
        self.assertRegex(out["badTs"], r"pageSize=10&ts=\d+$")

    def test_error_message_composition(self):
        out = run_node(self._script(r"""
const abort = new Error('aborted'); abort.name = 'AbortError';
console.log(JSON.stringify({
  both: composeFetchError({ direct: new Error('HTTP 403'),
                            server: new TypeError('Failed to fetch') }),
  directOnly: composeFetchError({ direct: abort }),
  serverOnly: composeFetchError({ server: new Error('HTTP 502') }),
  empty: composeFetchError({}),
  nullish: composeFetchError(null),
  long: describeFetchError(new Error('x'.repeat(200))).length,
}));"""))
        self.assertEqual(
            out["both"],
            "Direct: HTTP 403 · Server: unreachable (network/CORS blocked)")
        self.assertEqual(out["directOnly"], "Direct: timeout")
        self.assertEqual(out["serverOnly"], "Server: HTTP 502")
        self.assertEqual(out["empty"], "history unavailable")
        self.assertEqual(out["nullish"], "history unavailable")
        self.assertLessEqual(out["long"], 80)
        # The bare, undiagnosable status is gone.
        self.assertNotIn("setConn('err', 'API Error')", DASHBOARD)

    def test_direct_retry_once(self):
        # Exactly one retry, and only for transient failures (network,
        # HTTP 5xx). Deterministic failures (4xx incl. 403, no usable
        # draws, unknown game) and timeouts/aborts surface at once:
        # retrying them immediately cannot succeed and a timed-out
        # poll would otherwise hang for 2x the fetch budget.
        out = run_node(self._script(r"""
(async () => {
  let calls = 0; const attempts = [];
  const flaky = async (game, i) => {
    calls++; attempts.push(i);
    if (calls === 1) throw new TypeError('Failed to fetch');
    return [{ issueNumber: '20261218100050977', number: 7 }];
  };
  const recovered = await fetchDirectHistory('WinGo_30S', flaky);
  let okCalls = 0;
  const okFirst = async () => { okCalls++; return [{n: 1}]; };
  await fetchDirectHistory('WinGo_30S', okFirst);

  const named = (name, message) => {
    const e = new Error(message); e.name = name; return e;
  };
  const withStatus = status => {
    const e = new Error('HTTP ' + status); e.status = status; return e;
  };
  const noUsable = new Error('no usable draws returned');
  noUsable.code = 'no_usable_draws';
  const classes = {
    network: () => new TypeError('Failed to fetch'),
    http500: () => new Error('HTTP 500'),
    http503: () => withStatus(503),
    http599: () => new Error('HTTP 599'),
    generic: () => new Error('boom'),
    http400: () => new Error('HTTP 400'),
    http403: () => new Error('HTTP 403'),
    http403Status: () => withStatus(403),
    http404: () => new Error('HTTP 404'),
    http429: () => new Error('HTTP 429'),
    abort: () => named('AbortError', 'aborted'),
    timeout: () => named('TimeoutError', 'timed out'),
    noUsableMsg: () => new Error('no usable draws returned'),
    noUsableCode: () => noUsable,
    unknownGame: () => new Error('unknown game'),
  };
  const counts = {}, messages = {}, retryable = {};
  for (const [name, make] of Object.entries(classes)) {
    let n = 0;
    retryable[name] = isRetryableDirectError(make());
    try {
      await fetchDirectHistory('WinGo_30S',
        async () => { n++; throw make(); });
    } catch (e) { messages[name] = e.message; }
    counts[name] = n;
  }
  console.log(JSON.stringify({ recovered, calls, attempts, okCalls,
                               counts, messages, retryable }));
})();"""))
        self.assertEqual(out["recovered"],
                         [{"issueNumber": "20261218100050977", "number": 7}])
        self.assertEqual(out["calls"], 2)       # exactly one retry
        self.assertEqual(out["attempts"], [0, 1])  # fresh ts per attempt
        self.assertEqual(out["okCalls"], 1)     # no retry on success
        for name in ("network", "http500", "http503", "http599", "generic"):
            self.assertEqual(out["counts"][name], 2, name)
            self.assertTrue(out["retryable"][name], name)
        for name in ("http400", "http403", "http403Status", "http404",
                     "http429", "abort", "timeout", "noUsableMsg",
                     "noUsableCode", "unknownGame"):
            self.assertEqual(out["counts"][name], 1, name)
            self.assertFalse(out["retryable"][name], name)
        self.assertEqual(out["messages"]["http403"], "HTTP 403")

    def test_fetch_direct_once_ts_and_status_mapping(self):
        # fetchDirectOnce itself (not an injected attemptFn): the ts
        # cache-buster advances with the attempt index, HTTP status is
        # carried on the error, and empty/invalid payloads map to the
        # no-usable-draws error the retry classifier keys on.
        out = run_node(self._script(r"""
(async () => {
  const urls = [];
  let queue = [];
  globalThis.fetch = async url => {
    urls.push(String(url));
    const next = queue.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  const res = (status, payload) => ({
    ok: status >= 200 && status < 300, status,
    json: async () => payload });
  const drawsPayload = { data: { list: [
    { issueNumber: '20261218100050977', number: '7' },
    { issueNumber: '20261218100050976', number: 0 }] } };
  const capture = async promise => {
    try { return { draws: await promise }; }
    catch (e) {
      return { message: e.message, status: e.status ?? null,
               code: e.code ?? null, name: e.name };
    }
  };
  const realNow = Date.now;
  Date.now = () => 1797681600000;
  let first, second, forbidden, unavailable, empty, badJson, unknown;
  let abortCalls = 0, retryCalls = 0;
  try {
    queue = [res(200, drawsPayload), res(200, drawsPayload)];
    first = await capture(fetchDirectOnce('WinGo_30S', 0));
    second = await capture(fetchDirectOnce('WinGo_30S', 1));
    queue = [res(403, {})];
    forbidden = await capture(fetchDirectOnce('WinGo_30S', 0));
    queue = [res(503, {})];
    unavailable = await capture(fetchDirectOnce('WinGo_30S', 0));
    queue = [res(200, { data: { list: [] } })];
    empty = await capture(fetchDirectOnce('WinGo_30S', 0));
    queue = [{ ok: true, status: 200,
               json: async () => { throw new Error('bad json'); } }];
    badJson = await capture(fetchDirectOnce('WinGo_30S', 0));
    const urlsBeforeUnknown = urls.length;
    unknown = await capture(fetchDirectOnce('evil', 0));
    unknown.fetched = urls.length - urlsBeforeUnknown;

    // Through fetchDirectHistory with the real attempt function: a
    // timeout is not retried, a 503 is retried once and recovers.
    const abort = new Error('aborted'); abort.name = 'AbortError';
    globalThis.fetch = async () => { abortCalls++; throw abort; };
    await capture(fetchDirectHistory('WinGo_30S'));
    queue = [res(503, {}), res(200, drawsPayload)];
    globalThis.fetch = async url => {
      retryCalls++; urls.push(String(url)); return queue.shift();
    };
    var recovered = await capture(fetchDirectHistory('WinGo_30S'));
  } finally { Date.now = realNow; }
  console.log(JSON.stringify({ urls, first, second, forbidden,
    unavailable, empty, badJson, unknown, abortCalls, retryCalls,
    recovered }));
})();"""))
        self.assertTrue(out["urls"][0].endswith("ts=1797681600000"))
        self.assertTrue(out["urls"][1].endswith("ts=1797681600001"))
        self.assertEqual(out["first"]["draws"], [
            {"issueNumber": "20261218100050977", "number": 7},
            {"issueNumber": "20261218100050976", "number": 0}])
        self.assertEqual(out["forbidden"]["message"], "HTTP 403")
        self.assertEqual(out["forbidden"]["status"], 403)
        self.assertEqual(out["unavailable"]["status"], 503)
        self.assertEqual(out["empty"]["message"], "no usable draws returned")
        self.assertEqual(out["empty"]["code"], "no_usable_draws")
        self.assertEqual(out["badJson"]["code"], "no_usable_draws")
        self.assertEqual(out["unknown"]["message"], "unknown game")
        self.assertEqual(out["unknown"]["fetched"], 0)
        self.assertEqual(out["abortCalls"], 1)
        self.assertEqual(out["retryCalls"], 2)
        self.assertEqual(len(out["recovered"]["draws"]), 2)

    def test_direct_mode_markers_and_no_api_param(self):
        self.assertIn('id="mode-indicator"', DASHBOARD)
        self.assertIn("draw.ar-lottery01.com/WinGo/", DASHBOARD)
        self.assertIn("function renderClientPrediction", DASHBOARD)
        self.assertIn("simplified client model (uncalibrated)", DASHBOARD)
        self.assertNotIn("URLSearchParams", DASHBOARD)
        self.assertNotIn("location.search", DASHBOARD)
        self.assertNotIn("setInterval(fetchData, 3000)", DASHBOARD)

class FrontendServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = start_frontend.create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, path, method="GET", host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host} if host is not None else {}
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, resp.getheader("Content-Type"), body

    def test_allowlisted_paths_served(self):
        for path in ("/", "/dashboard.html"):
            status, ctype, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn("text/html", ctype)
            self.assertIn(b"No prediction", body)  # the real dashboard
        status, ctype, body = self.request("/dashboard.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", ctype)
        self.assertTrue(body)

    def test_everything_else_is_404(self):
        for path in ("/start_frontend.py", "/config.py", "/.env",
                     "/startup_config.json", "/assets/js/app.js",
                     "/dashboard.html/extra", "/favicon.ico", "/logs/",
                     "/%2e%2e/.env", "/..%2f.env",
                     "/DASHBOARD.HTML"):
            status, _, _ = self.request(path)
            self.assertEqual(status, 404, path)

    def test_head_and_method_not_allowed(self):
        status, _, body = self.request("/dashboard.html", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        status, _, _ = self.request("/dashboard.html", method="POST")
        self.assertEqual(status, 405)

    def test_host_header_check(self):
        self.assertEqual(self.request("/", host="evil.example")[0], 403)
        self.assertEqual(self.request("/", host="127.0.0.1.evil.example")[0], 403)
        self.assertEqual(self.request("/", host=f"localhost:{self.port}")[0], 200)
        self.assertEqual(self.request("/", host=f"127.0.0.1:{self.port}")[0], 200)
        self.assertEqual(self.request("/", host="[::1]")[0], 200)

    def test_host_header_allowed_unit(self):
        allowed = start_frontend.host_header_allowed
        self.assertTrue(allowed("dashboard.localhost:8000", "127.0.0.1"))
        self.assertTrue(allowed("192.168.1.5:8000", "192.168.1.5"))
        self.assertFalse(allowed("192.168.1.6:8000", "192.168.1.5"))
        self.assertFalse(allowed("", "127.0.0.1"))
        self.assertFalse(allowed(None, "127.0.0.1"))
        self.assertFalse(allowed("evil.example/path", "127.0.0.1"))

    def test_non_loopback_bind_refused_without_flag(self):
        for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
            with self.assertRaises(ValueError, msg=host):
                start_frontend.create_server(host, 0)
        # With the explicit flag the host validates (no bind needed here).
        self.assertEqual(
            start_frontend.validate_bind_host("0.0.0.0", True), "0.0.0.0")
        self.assertTrue(start_frontend.is_loopback_host("::1"))
        self.assertTrue(start_frontend.is_loopback_host("localhost"))
        self.assertFalse(start_frontend.is_loopback_host("0.0.0.0"))

    def test_main_refuses_non_loopback(self):
        with self.assertRaises(SystemExit) as ctx:
            start_frontend.main(["--host", "0.0.0.0", "--no-open"])
        self.assertNotEqual(ctx.exception.code, 0)


@unittest.skipUnless(shutil.which("node"), "node not available")
class NodeSyntaxTests(unittest.TestCase):

    def test_dashboard_inline_script_parses(self):
        scripts = re.findall(r"<script>(.*?)</script>", DASHBOARD, re.S)
        self.assertEqual(len(scripts), 2)  # BDG_CONFIG injection + main
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write("\n".join(scripts))
            name = fh.name
        try:
            proc = subprocess.run(["node", "--check", name],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
