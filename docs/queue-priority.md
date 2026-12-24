# Download Queue Priority Policy

This document defines the intended download behavior for Throttlarr. Treat it as
the canonical behavior when changing queue classification, sorting, or bandwidth
control. The implementation may not yet satisfy every rule; update the code and
regression tests to bring it into alignment.

## Goal

The active speed limit is a **budget**. Throttlarr fills it in ranked order: the
top-ranked downloads get first claim, and whatever they cannot use (because they
are dead, slow, or limited by their peers) goes to the next ones down.
Bandwidth is what matters; Throttlarr does not count slots.

Stopping a torrent drops its peers. On public torrents without DHT they come back
only at the next tracker announce. So Throttlarr steers bandwidth with
per-torrent download limits and does not stop torrents to make room.

## Eligibility

- Completed downloads are excluded from ranking.
- Downloads are managed until they finish, however old they are.
- Manually paused downloads are excluded and never auto-resumed. In
  qBittorrent, a stopped torrent without the `throttlarr-held` tag is a manual
  pause. Throttlarr ignores that a stop or start it sent is still in progress for
  45 seconds.
- A magnet without metadata has an unknown size. It ranks last among downloads
  with the same episode number and never counts as nearly done.

## Ranking

Apply these rules from top to bottom.

1. **Nearly done:** a download that would finish within `NEARLY_DONE_MINUTES`
   (default 5) at its recent speed. Recent speed is the best smoothed speed of
   the last 10 minutes, so a download squeezed by lower rank still qualifies if it
   was fast recently. A download with no recent speed never qualifies. Once in,
   it stays until its estimate exceeds twice the threshold. Soonest finish first.
2. **Prefetcharr targets:** episodes and season packs matched by recent (6 hours)
   Prefetcharr searches, ordered by season and episode number ascending, then
   season pack.
   - `PREFETCHARR_PREFETCH_NUM` (default `2`) sets how many upcoming episodes
     ahead of the watched episode qualify, matching Prefetcharr's `prefetch_num`
     setting.
   - A `Searching season num=N` line attributed to the preceding `title=` line
     qualifies the season pack for season `N` plus:
     - when `N` matches the watched season and the watched episode `E` is logged,
       episodes `E + 1` through `E + PREFETCHARR_PREFETCH_NUM`;
     - otherwise (for example, searching the next season), episodes `1` through
       `PREFETCHARR_PREFETCH_NUM`.
   - A `Searching episodes` line attributed to the preceding `title=` line with
     watched season `S` and episode `E` qualifies episodes `E + 1` through
     `E + PREFETCHARR_PREFETCH_NUM` of season `S` (not the season pack).
   - A watched episode without a following search line gives no priority.
   - Other episodes and seasons use the normal order.
   - Titles match after lowercasing, dropping apostrophes and reducing other
     punctuation to spaces.
3. **Normal order**, by bucket:
   1. Episode 1 of every show.
   2. Episode 2 of every show.
   3. Movies.
   4. Episode 3, then episode 4, and so on.
   5. Season packs.

   Season numbers and whether a download has started do not matter. Within a
   bucket, fewer bytes left first (a waiting download counts its full size).
   Two downloads in the same bucket swap places only when their bytes left differ
   by more than 10%; otherwise the previous order stays.
4. **Ties:** queue age, source, then ID.

Throttlarr cannot tell a requested download from a normal grab and does not try
to.

## Bandwidth

- **Budget:** the limit for the current throttle stage (`FULL_SPEED`,
  `SOFT_THROTTLE_SPEED`, `HARD_THROTTLE_SPEED`). A lower limit applies at once
  when playback starts; a higher one applies only after it has held for
  `THROTTLE_RELEASE_MINUTES` (default 5). With `FULL_SPEED=0` the budget is the
  highest combined speed observed.
