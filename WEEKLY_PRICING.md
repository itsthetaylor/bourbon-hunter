# Weekly pricing on Railway

**Status: ready, not switched on.** Nothing in this repository schedules anything.
It starts only when you create the service below.

What each run does: `python pipeline.py` looks up every active bottle on its
saved listing pages and adds one `price_history` row per priced bottle. It uses
no SerpApi searches. A dry run on 2026-12-22 priced 35 of 38 bottles in under
two minutes.

## Before you switch it on

1. Merge `dashboard` into `master`. The version on `master` today has no request
   timeouts, so one stuck page could hang a run and block every later one.
2. Optional check from your PC. This writes nothing:

   ```powershell
   venv\Scripts\python pipeline.py --dry-run
   ```

## Switch it on (Railway dashboard)

Start with an **empty** service so nothing runs before it is configured.

1. Open your Railway project. Click **+ New** (or **Create**), then **Empty Service**.
2. Rename it `weekly-pricing`.
3. **Variables** tab: add `DATABASE_URL` with the value `${{Postgres.DATABASE_URL}}`.
   Replace `Postgres` with the exact name of your database service if it differs.
   No other variables are needed.
4. **Settings** tab:
   - **Custom Start Command:** `python pipeline.py`
     (without this it would start the website from the `Procfile`)
   - **Cron Schedule:** `0 11 * * 1`
     (Mondays 11:00 UTC: 5am Central in winter, 6am in summer)
   - **Restart Policy:** `Never`
5. **Settings → Source:** connect this GitHub repository, branch `master`.
6. Click **Deploy** to apply the staged changes.

Railway's labels may differ slightly from these.

## Check the first run

- The service's **Cron Runs** tab shows each run; open it to read the log.
- With the Railway command line installed, you can start one immediately.
  This is a real run and saves prices:

  ```powershell
  railway cron run --service weekly-pricing
  ```

- A good log ends with `Priced 35 of 38 bottles; 0 failed.` (your numbers will vary).
- The run is marked failed if any bottle errors or nothing at all gets a price.

## Switch it off

Delete the `weekly-pricing` service. Clearing only the schedule would still run
it once on the next deploy.

## Worth knowing

- **Blocked sites.** The Whisky Exchange, Whiskybase and Wine-Searcher block
  scripts and are skipped. Retailers may block Railway's servers more than your
  home connection, so compare the first run with your dry run.
- **Swings.** If a source fails one week, that bottle's median comes from fewer
  sources and can jump. Cards show "limited data" when only one remains.
- **Failures are quiet.** Look at the Cron Runs tab now and then. The "priced"
  date on each card also shows if runs have stopped.
- **Schema.** `pipeline.py` applies the app's add-if-missing table statements at
  startup. They are all applied already; this work adds none.
- **Cost.** This is a short job once a week. Check Railway's current pricing for
  what a second service adds.
