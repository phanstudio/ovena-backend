# Ovena Backend — Production Runbook

## 1. System Overview

| Component | Details |
| :--- | :--- |
| **API URL** | `https://api.ovenalogistics.com` |
| **Dokploy Dashboard** | `https://dokploy.ovenalogistics.com` |
| **Host** | DigitalOcean Droplet — 2 vCPU / 4 GB RAM / 80 GB SSD + 2 GB Swap |
| **Firewall** | DigitalOcean Cloud Firewall (`dokploy-firewall`): TCP 22, 80, 443 only |
| **Stack** | Django (Daphne ASGI), PostGIS 16, Redis 7, Celery (`--concurrency=2`), Celery Beat |
| **Compose File** | `./docker-compose.prod.yml` (managed by Dokploy) |
| **Alerts** | Dokploy (Resend), DigitalOcean Monitoring (CPU/RAM > 85%, Disk > 80%), External Uptime |
| **Secrets Location** | Dokploy → Project → Environment tab (never committed to Git) |

---

## 2. Routine Operations

### Deploy New Code

* Push to the production branch (if **Auto Deploy** is enabled), or open Dokploy → **General** → **Deploy**.
* **Verify:** Deployment status turns **Done** (green) and `https://api.ovenalogistics.com` responds normally.

### View Live Logs

* **Dokploy UI:** Service → **Logs** → select container (`web`, `celery`, `celery-beat`, `redis`, `db`).
* **SSH fallback:**

  ```bash
  docker ps
  docker logs -f --tail 100 <container_name>
  ```

### Run Django Management Commands (Migrations, Shell, Superuser)

* Open Dokploy → Service → **Terminal** → select the `web` container:

  ```bash
  python3 manage.py migrate
  python3 manage.py createsuperuser
  python3 manage.py shell
  ```

### Check Resource Usage

```bash
free -h                  # RAM and 2 GB Swap usage
df -h                    # Disk usage (act immediately if / is above 80%)
docker stats --no-stream # Per-container CPU and RAM
```

---

## 3. Incident Playbooks

### A. API Returns 502 Bad Gateway / Unreachable

1. Check `web` container logs in Dokploy (**Logs** tab) for Python tracebacks or Daphne startup errors.
2. Confirm `db` and `redis` containers are running and healthy (`docker ps`).
3. If `web` is stuck, click **Restart** in Dokploy (or `docker restart <web_container>`).
4. Verify `api.ovenalogistics.com` DNS still resolves to the Droplet IP (`nslookup api.ovenalogistics.com`).

### B. Bad Code Deploy — Rollback

1. Identify the last working commit:

   ```bash
   git log --oneline -n 5
   ```
2. Revert the bad commit and push:

   ```bash
   git revert <bad_commit_sha>
   git push origin main
   ```
3. Trigger **Deploy** in Dokploy if Auto Deploy is off.
4. *Schema rule:* Never drop or rename a database column in the same deploy that removes it from code; otherwise rolling back code will break against the newer schema.

### C. High Memory / OOM Alert (RAM > 85%)

1. Run `docker stats --no-stream` via SSH to identify the culprit.
2. If `celery` is leaking memory, restart just the worker:

   ```bash
   docker restart <celery_container>
   ```
3. Confirm `--max-tasks-per-child=100`, `--max-memory-per-child=250000`, and `mem_limit: 768m` are active in `docker-compose.prod.yml`.
4. If sustained under normal traffic, resize Droplet **CPU & RAM only** in DigitalOcean (do not expand disk unless needed, so you keep the option to scale back down).

### D. Disk Space Alert (Disk > 80%)

1. Check what is consuming disk space:

   ```bash
   df -h
   docker system df
   ```
2. Clean unused Docker images and build cache (safe — does **not** touch named volumes):

   ```bash
   docker system prune -af
   ```
3. Verify **Daily Docker Cleanup** is turned ON in Dokploy → **Settings → Web Server**.

### E. Database Backup & Restore (PostGIS)

* **Manual Backup (run via SSH):**

  ```bash
  docker exec -t <db_container> pg_dump -U ovena -d ovena -F c > backup_$(date +%F_%H%M).dump
  ```

  Copy the `.dump` file off the Droplet (S3, DigitalOcean Spaces, or `scp` to local machine).
* **Restore from Backup:**
  1. Stop `web`, `celery`, and `celery-beat` so nothing writes during restore.
  2. Copy dump into container and restore:

     ```bash
     docker cp backup_file.dump <db_container>:/tmp/restore.dump
     docker exec -t <db_container> pg_restore -U ovena -d ovena --clean --if-exists /tmp/restore.dump
     ```
  3. Restart `web`, `celery`, and `celery-beat` and verify API responses.

### F. Total Droplet Failure (Disaster Recovery)

1. In DigitalOcean, create a new Droplet from the latest **Snapshot / Backup**.
2. Attach `dokploy-firewall` to the new Droplet.
3. Update the `api` and `dokploy` DNS **A records** for `ovenalogistics.com` to the new Droplet IP.
4. Restore the latest off-server `pg_dump` if the snapshot is older than the last backup.

---

## 4. Hard Safety Rules (Do Not Run)

* **NEVER run `docker compose down -v`** — the `-v` flag permanently deletes `postgres_data` and `redis_data`.
* **NEVER edit code inside a running container** — changes are wiped on the next deploy.
* **NEVER delete outbound firewall rules** in DigitalOcean — breaks Docker pulls, `apt`, GitHub, and Let's Encrypt renewals.
* **NEVER re-open port `3000`** in `dokploy-firewall` once `https://dokploy.ovenalogistics.com` is active.
