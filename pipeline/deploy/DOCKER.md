# Running ResultHub with Docker (VPS)

`docker-compose.yml` in the repo root runs three containers:

| Container | What | Port on the host |
|---|---|---|
| `resulthub-backend` | the public API (unchanged) | `5584` → 3000 |
| `resulthub-pipeline` | Pipeline API for the admin dashboard, plus a scheduled `watch` every 30 min | `127.0.0.1:8787` (loopback only) |
| `resulthub-staging-mongo` | staged results, batches, seen sources, job history | not published |

Production data stays in Atlas (`MONGODB_URI_*` in `.env`). Staging never touches Atlas, and nothing
reaches production until you approve it in the dashboard.

## 1. `.env` on the VPS

The existing backend `.env` already has the Mongo URIs. Add the following:

```bash
ADMIN_TOKEN=<long random, >= 24 chars>          # backend /api/admin
ADMIN_ORIGINS=https://www.resulthubnsut.com,https://resulthubnsut.com
PIPELINE_ADMIN_TOKEN=<long random, >= 16 chars> # pipeline login in the dashboard
# MODAL_TOKEN_ID= / MODAL_TOKEN_SECRET=          # optional: OCR of scanned NSUT gazettes
```

To generate a token, run `openssl rand -base64 32 | tr -d '/+=' `.

## 2. Copy the staging data from the Mac (once)

The VPS needs the Mac's staging database. Otherwise the first `watch` treats every result ever
released as new and re-stages it. Run these on the Mac:

```bash
cd ~/Documents/codes/resulthubnsut/pipeline
mongodump --uri mongodb://127.0.0.1:27918 --gzip --archive=data/export/staging.archive.gz
tar -czf data/export/raw.tar.gz -C data raw          # optional: source PDFs (only needed for restage)
scp data/export/staging.archive.gz data/export/raw.tar.gz user@vps:~/
```

## 3. Switch over (on the VPS, in the repo)

```bash
git pull
docker stop resulthub-backend && docker rm resulthub-backend   # the old `docker run` container
docker compose up -d --build
docker compose ps                                              # all three "healthy"

# load the staging data
docker compose cp ~/staging.archive.gz staging-mongo:/tmp/
docker compose exec staging-mongo mongorestore --gzip --archive=/tmp/staging.archive.gz \
  --nsInclude='resultpipe_*.*' --drop
# optional: source PDFs
docker compose cp ~/raw.tar.gz pipeline:/tmp/ && \
  docker compose exec pipeline tar -xzf /tmp/raw.tar.gz -C /app/pipeline/data
```

If you had installed the Mac launchd watcher, unload it now (`launchctl unload ~/Library/LaunchAgents/com.resulthub.pipeline.watch.plist`)
so that only one machine stages results.

## 4. Use it from the dashboard

The Pipeline API listens only on the VPS's loopback address. Reach it through an SSH tunnel from your laptop:

```bash
ssh -N -L 8787:127.0.0.1:8787 user@vps
```

While the tunnel is open, open https://www.resulthubnsut.com/admin in Chrome. Log in with your `ADMIN_TOKEN`
and `PIPELINE_ADMIN_TOKEN`, and keep the pipeline URL at its default (`http://127.0.0.1:8787/api`).
Chrome asks once to allow local network access.

DTU PDFs: download them in your own browser as before. Upload them from the dashboard's DTU panel (they land in the
container's inbox and are staged automatically after 90 quiet seconds), or copy them in yourself:
`docker compose cp ./pdfs/. pipeline:/app/pipeline/data/inbox/dtu/`.

**Not recommended: a public URL.** You could put the pipeline behind your reverse proxy with HTTPS, set
`PIPELINE_ALLOWED_HOSTS=pipeline.yourdomain`, and enter that URL in the dashboard. That exposes an endpoint
that can write to production, guarded only by the token. The tunnel is safer.

## Day to day

```bash
docker compose logs -f pipeline                                   # job + watch output
docker compose exec pipeline python -m resultpipe batches --status staged
docker compose exec pipeline python -m resultpipe show <batch_id>
docker compose exec pipeline python -m resultpipe approve-all --college nsut --dry-run
git pull && docker compose up -d --build                          # deploy new code
```

Settings, all optional and set under `pipeline.environment` in the compose file or in `.env`:

| Setting | Default | What it does |
|---|---|---|
| `PIPELINE_WATCH_EVERY_MIN` | `30` | portal polling interval; `0` turns it off |
| `PIPELINE_PORT` | `8787` | host loopback port for the Pipeline API |
| `PIPELINE_DTU_AUTOWATCH` | `on` | stage DTU inbox drops automatically |
| `PIPELINE_ALLOWED_HOSTS` | — | extra Host names (only for a reverse-proxied URL) |

Data lives in two named volumes: `pipeline-data` (inbox, raw PDFs, logs, token) and `staging-mongo`.
`docker compose down` keeps them; `down -v` deletes them.
