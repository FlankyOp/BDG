# TODO

## Manual (owner)
- [ ] Rotate the previously committed Discord webhook in Discord; set the
      new value only in `.env` / platform variables.
- [ ] Enable GitHub secret scanning + push protection.
- [ ] Review Firebase security rules for Firestore/RTDB.
- [ ] Deploy the Firestore composite index (`firebase deploy --only
      firestore:indexes`) and backfill legacy docs (`period_num`,
      `game_code`) per bdg_predictor/README.md.
- [ ] Decide the one deployment target (Docker/Render, Railway, or
      Netlify-static) and delete the unused configs.

## Code
- [ ] Run the backtest on large real history; only then discuss calibration.
- [x] Auto-betting removed entirely: BDG is read-only (collector,
      predictions, dashboard, alerts). No bet-placement code remains.
- [ ] Add structured logging + a health endpoint check in deployment.
