# Throttlarr

Throttlarr is a Python service that manages download bandwidth for qBittorrent and SABnzbd. It watches **Plex**, **Jellyfin**, and **Emby** activity through webhooks and [Tracearr](https://github.com/connorgallopo/Tracearr), then adjusts the queue and speed limits so active streams keep buffer-free playback while background downloads stay under control.

> [!CAUTION]
> This app was coded with the help of LLMs, I am not a professional coder. Don't trust the app to be safe enough to expose to the internet.

---

## 🛠️ Features

* **Instant Response:** Uses media-server webhooks to start soft throttling the moment playback begins.
* **Tracearr Sync:** Polls Tracearr on a configurable interval so throttling stays in sync with active streams, even when a webhook is missed.
* **Prefetcharr Priority:** Scans recent Prefetcharr logs for season searches and prioritizes episode 1, episode 2, and the season pack in the searched season.
* **Bandwidth Cascade:** Treats the speed limit as a budget filled in ranked order. Lower-ranked torrents get per-torrent limits so the top ones get first claim, and dead or slow torrents leave their share to the next ones. Torrents are never stopped to make room.
* **Nearly Done First:** A download that would finish within a few minutes at its recent speed jumps to the top.
* **Ramp-Up:** New batches start a few torrents at a time, in ranked order, while the budget is underused.
* **Manual Pause Respect:** Torrents you stop yourself are left alone and never resumed.
* **SAB Throughput Probe:** When SABnzbd has priority, briefly reduces qBittorrent speed and compares before/during/after SAB rates. It retains the lower qBittorrent cap only when the sustained SAB improvement is confirmed.
* **Scalable:** Supports 1, 2, or 100 media servers. If you have multiple Plex, Jellyfin, or Emby instances, Tracearr aggregates them all into one stream count.

## 📦 Deployment

### Docker Compose

```yaml
services:
  throttlarr:
    image: ghcr.io/newandreas/throttlarr:latest
    container_name: throttlarr
    restart: unless-stopped
    # Use internal docker networking (no ports exposed) if Plex/Jellyfin are in the same network
    # ports:
    #   - "5000:5000" 
    environment:
      # qBittorrent Config
      - QB_HOST=torrent:8080 # Service name or http://IP:PORT
      - QB_USER=${QB_USER}
      - QB_PASS=${QB_PASS}

      # SABnzbd Config
      - SAB_HOST=sabnzbd:1337
      - SAB_API_KEY=${SAB_API_KEY}

      # Tracearr Config
      - TRACEARR_URL=tracearr:3000
      - TRACEARR_TOKEN=${TRACEARR_API_KEY}
      - TRACEARR_SYNC_INTERVAL=300 # How often to poll Tracearr in seconds (default: 300)

      # Multi-Stage Speed Limits
      - FULL_SPEED=0              # Max bandwidth when idle (0 = unlimited)
      - SOFT_THROTTLE_SPEED=45M   # Speed limit for standard streams
      - HARD_THROTTLE_SPEED=30M   # Speed limit for heavy network loads
      
      # Escalation Triggers
      - HARD_THROTTLE_STREAMS=4   # Number of concurrent streams to trigger a Hard Throttle
      - HARD_THROTTLE_BITRATE=40000 # Bitrate in Kbps to trigger a Hard Throttle (e.g., 40000 = 40 Mbps)
      
      # Prefetcharr VIP Integration
      - PREFETCHARR_LOGS_DIR=/prefetcharr_logs
      - QUEUE_DIAGNOSTICS=0 # Set to 1 for up to 12 ranked rows with titles per rebalance

      # Bandwidth control (turn off qBittorrent torrent queueing, or set its max active downloads high)
      - NEARLY_DONE_MINUTES=5      # Finishes within this at its recent speed -> ranks first
      - RAMP_STEP=3                # New torrents started per ramp step
      - RAMP_INTERVAL_SECONDS=120  # Minimum time between ramp steps
      - THROTTLE_RELEASE_MINUTES=5 # Wait this long after playback before raising the budget again
    volumes:
      # Mount the parent prefetcharr log directory as Read-Only to enable VIP queue priority
      - /opt/appdata/prefetcharr/logs:/prefetcharr_logs:ro
    depends_on:
      tracearr:
        condition: service_healthy

```

### Example `.env` file

```ini
# qBittorrent
QB_USER=admin
QB_PASS=your_password_here

# SABnzbd
SAB_API_KEY=your_32_char_api_key

# Tracearr
TRACEARR_API_KEY=trr_pub_your_token

```

Run the container:

```bash
docker compose up -d

```

---

## 🔧 Configuration

### Queue priority and bandwidth

See the [download queue priority policy](docs/queue-priority.md) for the full
rules and development guidance.

Completed downloads are excluded; everything else is managed until it finishes.
Torrents you stop yourself are never resumed. Throttlarr marks torrents it holds
back with the `throttlarr-held` qBittorrent tag; a stopped torrent without that
tag counts as a manual pause.

Ranking, highest first:

1. **Nearly done:** would finish within `NEARLY_DONE_MINUTES` at its recent speed (the best smoothed speed in the last 10 minutes). Dead downloads never qualify.
2. **Prefetcharr targets:** episode 1, episode 2, then the season pack of the season in a recent Prefetcharr `Searching season num=N` line.
3. **Normal order:** episode 1 of every show, then episode 2, then movies, then episode 3, 4, and so on, then season packs. Within each group, fewer bytes left first; two downloads swap only when that differs by more than 10%.
4. **Ties:** queue age, source, then ID.

The active speed limit is the budget. Each started download, in ranked order,
reserves what it uses (or recently used); each torrent is limited to what the
ones above it leave, never below 50 KiB/s. When playback starts the budget drops
at once, squeezing the lowest-ranked downloads first; it rises again only
after `THROTTLE_RELEASE_MINUTES` without the lower limit. Throttlarr stops
torrents only to hold back part of a new batch (`RAMP_STEP` at a time,
every `RAMP_INTERVAL_SECONDS`, while less than 85% of the budget is used).
Nearly-done and Prefetcharr torrents start at once. Every stop, start and
release is logged as `[QBT] stop|start|release id=... tier=... reason=...`.

Throttlarr also splits the aggregate limit between qBittorrent and SABnzbd,
writes the ranked order to qBittorrent's queue at most every 5 minutes when it
changed, and reorders SABnzbd's queue. When SABnzbd is first and both clients
are active, Throttlarr performs a bounded production probe: four samples each at
normal allocation, a 1 MiB/s qBittorrent cap, and restored normal allocation.
Samples are at least 15 seconds apart. If SABnzbd is at least 2 MiB/s and 10%
faster than both surrounding averages, the lower qBittorrent cap remains until
SABnzbd becomes inactive; otherwise, normal allocation resumes and another
probe waits 15 minutes. The same cooldown applies after service startup. A
probe is aborted if SABnzbd loses priority or either client becomes inactive.

### Troubleshooting logs

Each rebalance logs a UTC summary with the throttle stage, observed speeds,
queue counts, top item ID, and requested SABnzbd/qBittorrent limits. For a
temporary ranked-item trace, set `QUEUE_DIAGNOSTICS=1`, restart Throttlarr,
reproduce the behavior, then collect recent logs with:

```bash
docker compose logs --since 15m throttlarr
```

To judge how well the bandwidth cascade estimates torrent speeds, read the
title-free `[CASCADE]` line (each rebalance) and `[CASCADE-5M]` summary:

* `fill`: share of the budget actually used. Low fill while torrents are held
  means the ramp is too slow; low fill with everything started means the
  torrents can't go faster.
* `est_err`: how far each torrent's speed this cycle was from what it reserved
  last cycle (summed absolute difference over summed reservations). High values
  mean speeds are too jumpy for the reservations to be meaningful.
* `cap_bound` / `cap_bound_share`: torrents running at 90% or more of their
  per-torrent limit, which may have wanted more. A high share means lower-ranked
  torrents are being squeezed while the budget is not full.
* `median_speed_cv`: typical per-torrent speed variation (standard deviation
  over mean, 10-minute window).
* `top_speed` / `top_recent`: whether the top-ranked download is getting what
  it recently could.

With `QUEUE_DIAGNOSTICS=1`, ranked rows also show each torrent's `reserve_bytes`,
`cap_hit` and `speed_cv`.

Diagnostic rows include download titles and are limited to 12 per rebalance.
Review logs before sharing them; known credentials and common authentication
query parameters are redacted, but logs can still contain private metadata.

### Webhooks (optional)

Because Throttlarr relies on Tracearr's background polling to detect when streams *stop* or change bitrates, you only need to send webhooks when a stream *starts* or *resumes* to guarantee instant soft throttling.

Point your media servers' webhooks to the following endpoints:

* **Plex:** `http://throttlarr:5000/plex`
* **Jellyfin:** `http://throttlarr:5000/jellyfin`
* **Emby:** `http://throttlarr:5000/emby`

---

### 🦑 Jellyfin

1. Go to **Dashboard** -> **Plugins**.
2. Download and install the **Webhook** plugin, then restart Jellyfin.
3. Go back to Plugins, click Webhook, and press **Settings**.
4. Click **Add Generic Destination**.
5. **Webhook Url:** `http://throttlarr:5000/jellyfin`
6. **Notification Type:** Check only **Playback Start** and **Playback Unpause**.
7. Copy and paste this into the **Template** box:

```json
{
  "NotificationType": "{{NotificationType}}"
}

```

8. Save!

---

### 🎬 Emby

> [!NOTE]
> Native Webhooks in Emby typically require Emby Premiere.

1. Go to **Settings** -> **Server** -> **Webhooks**.
2. Click **Add Webhook**.
3. **URL:** `http://throttlarr:5000/emby`
4. **Data Format:** `application/json`
5. **Events:** Check **Playback Start** and **Playback Unpause**.
6. Save!

---

### 🍿 Plex

1. Go to **Settings**.
2. Under your user account (top left), select **Webhooks**.
3. Click **Add Webhook**.
4. **URL:** `http://throttlarr:5000/plex`
5. Save!

---

### ⬇️ SABnzbd

> [!IMPORTANT]
> Because this app communicates via Docker's internal DNS, you must allow the hostname in SABnzbd.
> 1. Go to SABnzbd **Settings** -> **General**.
> 2. Switch to **Advanced View** (top right corner).
> 3. Add `sabnzbd` to the **Host Whitelist** field and save. It should look like `sabnzbd.example.com, sabnzbd`.
> 
> 
