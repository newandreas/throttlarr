# Throttlarr

Throttlarr coordinates media playback and background downloads.

## Language

**Prefetched Season**:
The season in a recent Prefetcharr `Searching season num=N` log line. Not the
season being watched.

**Early Season Items**:
Episode 1, episode 2, or a season pack in the prefetched season.

**Season Pack**:
A download that represents an entire season and therefore includes episode 1.

**Budget**:
The speed limit for the current throttle stage, filled in ranked order.

**Cascade**:
Giving each download, in ranked order, what the downloads above it leave of the
budget, enforced with per-torrent limits.

**Nearly Done**:
A download that would finish within a few minutes at its recent speed.

**Held**:
A torrent Throttlarr stopped during ramp-up, tagged `throttlarr-held`.
