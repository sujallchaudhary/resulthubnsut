# Running ResultHub with Docker (VPS)

`docker-compose.yml` in the repo root runs two containers. Everything is stored in Atlas, with no database on the server.

| Container | What | Port on the host | RAM |
|---|---|---|---|
| `resulthub-backend` | the public API (unchanged) | `5584` → 3000 | as before |
| `resulthub-pipeline` | Pipeline API for the admin dashboard, plus a scheduled `watch` every 30 min | `127.0.0.1:8787` (loopback only) | ~70–90 MB idle, ~400 MB peak for ~10 s while Chromium checks IGDTUW; capped at 700 MB |

Where the data lives in Atlas:
- **Production data:** the `resulthub*` databases (`MONGODB_URI_*`).
- **Pipeline data:** the `resultpipe_*` databases (`PIPELINE_STAGING_URI`). This is staged results, seen notices, batch and job history: about 20 MB.

To keep the pipeline data small, merged batches are shrunk to `{batch, roll, semester}` stubs automatically
(`python -m resultpipe compact`). Nothing reaches production until you approve it in the dashboard.

On a 1 GB machine (t2.micro / t3.micro), add 1 GB of swap so the short peaks never squeeze the backend:
```bash
sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 1. `.env` on the VPS

The existing backend `.env` already has the Mongo URIs. Add the following:

```bash
PIPELINE_STAGING_URI=<same Atlas URI as MONGODB_URI_NSUT>
ADMIN_TOKEN=<long random, >= 24 chars>          # backend /api/admin
ADMIN_ORIGINS=https://www.resulthubnsut.com,https://resulthubnsut.com
PIPELINE_ADMIN_TOKEN=<long random, >= 16 chars> # pipeline login in the dashboard
# MODAL_TOKEN_ID= / MODAL_TOKEN_SECRET=          # optional: OCR of scanned NSUT gazettes
```

To generate a token, run `openssl rand -base64 32 | tr -d '/+='`.

## 2. Switch over (on the VPS, in the repo)

```bash
git pull
docker stop resulthub-backend && docker rm resulthub-backend   # the old `docker run` container
docker compose up -d --build
docker compose ps                                              # both "healthy"
```

The pipeline's history is already in Atlas, so the first watch skips every result that has already been processed.
Stop any pipeline still running on your Mac, so that only one machine stages results.

## 3. Use it from the dashboard

The Pipeline API listens only on the VPS's loopback address. Reach it through an SSH tunnel from your laptop:

```bash
ssh -i ~/path/to/key.pem -N -L 8787:127.0.0.1:8787 ubuntu@your-vps
```

While the tunnel is open, open https://www.resulthubnsut.com/admin in Chrome. Log in with your `ADMIN_TOKEN`
and `PIPELINE_ADMIN_TOKEN`, and keep the pipeline URL at its default (`http://127.0.0.1:8787/api`).
Don't open port 8787 in the firewall or security group, because the tunnel uses SSH (22).

DTU PDFs: download them in your own browser as before, then upload them from the dashboard's DTU panel. They're
staged automatically after 90 quiet seconds.

## Day to day

```bash
docker compose logs -f pipeline                                   # job + watch output
docker compose exec pipeline python -m resultpipe batches --status staged
docker compose exec pipeline python -m resultpipe show <batch_id>
docker compose exec pipeline python -m resultpipe approve-all --college nsut --dry-run
git pull && docker compose up -d --build                          # deploy new code
```

Settings, all optional and set in `.env`:

| Setting | Default | What it does |
|---|---|---|
| `PIPELINE_WATCH_EVERY_MIN` | `30` | portal polling interval; `0` turns it off |
| `PIPELINE_MEM_LIMIT` | `700m` | memory cap for the pipeline container |
| `PIPELINE_PORT` | `8787` | host loopback port for the Pipeline API |
| `PIPELINE_DTU_AUTOWATCH` | `on` | stage DTU uploads automatically |
| `PIPELINE_ALLOWED_HOSTS` | — | extra Host names (only for a reverse-proxied URL) |

The `pipeline-data` volume holds uploaded PDFs, logs and the generated token (if `PIPELINE_ADMIN_TOKEN` isn't set).
`docker compose down` keeps it.
