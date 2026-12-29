# Public deployment (free tier)

```
GitHub Actions (every ~30 min)          MongoDB Atlas M0        Render free         Vercel Hobby
scripts/cron_sweep.py          ──────▶  published data   ◀────  read-only API ◀───  frontend
SQLite in the Actions cache             + daily backup          GET only            /backend/* proxy
```

- **Working database.** Each run restores `data/pipeline.db` from the Actions cache, does one
  sweep, and saves it back. The pipeline itself is unchanged and still SQLite.
- **Atlas** holds what the site reads (`pipeline.publish.exporter`) and a daily backup of the
  history. If the cache is lost, the next run restores that backup. If backups exist but
  can't be read, the run fails rather than starting over.
- **Render** runs `pipeline.publicapi`: GET routes only, no pipeline code, a read-only
  database user.
- **Vercel** builds the frontend with `API_ORIGIN` set, which switches it to read-only and
  proxies `/backend/*` to Render through the CDN cache.

Not on the public site: the paper trader, LLM ranking and deep dives, intraday candles, live
quotes and search trends. They still work locally.

## Setup

### 1. Atlas

1. Create a free M0 cluster in the region nearest Render's Oregon region (AWS `us-west-2`).
2. **Database Access**: add two users with generated passwords.
   - `ingest`, role `readWrite` on database `screener`
   - `site`, role `read` on database `screener`
3. **Network Access**: allow `0.0.0.0/0`. Neither GitHub's runners nor Render's free tier have
   fixed addresses, so the passwords are what protects the cluster.
4. Copy the `mongodb+srv://` connection string for each user.

### 2. GitHub

In **Settings > Secrets and variables > Actions**, add repository secrets:

| Secret | Value |
|---|---|
| `MONGODB_URI` | the **`ingest`** user's connection string |
| `SEC_CONTACT_EMAIL` | an address SEC can reach you at; its fair-access policy asks for one |
| `FINVIZ_AUTH_TOKEN` | optional (Finviz Elite). Without it, sector, market cap, volume, price and earnings dates come from Yahoo; industry, beta, short interest and ownership stay blank |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | optional |

Schedules run only from the default branch, so merge first. Then **Actions > ingest > Run
workflow** for the first run.

### 3. Render

**New > Blueprint**, choose this repository (it reads `render.yaml`), and paste the **`site`**
user's connection string for `MONGODB_URI`. Open `https://<service>.onrender.com/health`: it
should show the time of the last publish.

### 4. Vercel

Import the repository, set **Root Directory** to `frontend`, and add the environment variable
`API_ORIGIN` = `https://<service>.onrender.com`. Deploy.

To check the CDN cache, request `https://<site>/backend/metrics` twice; the second response
should carry `x-vercel-cache: HIT`.

## Operating it

- **A failed `ingest` run is the alarm.** It fails when no structured news has arrived for six
  hours, FinBERT didn't load, prices were unavailable after a close, or publishing failed. The
  sweep's work is kept either way. Single steps that failed show as warnings.
- **Schedules** can start late, and GitHub disables them after 60 days without repository
  activity; re-enable on the Actions tab. Once-a-day jobs are tracked by date, so a late run
  catches up. The exception is the premarket ranking: it is frozen only between 08:30 and 09:30
  ET, never after the open, so a morning with no run in that hour has no ranking.
- **Cold starts.** Render's free tier sleeps after 15 idle minutes and takes about a minute to
  wake. The CDN hides most of that.
- **Storage.** News is kept 14 days, real predictions 90, baseline shadows 14; metrics cover the
  whole ledger. Above 400 MB the publisher shortens the news window, and if that isn't enough it
  stops with an error, short of the 512 MB cap.
- **Vercel Hobby** is for non-commercial use.

## Settings

| Variable | Where | Meaning |
|---|---|---|
| `MONGODB_URI` | Actions, Render | Atlas connection string (different users) |
| `MONGODB_DB` | Actions, Render | database name, default `screener` |
| `FINBERT_MAX_PER_SWEEP` | workflow | items scored per run (3000 here; the default 48 suits a constant loop) |
| `LAB_ENABLED` | workflow | `true` also runs the signal-lab observe/mark steps (off: nothing public shows them) |
| `API_ORIGIN` | Vercel | the Render URL; its presence turns on the read-only build |
| `API_CORS_ORIGINS` | Render | only needed if a browser calls the API directly |
| `API_ADMIN_TOKEN` | the **full** API, if ever hosted | allows writes from other machines via `x-admin-token`; unset, only direct local requests can write |

## Running pieces locally

```bash
python scripts/cron_sweep.py --no-publish    # one sweep into data/pipeline.db, no Atlas
MONGODB_URI=... PYTHONPATH=src uvicorn --factory pipeline.publicapi.app:create_app --port 8010
cd frontend && API_ORIGIN=http://localhost:8010 npm run dev

TEST_MONGODB_URI=mongodb://localhost:27017 pytest tests/integration/test_publish.py
```