- **Cascade:** go through started downloads in ranked order. Each reserves the
  larger of its smoothed speed and its recent speed. A torrent's limit is what
  the downloads above it leave: unlimited for the top one, never below 50 KiB/s
  so squeezed torrents keep their peers. A dead torrent reserves nothing, so the
  next one gets its share. SABnzbd jobs take part in the cascade, but SABnzbd is
  limited only at the client level.
- When playback cuts the budget, lower-ranked downloads are squeezed first.
- A per-torrent limit is resent only when it changes by more than 20%.
- The client-level split between SABnzbd and qBittorrent and the SABnzbd probe
  below still apply.

## Ramp-up

Throttlarr stops a torrent only to hold back part of a new batch.

- New torrents start in ranked order. Up to `RAMP_STEP` (default 3) start, or
  stay running if they arrived running, when the budget is less than 85% used and
  the last ramp step is at least `RAMP_INTERVAL_SECONDS` (default 120) old. New
  torrents not chosen are stopped and tagged `throttlarr-held`.
- Held torrents start the same way, a step at a time, while the budget is
  underused.
- Nearly-done and Prefetcharr torrents start at once, whatever the budget.
- With an unknown or unlimited budget, everything starts.
- A started torrent is never stopped by Throttlarr.
- When the user starts a held torrent, Throttlarr removes the tag and treats it
  as started.
- On service start, running torrents are not treated as new.
- When qBittorrent cannot be read, nothing is started, stopped or forgotten. Torrents
  seen before the failure are not new after it.
- The speed of new torrents does not count as budget use when deciding whether to
  hold them.
- Every stop, start and release is logged as
  `[QBT] stop|start|release id=... tier=... reason=...`.

## Client Queues

- qBittorrent's own queueing should not hold back torrents Throttlarr starts.
  Disable it, or set its maximum active downloads high. Throttlarr warns hourly
  when started torrents are in `queuedDL`.
- When qBittorrent queueing is enabled, the ranked order is written to its queue
  (`topPrio`) only when the order changed, at most every 5 minutes. The queue
  position comes from the torrent's `priority` field.
- SABnzbd remains responsible for scheduling within its queue; Throttlarr
  reorders it to match the ranking.

## SABnzbd Throughput Probe

When SABnzbd is the highest-ranked started client and both clients are
downloading, periodically run a bounded throughput probe: compare four rebalance
samples at the normal qBittorrent allocation, four samples with qBittorrent
capped at 1 MiB/s, and four samples after restoring its normal allocation.
Samples must be at least 15 seconds apart. Keep the probe cap while SABnzbd
remains active only when the test average beats both surrounding averages by at
least 2 MiB/s and 10% of the baseline. Otherwise restore normal allocation and
wait 15 minutes before retrying. Apply the same cooldown after service startup
so a restart cannot immediately retrigger a probe. Abort and restore normal
allocation if the eligibility conditions change.

## Status Tags

Throttlarr tags each downloading qBittorrent torrent with at most one
`throttlarr-*` tag showing the dominant reason it is slowed or held, in order:

1. `throttlarr-held` — stopped by batch ramp-up (managed by ramp actions).
2. `throttlarr-sab-priority` — qBittorrent is yielding to a higher-priority
   active SABnzbd download or an active SABnzbd throughput probe.
3. `throttlarr-capped` — per-torrent download limit set behind higher-ranked
   downloads.
4. `throttlarr-stream-hard` — Stage 2 playback throttle active.
5. `throttlarr-stream-soft` — Stage 1 playback throttle active.

Uncapped downloads at Stage 0 and manually paused torrents carry no status tag.
Informational status tags are updated only when a torrent's reason changes and
are stripped once the condition clears or the torrent finishes downloading.

## Implementation and Tests

Tests for queue changes should cover the relevant rule boundaries: buckets,
bytes-left ties and their margin, nearly-done entry, exit and dead downloads,
Prefetcharr trigger boundaries, season packs, unknown sizes, manual pauses and
user starts, the cascade, budget changes, ramp-up, client queue-position
synchronization, and shared-cap remainder allocation. Update this document and
the tests when the intended policy changes.
