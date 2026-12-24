# Throttlarr

Throttlarr coordinates media playback and background downloads.

## Language

**Prefetcharr Target**:
An upcoming episode (within `PREFETCHARR_PREFETCH_NUM` of the watched episode,
or from episode 1 of a newly searched season) or a searched season pack matched
by a recent Prefetcharr `Searching season num=N` or `Searching episodes` log
line. A watched episode without a search does not qualify.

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
