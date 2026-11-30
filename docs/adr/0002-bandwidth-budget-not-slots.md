# Fill the bandwidth budget in ranked order with per-torrent limits

Issue #2: a 20-episode batch thrashed. Torrents near the `MAX_FILLS` boundary
were stopped and restarted every few cycles, because ranking by remaining bytes
reshuffled as bytes trickled in, and a speed-based pause at 90% of the limit
swung the active count between 6 and 13. Each stop dropped peers that, on public
torrents without DHT, return only at the next tracker announce.

The owner's model is bandwidth, not slots: the speed limit is a budget, filled
in ranked order, and dead or slow downloads leave their share to the next ones.
So Throttlarr no longer counts slots. It sets qBittorrent per-torrent download
limits as a cascade down the ranking, and stops torrents only to ramp up new
batches. Ranking became episode-number buckets (E01s, E02s, movies, E03+,
packs) with a nearly-done tier on top, which also keeps the order stable.

A first attempt that held fixed slots (`MAX_FILLS`) with a stall timeout was
dropped before release because it kept slots as the unit of control.
