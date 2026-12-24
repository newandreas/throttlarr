# Throttlarr

A bandwidth-budget and priority queue manager for **qBittorrent** and **SABnzbd** that keeps **Plex**, **Jellyfin**, and **Emby** streams buffer-free while finishing the right episodes first.

[![Release](https://img.shields.io/github/v/release/newandreas/throttlarr)](https://github.com/newandreas/throttlarr/releases/latest)
[![CI & Docker Publish](https://github.com/newandreas/throttlarr/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/newandreas/throttlarr/actions/workflows/docker-publish.yml)
[![GHCR](https://img.shields.io/badge/ghcr.io-newandreas%2Fthrottlarr-blue?logo=docker)](https://github.com/newandreas/throttlarr/pkgs/container/throttlarr)
[![License](https://img.shields.io/github/license/newandreas/throttlarr)](LICENSE)

> [!CAUTION]
> Throttlarr is written with LLM assistance by a hobbyist developer and has not been security-hardened for public exposure. Run it only on an internal Docker network without publishing port `5000` to the internet.

---

## Architecture

```mermaid
flowchart LR
    MS["Plex / Jellyfin / Emby (optional webhooks)"] -->|"/plex, /jellyfin, /emby"| T["Throttlarr"]
    TR["Tracearr (stream polling)"] -->|"GET /api/v1/public/streams"| T
    PF["Prefetcharr Logs (optional RO mount)"] -->|"Searching season / episodes"| T
    T -->|"Per-torrent limits, ramp-up, queue order"| QB["qBittorrent"]
    T -->|"Speed limit, queue order, throughput probe"| SAB["SABnzbd"]
    API["External Monitors / Scripts"] -->|"GET /api/downloads, /health"| T
```

---

## Features

* **Multi-Stage Throttling:** Switches between idle, soft-throttle, and hard-throttle speed budgets using instant media-server webhooks and periodic [Tracearr](https://github.com/connorgallopo/Tracearr) stream polling.
* **Bandwidth-Budget Cascade:** Treats the active speed limit as a budget filled in ranked order. Each torrent receives a per-torrent limit from what higher-ranked downloads leave behind, so dead or slow torrents automatically pass spare bandwidth down the queue without stopping started torrents.
* **Episode-First & Nearly-Done Ranking:** Promotes downloads that will finish within `NEARLY_DONE_MINUTES`, followed by Prefetcharr targets, then episode 1s, episode 2s, movies, episode 3+, and season packs.
* **Batch Ramp-Up & Manual Pause Respect:** Starts large new batches `RAMP_STEP` torrents at a time while the budget is underused, tags held torrents with `throttlarr-held`, and leaves manually paused torrents untouched.
* **Prefetcharr Integration:** Reads recent Prefetcharr `Searching season num=N` and `Searching episodes` log lines and boosts the next `PREFETCHARR_PREFETCH_NUM` upcoming episodes (and the season pack for season searches). Set `PREFETCHARR_PREFETCH_NUM` to match Prefetcharr's `prefetch_num` to speed along every prefetched episode.
* **Dual-Client Sharing & SABnzbd Probe:** Splits the combined bandwidth budget between qBittorrent and SABnzbd, syncs queue order on both clients, and probes whether capping qBittorrent unlocks higher SABnzbd throughput.
* **Read-Only API & Healthcheck:** Exposes an optional token-authenticated `/api/downloads` JSON snapshot and an unauthenticated `/health` endpoint.
* **Multi-Server Scale:** Supports any number of Plex, Jellyfin, and Emby instances aggregated through a single Tracearr deployment.

---

## How It Works

### Throttle stages

| Stage | Condition | Active Budget | Activation & Release |
|---|---|---|---|
| **Stage 0 (Idle)** | 0 active playing streams | `FULL_SPEED` (default `0` = unlimited) | Applies only after `THROTTLE_RELEASE_MINUTES` without a lower stage |
| **Stage 1 (Soft)** | >= 1 active stream below hard thresholds | `SOFT_THROTTLE_SPEED` (default `30M`) | Starts immediately on webhook or Tracearr poll; Tracearr can downgrade Stage 2 to Stage 1 |
| **Stage 2 (Hard)** | Streams >= `HARD_THROTTLE_STREAMS` or max bitrate >= `HARD_THROTTLE_BITRATE` | `HARD_THROTTLE_SPEED` (default `5M`) | Applied by Tracearr polling; webhooks never downgrade Stage 2 |

Lower bandwidth budgets take effect immediately when playback starts so streams stay smooth. Raising the budget back up waits for `THROTTLE_RELEASE_MINUTES` (default `5` minutes) so brief pauses or episode transitions do not thrash speeds.

### Queue ranking

Completed downloads and manually paused items are excluded; everything else stays managed until it finishes:

1. **Nearly done:** Downloads estimated to finish within `NEARLY_DONE_MINUTES` (default `5`) at their recent speed (best EWMA smoothed speed in the last 10 minutes), soonest first. Dead downloads never qualify, and hysteresis keeps items in this tier until their estimate exceeds twice the threshold.
2. **Prefetcharr targets:** The next `PREFETCHARR_PREFETCH_NUM` (default `2`) upcoming episodes (ordered by episode number) and, for season searches, the season pack matched in recent (6-hour) Prefetcharr `Searching season num=N` or `Searching episodes` log lines. Set `PREFETCHARR_PREFETCH_NUM` to match Prefetcharr's `prefetch_num` setting if you want Throttlarr to prioritize all prefetched episodes.
3. **Normal order (buckets):** Episode 1 of every show -> Episode 2 of every show -> Movies -> Episode 3, 4, ... -> Season packs. Within a bucket, fewer bytes remaining ranks first, with a 10% tie margin so closely matched downloads do not swap every cycle. Magnets without resolved metadata rank last within their bucket and never count as nearly done.
4. **Ties:** Queue age (`added_on`), source (`qbit` / `sab`), then item ID.

### Bandwidth cascade & batch ramp-up

* **Per-torrent limits, not slots:** Throttlarr walks started downloads in ranked order. Each reserves the larger of its current smoothed speed and recent peak speed, and every torrent receives a per-torrent download limit equal to what higher-ranked items leave (unlimited for the top item, floored at `50 KiB/s` so lower torrents keep their peers). Limits are resent to qBittorrent only when they change by more than 20%.
* **Unknown `FULL_SPEED` (`0`):** When idle with `FULL_SPEED=0`, Throttlarr tracks the highest combined download speed observed (`historical_peak_speed`) as the reference pool.
* **Batch ramp-up:** Torrents are stopped only when a new batch arrives. Throttlarr keeps `RAMP_STEP` (default `3`) new torrents running immediately if the budget is under 85% used and `RAMP_INTERVAL_SECONDS` (default `120`) have passed since the last ramp step, or if they qualify as nearly-done or Prefetcharr targets. Remaining new torrents are stopped and tagged `throttlarr-held`, then released a step at a time as budget headroom opens.
* **Manual controls respected:** Started torrents are never stopped for bandwidth or ranking. A stopped torrent without `throttlarr-held` is treated as a manual pause and never resumed; if you manually start a held torrent in qBittorrent, Throttlarr removes `throttlarr-held` and keeps it running.
* **Temporary status tags:** Each downloading torrent carries at most one `throttlarr-*` tag showing its dominant reason (`throttlarr-held` > `throttlarr-sab-priority` > `throttlarr-capped` > `throttlarr-stream-hard` > `throttlarr-stream-soft`). Informational tags are updated only on state changes and stripped when the condition clears or the torrent completes.

### Dual-client sharing & SABnzbd throughput probe

* **Client-level pool sharing:** The highest-ranked active client receives the full stage budget, and the other client receives remaining unused bandwidth (with a `1 KiB/s` minimum floor).
* **Queue order sync:** Throttlarr reorders SABnzbd's queue to match the ranking and syncs qBittorrent's queue order (`topPrio`) when it changes, at most once every 5 minutes (skipping when qBittorrent queueing is off).
* **Bounded SABnzbd probe:** When SABnzbd is the highest-ranked active client and both clients are downloading, Throttlarr runs a 3-phase probe (4 samples each at normal allocation, a `1 MiB/s` qBittorrent cap, and restored normal allocation, spaced >= 15 seconds apart). The `1 MiB/s` qBittorrent cap stays active until SABnzbd finishes only if SABnzbd's test average beats both surrounding averages by at least `2 MiB/s` and `10%`. Otherwise normal allocation is restored with a 15-minute cooldown (the same cooldown applies after startup).

For the canonical specification, see [docs/queue-priority.md](docs/queue-priority.md) and [GLOSSARY.md](GLOSSARY.md).

---

## Quick Start

### Prerequisites

* **qBittorrent** and/or **SABnzbd** reachable on the same Docker network (or via host/LAN URL).
* **Tracearr** (recommended) for accurate stream counts, bitrates, and downgrade detection. Without `TRACEARR_TOKEN`, Throttlarr still manages queue ranking and bandwidth cascade at `FULL_SPEED`.
* **Optional:** Plex, Jellyfin, or Emby webhooks for instant soft-throttle response, and a read-only mount of Prefetcharr's log directory.

### Docker Compose

1. Copy [.env.example](.env.example) to `.env` and fill in your credentials:

   ```bash
   cp .env.example .env
   ```

2. Use [docker-compose.yml](docker-compose.yml):

   ```yaml
   services:
     throttlarr:
       # Or pin a specific release tag such as ghcr.io/newandreas/throttlarr:v2.0.0
       image: ghcr.io/newandreas/throttlarr:latest
       container_name: throttlarr
       restart: unless-stopped
       # Keep on an internal Docker network (no host ports exposed) when Plex, Jellyfin,
       # Emby, Tracearr, and download clients share the Docker network.
       # ports:
       #   - "5000:5000"
       environment:
         - TZ=${TZ:-UTC}

         # qBittorrent (turn off torrent queueing in qBittorrent, or raise max active downloads)
         - QB_HOST=torrent:8080
         - QB_USER=${QB_USER}
         - QB_PASS=${QB_PASS}

         # SABnzbd (optional — leave SAB_API_KEY empty to manage qBittorrent only)
         - SAB_HOST=sabnzbd:8080
         - SAB_API_KEY=${SAB_API_KEY:-}

         # Tracearr (recommended — leave TRACEARR_TOKEN empty to rebalance queues without stream throttling)
         - TRACEARR_URL=tracearr:3000
         - TRACEARR_TOKEN=${TRACEARR_API_KEY:-}
         - TRACEARR_SYNC_INTERVAL=20

         # Multi-stage bandwidth budgets (0 = unlimited)
         - FULL_SPEED=0
         - SOFT_THROTTLE_SPEED=30M
         - HARD_THROTTLE_SPEED=5M

         # Hard-throttle triggers and release delay
         - HARD_THROTTLE_STREAMS=2
         - HARD_THROTTLE_BITRATE=20000
         - THROTTLE_RELEASE_MINUTES=5

         # Queue ranking and batch ramp-up
         - NEARLY_DONE_MINUTES=5
         - RAMP_STEP=3
         - RAMP_INTERVAL_SECONDS=120

         # Prefetcharr log integration (optional — uncomment with the volume mount below)
         # Match PREFETCHARR_PREFETCH_NUM to Prefetcharr's prefetch_num to prioritize all prefetched episodes
         # - PREFETCHARR_LOGS_DIR=/prefetcharr_logs
         # - PREFETCHARR_PREFETCH_NUM=2

         # Optional read-only /api/downloads endpoint and diagnostic logging
         - THROTTLARR_API_TOKEN=${THROTTLARR_API_TOKEN:-}
         - QUEUE_DIAGNOSTICS=0
       # volumes:
       #   - /opt/appdata/prefetcharr/logs:/prefetcharr_logs:ro
       # Uncomment if Tracearr is defined in the same Compose file:
       # depends_on:
       #   tracearr:
       #     condition: service_healthy
       healthcheck:
         test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:5000/health > /dev/null || exit 1"]
         interval: 60s
         timeout: 10s
         retries: 3
         start_period: 15s
   ```

3. Start the container:

   ```bash
   docker compose up -d
   ```

---

## Environment Variables Reference

| Variable | Default in Code | Units / Format | Description |
|---|---|---|---|
| `QB_HOST` | `torrent:8080` | Hostname, `host:port`, or URL | qBittorrent WebUI endpoint (`http://` is added if omitted) |
| `QB_USER` | `user` | String | qBittorrent WebUI username |
| `QB_PASS` | `password` | String | qBittorrent WebUI password |
| `SAB_HOST` | `sabnzbd:8080` | Hostname, `host:port`, or URL | SABnzbd endpoint (`http://` is added if omitted) |
| `SAB_API_KEY` | `""` (disabled) | String | SABnzbd API key; leave empty to disable SABnzbd control |
| `TRACEARR_URL` | `tracearr:3000` | Hostname, `host:port`, or URL | Tracearr endpoint (`http://` is added if omitted) |
| `TRACEARR_TOKEN` | `""` (disabled) | String | Tracearr public API bearer token; leave empty to skip stream polling |
| `TRACEARR_SYNC_INTERVAL` | `20` | Seconds | Tracearr poll and queue rebalance loop interval (`300` on invalid integer) |
| `FULL_SPEED` | `0` | Speed (`0`, `K`, `M`, `G`, bytes/s) | Budget when idle (`0` = unlimited) |
| `SOFT_THROTTLE_SPEED` | `30M` | Speed (`0`, `K`, `M`, `G`, bytes/s) | Budget during Stage 1 (soft throttle) |
| `HARD_THROTTLE_SPEED` | `5M` | Speed (`0`, `K`, `M`, `G`, bytes/s) | Budget during Stage 2 (hard throttle) |
| `HARD_THROTTLE_STREAMS` | `2` | Integer count | Concurrent playing streams required to trigger Stage 2 |
| `HARD_THROTTLE_BITRATE` | `20000` | Kbps | Stream bitrate threshold to trigger Stage 2 (e.g., `20000` = 20 Mbps) |
| `THROTTLE_RELEASE_MINUTES` | `5` | Minutes (`>= 0`) | Time a higher budget must hold before replacing a lower budget |
| `NEARLY_DONE_MINUTES` | `5` | Minutes (`>= 1`) | ETA threshold (at recent speed) to promote downloads to top priority |
| `RAMP_STEP` | `3` | Integer (`>= 1`) | Max new or held torrents started per ramp interval |
| `RAMP_INTERVAL_SECONDS` | `120` | Seconds (`>= 20`) | Minimum interval between batch ramp-up steps |
| `PREFETCHARR_LOGS_DIR` | `""` (disabled) | Container path | Mounted Prefetcharr log directory scanned once per minute |
| `PREFETCHARR_PREFETCH_NUM` | `2` | Integer (`>= 1`) | Upcoming episodes per prefetched show to prioritize; set this to match Prefetcharr's `prefetch_num` to speed along all prefetches |
| `THROTTLARR_API_TOKEN` | `""` (disabled) | String | Secret sent via `X-Throttlarr-Token` to enable `GET /api/downloads` |
| `QUEUE_DIAGNOSTICS` | `0` | `0` / `1` (`true`/`yes`/`on`) | Logs up to 12 `[QUEUE]` diagnostic rows with titles per rebalance |
| `TZ` | `UTC` | IANA timezone | Container timezone used by Docker Compose |

---

## Client & Media Server Setup

### qBittorrent

* **Turn off torrent queueing (recommended):** In qBittorrent **Settings -> BitTorrent**, uncheck **Torrent Queueing**, or set **Maximum active downloads** high enough that qBittorrent does not hold back torrents Throttlarr starts. If torrents sit in `queuedDL`, Throttlarr logs an hourly warning.
* **Understanding `throttlarr-held`:** Torrents held back during a batch ramp-up receive the `throttlarr-held` tag and are stopped. Torrents stopped without `throttlarr-held` are treated as manual pauses and are never resumed. Starting a `throttlarr-held` torrent yourself removes the tag and keeps it running.

### SABnzbd

> [!IMPORTANT]
> Because Throttlarr connects to SABnzbd over Docker's internal DNS name, add that hostname to SABnzbd's whitelist:
> 1. Open SABnzbd **Settings -> General**.
> 2. Switch to **Advanced View** (top right).
> 3. Add `sabnzbd` (or your configured `SAB_HOST` hostname) to **Host Whitelist** (for example: `sabnzbd.example.com, sabnzbd`) and save.

### Webhooks (optional)

Webhooks trigger Stage 1 (soft throttle) the instant playback starts or resumes. Tracearr polling handles stream stops, stream counts, bitrate thresholds, and downgrades.

#### Jellyfin

1. Open **Dashboard -> Plugins** and install the **Webhook** plugin (restart Jellyfin if prompted).
2. Open **Webhook -> Settings** and click **Add Generic Destination**.
3. Set **Webhook Url** to `http://throttlarr:5000/jellyfin`.
4. Under **Notification Type**, select **Playback Start** and **Playback Unpause**.
5. Set the **Template** to:

   ```json
   {
     "NotificationType": "{{NotificationType}}"
   }
   ```

6. Save.

#### Emby

> [!NOTE]
> Native Webhooks in Emby typically require Emby Premiere.

1. Open **Settings -> Server -> Webhooks** and click **Add Webhook**.
2. Set **URL** to `http://throttlarr:5000/emby` and **Data Format** to `application/json`.
3. Select **playback.start** and **playback.unpause**, then save.

#### Plex

1. Open **Settings -> Webhooks** under your account.
2. Click **Add Webhook** and enter `http://throttlarr:5000/plex`.
3. Save.

---

## HTTP Endpoints

| Method & Path | Auth | Behavior & Response |
|---|---|---|
| `GET /health` | None | Returns `200` `{"status": "ok"}` for container healthchecks |
| `GET /api/downloads` | Header `X-Throttlarr-Token` | Returns `503` if `THROTTLARR_API_TOKEN` is unset, `401` if invalid, or `200` JSON (`updated_at`, `downloads[]` with `source`, `id`, `name`, `state`, `added_at`, `queue_position`, `size_bytes`, `completed_bytes`, `remaining_bytes`, `speed_bytes`, `eta_seconds`, `paused`, `is_tv`, `is_prefetch`) |
| `POST /plex` | None (internal network) | Parses Plex form `payload` JSON; engages Stage 1 on `media.play` / `media.resume` |
| `POST /jellyfin` | None (internal network) | Parses JSON `NotificationType`; engages Stage 1 on `PlaybackStart` / `PlaybackUnpause` |
| `POST /emby` | None (internal network) | Parses JSON `Event`; engages Stage 1 on `playback.start` / `playback.unpause` |

---

## Monitoring & Troubleshooting Logs

Normal logs are UTC-stamped and title-free:

* `[ACTION]` — Throttle stage transitions and triggers.
* `[REBALANCE]` — Stage, budget, pool, observed client speeds, counts (`items`, `ranked`, `started`, `held`, `capped`, `manual_paused`, `nearly_done`, `prefetch`), and top item ID.
* `[LIMITS]` — Client-level `priority_source`, `pool`, and `targets=sab:...,qbit:...`.
* `[QBT]` — Explicit `stop`, `start`, and `release` events (`id=... tier=... reason=...`) and per-torrent limit updates.
* `[SAB-PROBE]` — SABnzbd throughput probe phase transitions and measurements.
* `[CASCADE]` (every rebalance) and `[CASCADE-5M]` (every 5 minutes) — Bandwidth cascade telemetry:
  * `fill` / `avg_fill`: Share of the budget actually used. Low fill with held torrents means ramp-up is conservative; low fill with all torrents started means peers cannot saturate the link.
  * `est_err`: Summed `|actual speed - last reservation|` divided by summed reservations. High values indicate highly variable swarm speeds.
  * `cap_bound` / `cap_bound_share`: Torrents running at >= 90% of their per-torrent limit that may have wanted more bandwidth.
  * `median_speed_cv`: Median per-torrent speed coefficient of variation (std dev / mean) over the 10-minute window.
  * `top_speed` / `top_recent`: Whether the #1 ranked download is achieving its recent smoothed speed.

To inspect per-item ranking and cascade reservations, temporarily set `QUEUE_DIAGNOSTICS=1`, restart Throttlarr, and inspect logs:

```bash
docker compose logs --since 15m throttlarr
```

Each rebalance will log up to 12 `[QUEUE]` rows including `reserve_bytes`, `cap_hit`, `speed_cv`, and download titles. Remember to unset `QUEUE_DIAGNOSTICS` afterward and review logs before sharing them publicly: known secrets and common authentication query parameters are redacted, but diagnostic rows contain download titles.

---

## Upgrading from v1.x

If you are upgrading from `v1.6.0` or earlier:

1. **Remove `MAX_FILLS`:** Slot-count pausing was removed in favor of the bandwidth-budget cascade and batch ramp-up (`RAMP_STEP`, `RAMP_INTERVAL_SECONDS`).
2. **Check qBittorrent queueing:** Disable torrent queueing in qBittorrent or raise **Maximum active downloads** so qBittorrent does not leave Throttlarr-started torrents in `queuedDL`.
3. **Expect `throttlarr-held` tags:** Newly held torrents are tagged `throttlarr-held`; stopped torrents without that tag are treated as manual pauses.
4. **Update your healthcheck (optional):** You can now point Docker healthchecks at `GET /health` instead of probing `/`.

---

## Documentation & Development

* [Download Queue Priority Policy](docs/queue-priority.md) — Canonical specification for ranking, cascade limits, ramp-up, and client sync
* [Glossary](GLOSSARY.md) — Definitions of domain terms
* [Architecture Decision Records](docs/adr/) — Background on [Prefetcharr season priority](docs/adr/0001-prefetch-season-priority.md) and [bandwidth budget over slots](docs/adr/0002-bandwidth-budget-not-slots.md)
* [License](LICENSE) — MIT

Run the unit test suite locally:

```bash
python -m unittest discover -v
```
