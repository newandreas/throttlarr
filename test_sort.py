import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


# Importing the service normally starts its poller, so keep unit tests isolated.
with patch.object(threading, "Thread"):
    import app

GB = 1_000_000_000
MB = 1_000_000


def make_item(
    name,
    *,
    source="qbit",
    season=999,
    episode=999,
    is_tv=False,
    is_prefetch=False,
    completed=0,
    total=1000,
    added_on=1,
    **overrides,
):
    item = {
        "source": source,
        "id": name,
        "name": name,
        "added_on": added_on,
        "priority": (season, episode, 1 if is_tv else 2, added_on),
        "is_tv": is_tv,
        "is_prefetch": is_prefetch,
        "is_manual_pause": False,
        "user_started": False,
        "state": "downloading",
        "total_size": total,
        "completed_bytes": completed,
        "remaining_bytes": total - completed,
        "current_speed": 0,
        "is_paused": False,
        "qbt_pos": -1,
        "dl_limit": 0,
    }
    item.update(overrides)
    return item


def episode(show, season, number, *, total=int(1.7 * GB), completed=0, **overrides):
    return make_item(
        f"{show} S{season:02}E{number:02}",
        season=season,
        episode=number,
        is_tv=True,
        total=total,
        completed=completed,
        **overrides,
    )


def names(items):
    return [item["name"] for item in items]


class RebalanceHarness:
    """Runs rebalance_downloads() against in-memory items and records client calls."""

    def __init__(self, items, prefetch_shows=None, *, stage_limit=55 * 1024 * 1024, now=1_000_000.0):
        self.items = items
        self.prefetch_shows = prefetch_shows or {}
        self.stage_limit = stage_limit
        self.now = now
        self.actions = []
        self.limits = []
        self.orders = []
        self.sab_orders = []
        self.status_tags = []
        self.output = StringIO()
        self.qbt_down = False
        self.state = {
            "qbt_recent_toggles": {},
            "qbt_stale_status_tags": {},
            "qbt_known_ids": None,
            "speed_history": {},
            "nearly_done_keys": set(),
            "previous_rank": {},
            "budget_history": [],
            "ramp_state": {"last_ramp_at": 0},
            "qbt_queue_sync_state": {"order": None, "at": 0},
            "qbt_preferences_state": {"checked_at": 0},
            "cascade_previous": {},
            "cascade_rollup": {"started_at": None, "cycles": 0, "fill": 0.0, "err_num": 0.0, "err_den": 0.0,
                               "capped": 0, "cap_bound": 0, "limit_sends": 0, "cv": []},
        }

    def _apply_actions(self, managed, actions, now):
        for item_id, action in actions.items():
            self.actions.append((item_id, action))
            item = next(item for item in self.items if item["id"] == item_id)
            item["is_paused"] = action.startswith("stop-")

    def _apply_limits(self, managed, limits):
        for item_id, limit in limits.items():
            item = next(item for item in self.items if item["id"] == item_id)
            if app.limit_needs_update(item.get("dl_limit", 0), limit):
                self.limits.append((item_id, limit))
                item["dl_limit"] = limit
        return 0

    def _sync_status_tags(self, qbt_items, desired_tags, stale_tags=None):
        self.status_tags.append(dict(desired_tags))
        for item_id, tag in desired_tags.items():
            item = next(i for i in self.items if i["id"] == item_id)
            tags = set(item.get("tags") or ()) - app.STATUS_TAG_SET
            if tag:
                tags.add(tag)
            item["tags"] = tags
        return 0

    def cycle(self, seconds=20, diagnostics=False, throttle_level=1):
        patches = [patch.object(app, name, value) for name, value in self.state.items()]
        patches += [
            patch.object(app.time, "time", return_value=self.now),
            patch.object(app, "update_prefetch_shows"),
            patch.object(app, "active_prefetch_shows", self.prefetch_shows),
            patch.object(app, "qbt_get_downloads", side_effect=lambda: None if self.qbt_down else [dict(i) for i in self.items if i["source"] == "qbit"]),
            patch.object(app, "sab_get_downloads", side_effect=lambda: [dict(i) for i in self.items if i["source"] == "sab"]),
            patch.object(app, "qbt_sync_queue_order", side_effect=lambda order: self.orders.append(names(order)) or True),
            patch.object(app, "sab_sync_queue_order", side_effect=lambda order: self.sab_orders.append(names([i for i in order if i["source"] == "sab"]))),
            patch.object(app, "apply_rate_limits"),
            patch.object(app, "get_effective_total_speed", return_value=self.stage_limit),
            patch.object(app, "throttle_level", throttle_level),
            patch.object(app, "qbt_apply_actions", side_effect=self._apply_actions),
            patch.object(app, "qbt_apply_torrent_limits", side_effect=self._apply_limits),
            patch.object(app, "qbt_sync_status_tags", side_effect=self._sync_status_tags),
            patch.object(app, "QUEUE_DIAGNOSTICS", diagnostics),
        ]
        for active in patches:
            active.start()
        try:
            with redirect_stdout(self.output):
                app.rebalance_downloads()
            for name in self.state:
                self.state[name] = getattr(app, name)
        finally:
            for active in reversed(patches):
                active.stop()
        self.now += seconds

    def limit_of(self, item_id):
        return next(item for item in self.items if item["id"] == item_id)["dl_limit"]


class PrefetcharrTests(unittest.TestCase):
    def test_prefetch_log_records_season_and_episode_searches(self):
        now = datetime.now(timezone.utc)
        stamp = lambda: now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        lines = (
            f'{stamp()}  INFO prefetcharr::process: title="Superstore" now_playing=NowPlaying '
            '{ series: Tvdb(1), episode: 10, season: 1, user: User { name: "u" } }\n'
            f"{stamp()}  INFO prefetcharr::sonarr: Searching season num=2\n"
            f'{stamp()}  INFO prefetcharr::process: title="Watched Only" now_playing=NowPlaying '
            '{ series: Tvdb(2), episode: 3, season: 4 }\n'
            f'{stamp()}  INFO prefetcharr::process: title="Episode Search" now_playing=NowPlaying '
            '{ series: Tvdb(3), episode: 3, season: 4 }\n'
            f"{stamp()}  INFO prefetcharr::sonarr: Searching episodes episode_ids=[1, 2]\n"
            f'{stamp()}  INFO prefetcharr::process: title="Marshals" now_playing=NowPlaying '
            '{ series: Tvdb(4), episode: 1, season: 1 }\n'
            f"{stamp()}  INFO prefetcharr::sonarr: Searching season num=1\n"
        )

        with TemporaryDirectory() as directory:
            Path(directory, "prefetcharr.log.2026-11-29").write_text(lines, encoding="utf-8")
            with (
                patch.object(app, "PREFETCHARR_LOGS_DIR", directory),
                patch.object(app, "PREFETCHARR_PREFETCH_NUM", 2),
                patch.object(app, "last_prefetch_check", 0),
                patch.object(app, "active_prefetch_shows", {}),
            ):
                app.update_prefetch_shows()

                self.assertEqual(
                    app.active_prefetch_shows,
                    {
                        "superstore": {2: {1, 2, 999}},
                        "episode search": {4: {4, 5}},
                        "marshals": {1: {2, 3, 999}},
                    },
                )

    def test_prefetch_log_ignores_old_searches_and_merges_seasons(self):
        now = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
        lines = [
            '2026-11-29T10:00:00.1Z INFO title="Old Show" now_playing=NowPlaying { episode: 1, season: 5 }\n',
            "2026-11-29T10:00:01.1Z INFO Searching season num=5\n",
            "2026-11-29T10:00:02.1Z INFO Searching episodes episode_ids=[1, 2]\n",
            '2026-11-29T19:00:00.123456Z INFO title="My Show" now_playing=x\n',
            "2026-11-29T19:00:01.123456Z INFO Searching season num=3\n",
            '2026-11-29T19:05:00Z INFO title="Missing Numbers" now_playing=x\n',
            "2026-11-29T19:05:01Z INFO Searching episodes episode_ids=[9]\n",
            '2026-11-29T19:10:00Z INFO title="My Show" now_playing=x\n',
            "2026-11-29T19:10:01Z INFO Searching season num=2\n",
        ]

        shows = app.parse_prefetch_log_lines(lines, now - app.PREFETCH_WINDOW, prefetch_num=2)

        self.assertEqual(shows, {"my show": {3: {1, 2, 999}, 2: {1, 2, 999}}})

    def test_update_prefetch_shows_merges_across_multiple_log_files(self):
        now = datetime.now(timezone.utc)
        stamp = lambda: now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        episodes_log = (
            f'{stamp()}  INFO prefetcharr::process: title="Marshals" now_playing=NowPlaying '
            '{ series: Tvdb(4), episode: 1, season: 1 }\n'
            f"{stamp()}  INFO prefetcharr::sonarr: Searching episodes episode_ids=[10, 11]\n"
        )
        seasons_log = (
            f'{stamp()}  INFO prefetcharr::process: title="Marshals" now_playing=NowPlaying '
            '{ series: Tvdb(4), episode: 1, season: 1 }\n'
            f"{stamp()}  INFO prefetcharr::sonarr: Searching season num=1\n"
        )

        with TemporaryDirectory() as directory:
            ep_dir = Path(directory, "plex", "episodes")
            se_dir = Path(directory, "plex", "seasons")
            ep_dir.mkdir(parents=True)
            se_dir.mkdir(parents=True)
            (ep_dir / "prefetcharr.log.2026-12-24").write_text(episodes_log, encoding="utf-8")
            (se_dir / "prefetcharr.log.2026-12-24").write_text(seasons_log, encoding="utf-8")
            with (
                patch.object(app, "PREFETCHARR_LOGS_DIR", directory),
                patch.object(app, "PREFETCHARR_PREFETCH_NUM", 2),
                patch.object(app, "last_prefetch_check", 0),
                patch.object(app, "active_prefetch_shows", {}),
            ):
                app.update_prefetch_shows()
                self.assertEqual(app.active_prefetch_shows, {"marshals": {1: {2, 3, 999}}})

    def test_prefetch_num_controls_how_many_episodes_qualify(self):
        now = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
        lines = [
            '2026-11-29T19:00:00Z INFO title="Marshals" now_playing=NowPlaying { episode: 1, season: 1 }\n',
            "2026-11-29T19:00:01Z INFO Searching episodes episode_ids=[1, 2, 3]\n",
            '2026-11-29T19:05:00Z INFO title="Superstore" now_playing=NowPlaying { episode: 10, season: 1 }\n',
            "2026-11-29T19:05:01Z INFO Searching season num=2\n",
            '2026-11-29T19:06:00Z INFO title="Same Season" now_playing=NowPlaying { episode: 2, season: 1 }\n',
            "2026-11-29T19:06:01Z INFO Searching season num=1\n",
        ]

        shows_zero = app.parse_prefetch_log_lines(lines, now - app.PREFETCH_WINDOW, prefetch_num=0)
        shows_three = app.parse_prefetch_log_lines(lines, now - app.PREFETCH_WINDOW, prefetch_num=3)

        self.assertEqual(
            shows_zero,
            {"marshals": {1: {2}}, "superstore": {2: {1, 999}}, "same season": {1: {3, 999}}},
        )
        self.assertEqual(
            shows_three,
            {"marshals": {1: {2, 3, 4}}, "superstore": {2: {1, 2, 3, 999}}, "same season": {1: {3, 4, 5, 999}}},
        )

    def test_prefetch_trigger_matches_season_and_episode_boundaries(self):
        episode_one = make_item("My Show S02E01", season=2, episode=1, is_tv=True)
        episode_two = make_item("My Show S02E02", season=2, episode=2, is_tv=True)
        episode_three = make_item("My Show S02E03", season=2, episode=3, is_tv=True)
        later_episode = make_item("My Show S02E04", season=2, episode=4, is_tv=True)
        later_season = make_item("My Show S03E01", season=3, episode=1, is_tv=True)
        season_pack = make_item("My Show S02", season=2, episode=999, is_tv=True)
        other_show = make_item("Other Show S02E01", season=2, episode=1, is_tv=True)

        trigger = {"my show": {2: {1, 2, 999}}}
        self.assertTrue(app.is_prefetch_target(episode_one, trigger))
        self.assertTrue(app.is_prefetch_target(episode_two, trigger))
        self.assertFalse(app.is_prefetch_target(episode_three, trigger))
        self.assertFalse(app.is_prefetch_target(later_episode, trigger))
        self.assertFalse(app.is_prefetch_target(later_season, trigger))
        self.assertTrue(app.is_prefetch_target(season_pack, trigger))
        self.assertFalse(app.is_prefetch_target(other_show, trigger))

        episode_only_trigger = {"my show": {2: {2, 3}}}
        self.assertFalse(app.is_prefetch_target(episode_one, episode_only_trigger))
        self.assertTrue(app.is_prefetch_target(episode_two, episode_only_trigger))
        self.assertTrue(app.is_prefetch_target(episode_three, episode_only_trigger))
        self.assertFalse(app.is_prefetch_target(season_pack, episode_only_trigger))

    def test_prefetch_title_matching_ignores_punctuation(self):
        release = make_item("Married.at.First.Sight.AU.S12E01.1080p", season=12, episode=1, is_tv=True)
        apostrophe = make_item("Greys.Anatomy.S05E02.720p", season=5, episode=2, is_tv=True)
        shows = {
            app.normalize_title("Married at First Sight (AU)"): {12: {1, 2, 999}},
            app.normalize_title("Grey's Anatomy"): {5: {1, 2, 999}},
        }

        self.assertTrue(app.is_prefetch_target(release, shows))
        self.assertTrue(app.is_prefetch_target(apostrophe, shows))



class RankingTests(unittest.TestCase):
    def test_earliest_episode_first_across_shows(self):
        items = [
            episode("Old Show", 5, 3, total=int(1.2 * GB)),
            episode("New Show", 1, 1, total=int(2.5 * GB)),
            episode("Other Show", 2, 2, total=int(1.0 * GB)),
        ]

        ranked = app.queue_priority_order(items)

        self.assertEqual(names(ranked), ["New Show S01E01", "Other Show S02E02", "Old Show S05E03"])

    def test_same_episode_number_orders_by_bytes_left_started_or_not(self):
        waiting = episode("Show A", 1, 1, total=int(2.5 * GB))
        started = episode("Show B", 3, 1, total=int(1.7 * GB), completed=int(0.7 * GB))

        self.assertEqual(names(app.queue_priority_order([waiting, started])), ["Show B S03E01", "Show A S01E01"])

    def test_started_big_movie_does_not_beat_waiting_episode_one(self):
        movie = make_item("Big Movie 2160p", total=60 * GB, completed=1 * GB)
        first = episode("Superstore", 2, 1)

        self.assertEqual(names(app.queue_priority_order([movie, first])), ["Superstore S02E01", "Big Movie 2160p"])

    def test_movies_rank_after_episode_two_before_episode_three(self):
        items = [episode("Show", 2, number) for number in (4, 3, 2, 1)]
        items.append(make_item("Requested Movie", total=4 * GB))

        ranked = app.queue_priority_order(items)

        self.assertEqual(
            names(ranked),
            ["Show S02E01", "Show S02E02", "Requested Movie", "Show S02E03", "Show S02E04"],
        )
        self.assertEqual(
            [item["queue_tier"] for item in ranked],
            ["episode", "episode", "movie", "episode", "episode"],
        )

    def test_season_packs_rank_after_episodes_and_movies(self):
        pack = make_item("Show S03 pack", season=3, episode=999, is_tv=True, total=25 * GB)
        late = episode("Show", 3, 10)
        movie = make_item("Movie", total=4 * GB)

        self.assertEqual(names(app.queue_priority_order([pack, late, movie])), ["Movie", "Show S03E10", "Show S03 pack"])

    def test_unknown_size_ranks_last_within_its_episode_number(self):
        magnet = episode("Show A", 2, 1, total=0, remaining_bytes=None)
        known = episode("Show B", 2, 1)
        later = episode("Show C", 2, 2)

        self.assertEqual(names(app.queue_priority_order([magnet, known, later])), ["Show B S02E01", "Show A S02E01", "Show C S02E02"])

    def test_nearly_done_ranks_first_then_prefetch(self):
        finishing = episode("Other", 2, 7, completed=int(1.5 * GB), finish_seconds=40)
        prefetch = episode("Show X", 3, 1, is_prefetch=True)
        first = episode("Show Y", 1, 1)

        ranked = app.queue_priority_order([first, prefetch, finishing], nearly_done={"qbit:Other S02E07"})

        self.assertEqual(names(ranked), ["Other S02E07", "Show X S03E01", "Show Y S01E01"])
        self.assertEqual([item["queue_tier"] for item in ranked], ["nearly-done", "prefetch", "episode"])

    def test_prefetch_orders_episodes_ascending_then_pack(self):
        pack = make_item("Show S04", season=4, episode=999, is_tv=True, is_prefetch=True)
        three = episode("Show", 4, 3, is_prefetch=True)
        two = episode("Show", 4, 2, is_prefetch=True)
        one = episode("Show", 4, 1, is_prefetch=True)
        prev_season_finale = episode("Show", 3, 10, is_prefetch=True)

        self.assertEqual(
            names(app.queue_priority_order([pack, three, two, one, prev_season_finale])),
            ["Show S03E10", "Show S04E01", "Show S04E02", "Show S04E03", "Show S04"],
        )

    def test_prefetch_episode_three_outranks_season_pack_and_normal_e01_in_rebalance(self):
        pack = make_item("Marshals S01", season=1, episode=999, is_tv=True, source="sab")
        ep3 = episode("Marshals", 1, 3, source="sab")
        other_e01 = episode("Other Show", 1, 1, source="sab")
        harness = RebalanceHarness(
            [pack, other_e01, ep3],
            prefetch_shows={"marshals": {1: {2, 3, 999}}},
        )

        harness.cycle()

        self.assertEqual(harness.sab_orders[-1], ["Marshals S01E03", "Marshals S01", "Other Show S01E01"])

    def test_close_bytes_left_keeps_previous_order(self):
        first = episode("Show A", 2, 1, completed=int(1.00 * GB))
        second = episode("Show B", 2, 1, completed=int(0.98 * GB))
        previous = {"qbit:Show B S02E01": 0, "qbit:Show A S02E01": 1}

        self.assertEqual(names(app.queue_priority_order([first, second], previous=previous)), ["Show B S02E01", "Show A S02E01"])
        self.assertEqual(names(app.queue_priority_order([first, second])), ["Show A S02E01", "Show B S02E01"])

        second["completed_bytes"] = int(0.5 * GB)
        second["remaining_bytes"] = second["total_size"] - second["completed_bytes"]
        self.assertEqual(names(app.queue_priority_order([first, second], previous=previous)), ["Show A S02E01", "Show B S02E01"])

    def test_completed_and_manually_paused_items_are_excluded_but_old_ones_are_kept(self):
        items = [
            make_item("old", added_on=1),
            make_item("manual pause", is_manual_pause=True),
            make_item("completed state", state="completed"),
            make_item("fully downloaded", completed=1000),
        ]

        self.assertEqual(names(app.queue_priority_order(items)), ["old"])


class NearlyDoneTests(unittest.TestCase):
    def test_finish_time_uses_recent_speed_and_has_hysteresis(self):
        item = episode("Show", 1, 5, completed=int(1.5 * GB))
        item["recent_speed"] = 0.1 * MB
        remaining = item["remaining_bytes"]

        self.assertEqual(app.update_nearly_done([item], set()), set())
        item["recent_speed"] = remaining / (app.NEARLY_DONE_SECONDS - 1)
        self.assertEqual(app.update_nearly_done([item], set()), {"qbit:Show S01E05"})
        item["recent_speed"] = remaining / (app.NEARLY_DONE_SECONDS * 1.5)
        self.assertEqual(app.update_nearly_done([item], {"qbit:Show S01E05"}), {"qbit:Show S01E05"})
        self.assertEqual(app.update_nearly_done([item], set()), set())

    def test_dead_download_never_counts_as_nearly_done(self):
        item = episode("Show", 1, 5, completed=int(1.69 * GB), recent_speed=0)

        self.assertEqual(app.update_nearly_done([item], set()), set())

    def test_recent_speed_is_best_smoothed_speed_in_window(self):
        item = episode("Show", 1, 1)
        with patch.object(app, "speed_history", {}):
            for second, speed in enumerate([10 * MB] * 10 + [0] * 10):
                item["current_speed"] = speed
                app.update_speed_history([item], now=second * 20)
            self.assertLess(item["smoothed_speed"], 1 * MB)
            self.assertGreater(item["recent_speed"], 9 * MB)
            for second in range(20, 60):
                app.update_speed_history([item], now=second * 20)
            self.assertLess(item["recent_speed"], 1 * MB)


class BandwidthCascadeTests(unittest.TestCase):
    def test_top_is_unlimited_and_lower_ones_get_what_is_left(self):
        pool = 55 * MB
        top = episode("Show", 1, 1, smoothed_speed=20 * MB, recent_speed=20 * MB)
        sab = make_item("Sab Movie", source="sab", smoothed_speed=15 * MB, recent_speed=15 * MB)
        third = episode("Show", 1, 3, smoothed_speed=30 * MB, recent_speed=30 * MB)
        fourth = episode("Show", 1, 4, smoothed_speed=5 * MB, recent_speed=5 * MB)

        limits = app.plan_torrent_limits([top, sab, third, fourth], pool)

        self.assertEqual(limits, {"Show S01E01": 0, "Show S01E03": 20 * MB, "Show S01E04": app.TORRENT_LIMIT_FLOOR})

    def test_dead_torrent_leaves_its_share_to_the_next_one(self):
        dead = episode("Show", 1, 1, completed=int(1.5 * GB), smoothed_speed=0, recent_speed=0)
        alive = episode("Show", 1, 2, smoothed_speed=10 * MB, recent_speed=10 * MB)

        self.assertEqual(app.plan_torrent_limits([dead, alive], 30 * MB), {"Show S01E01": 0, "Show S01E02": 0})

    def test_held_torrents_get_no_limit_and_unlimited_pool_uncaps_everyone(self):
        held = episode("Show", 1, 1, is_paused=True)
        running = episode("Show", 1, 2, smoothed_speed=10 * MB)

        self.assertEqual(app.plan_torrent_limits([held, running], float("inf")), {"Show S01E02": 0})

    def test_small_limit_changes_are_not_resent(self):
        self.assertFalse(app.limit_needs_update(10 * MB, 11 * MB))
        self.assertTrue(app.limit_needs_update(10 * MB, 13 * MB))
        self.assertTrue(app.limit_needs_update(0, 13 * MB))
        self.assertTrue(app.limit_needs_update(10 * MB, 0))
        self.assertFalse(app.limit_needs_update(0, 0))

    def test_budget_drops_at_once_and_rises_after_release_delay(self):
        with patch.object(app, "budget_history", []):
            self.assertEqual(app.effective_budget(55 * MB, 0), 55 * MB)
            self.assertEqual(app.effective_budget(30 * MB, 20), 30 * MB)
            self.assertEqual(app.effective_budget(55 * MB, 40), 30 * MB)
            self.assertEqual(app.effective_budget(55 * MB, 20 + app.THROTTLE_RELEASE_SECONDS - 1), 30 * MB)
            self.assertEqual(app.effective_budget(55 * MB, 20 + app.THROTTLE_RELEASE_SECONDS + 1), 55 * MB)


class CascadeLoggingTests(unittest.TestCase):
    def test_report_measures_estimate_error_and_cap_bound_torrents(self):
        top = episode("Show", 1, 1, current_speed=6 * MB, smoothed_speed=8 * MB, recent_speed=10 * MB)
        low = episode("Show", 1, 2, current_speed=4.8 * MB, smoothed_speed=4 * MB, recent_speed=4 * MB)
        previous = {
            "qbit:Show S01E01": {"reserve": 10 * MB, "limit": 0},
            "qbit:Show S01E02": {"reserve": 5 * MB, "limit": 5 * MB},
        }

        summary, details, state = app.cascade_report([top, low], {"Show S01E01": 0, "Show S01E02": 3 * MB}, 20 * MB, previous)

        self.assertAlmostEqual(summary["err_num"] / summary["err_den"], (4 + 0.2) / 15)
        self.assertEqual((summary["capped"], summary["cap_bound"]), (1, 1))
        self.assertTrue(details["qbit:Show S01E02"]["cap_hit"])
        self.assertEqual(state["qbit:Show S01E02"], {"reserve": 4 * MB, "limit": 3 * MB})

    def test_cycle_line_and_five_minute_rollup(self):
        items = [episode("Show", 1, 1, total=500 * GB, current_speed=20 * MB), episode("Show", 1, 2, total=500 * GB, current_speed=30 * MB)]
        harness = RebalanceHarness(items, stage_limit=55 * MB)
        for _ in range(int(app.CASCADE_ROLLUP_SECONDS / 20) + 2):
            harness.cycle()
        output = harness.output.getvalue()

        self.assertIn("[CASCADE] budget=52.45M/s used=47.68M/s fill=91%", output)
        self.assertIn("cap_bound=", output)
        self.assertEqual(output.count("[CASCADE-5M]"), 1)
        self.assertNotIn("Show S01E01", output)

    def test_speed_variation_needs_enough_samples(self):
        self.assertIsNone(app.speed_variation([1, 2, 3]))
        self.assertIsNone(app.speed_variation([0] * 10))
        self.assertAlmostEqual(app.speed_variation([1, 3] * 5), 0.5)


class RampTests(unittest.TestCase):
    def ranked(self, items):
        return app.queue_priority_order(items)

    def test_new_batch_keeps_best_ranked_step_and_holds_the_rest(self):
        batch = [episode("Show", 2, number) for number in range(1, 21)]
        with patch.object(app, "ramp_state", {"last_ramp_at": 0}):
            actions = app.plan_ramp(self.ranked(batch), {item["id"] for item in batch}, 55 * MB, 0, now=1000)

        held = {item_id for item_id, action in actions.items() if action == "stop-hold-ramp"}
        self.assertEqual(held, {f"Show S02E{number:02}" for number in range(app.RAMP_STEP + 1, 21)})

    def test_ramp_starts_next_held_only_when_underfilled_and_interval_passed(self):
        held = [episode("Show", 2, number, is_paused=True) for number in range(4, 8)]
        state = {"last_ramp_at": 1000}
        with patch.object(app, "ramp_state", state):
            self.assertEqual(app.plan_ramp(self.ranked(held), set(), 55 * MB, 10 * MB, now=1060), {})
            self.assertEqual(app.plan_ramp(self.ranked(held), set(), 55 * MB, 50 * MB, now=1000 + app.RAMP_INTERVAL_SECONDS), {})
            actions = app.plan_ramp(self.ranked(held), set(), 55 * MB, 10 * MB, now=1000 + app.RAMP_INTERVAL_SECONDS)

        self.assertEqual(set(actions), {f"Show S02E{number:02}" for number in range(4, 4 + app.RAMP_STEP)})
        self.assertEqual(state["last_ramp_at"], 1000 + app.RAMP_INTERVAL_SECONDS)

    def test_prefetch_and_nearly_done_start_even_when_budget_is_full(self):
        prefetch = episode("Show X", 3, 1, is_prefetch=True, is_paused=True)
        normal = episode("Show Y", 1, 1, is_paused=True)
        with patch.object(app, "ramp_state", {"last_ramp_at": 1000}):
            actions = app.plan_ramp(self.ranked([normal, prefetch]), set(), 55 * MB, 55 * MB, now=1010)

        self.assertEqual(actions, {"Show X S03E01": "start-priority"})

    def test_started_torrents_are_never_stopped(self):
        running = [episode("Show", 2, number, smoothed_speed=0) for number in range(1, 30)]
        with patch.object(app, "ramp_state", {"last_ramp_at": 0}):
            self.assertEqual(app.plan_ramp(self.ranked(running), set(), 30 * MB, 60 * MB, now=1000), {})


class RebalanceTests(unittest.TestCase):
    def test_incident_batch_ramps_without_stopping_started_torrents(self):
        """Issue #2: 20 episodes, 3 without metadata, one dead torrent at 92%."""
        items = [episode("Superstore", 2, number) for number in range(4, 21)]
        items += [episode("Superstore", 2, number, total=0, remaining_bytes=None) for number in (1, 2, 3)]
        dead = make_item("Ghost S21 pack", season=21, episode=999, is_tv=True, total=20 * GB, completed=int(18.4 * GB))
        harness = RebalanceHarness([dead])
        harness.cycle()
        harness.items.extend(items)

        for _ in range(90):
            harness.cycle()
            for item in harness.items:
                if item["is_paused"] or item is dead or item["total_size"] == 0:
                    item["current_speed"] = 0
                    continue
                item["current_speed"] = 3 * MB
                item["completed_bytes"] = min(item["total_size"] - 1, item["completed_bytes"] + 60 * MB)
                item["remaining_bytes"] = item["total_size"] - item["completed_bytes"]

        stops = [item_id for item_id, action in harness.actions if action.startswith("stop-")]
        self.assertEqual(len(stops), len(set(stops)))
        self.assertTrue(all(action == "stop-hold-ramp" for _, action in harness.actions if action.startswith("stop-")))
        self.assertFalse(any(item["is_paused"] for item in harness.items))
        self.assertNotIn("Ghost S21 pack", stops)

    def test_settled_queue_sends_no_actions_and_few_limit_changes(self):
        items = [episode("Show", 1, number, completed=number * 10 * MB) for number in range(1, 6)]
        for index, item in enumerate(items):
            item["current_speed"] = (5 + index) * MB
        harness = RebalanceHarness(items)
        for _ in range(5):
            harness.cycle()
        harness.actions.clear()
        harness.limits.clear()
        for cycle in range(30):
            for index, item in enumerate(items):
                item["current_speed"] = (5 + index + (cycle + index) % 2 * 0.3) * MB
            harness.cycle()

        self.assertEqual(harness.actions, [])
        self.assertLessEqual(len(harness.limits), 2)

    def test_playback_cut_squeezes_lowest_ranked_first(self):
        top = episode("Show", 1, 1, total=500 * GB, current_speed=20 * MB)
        low = episode("Show", 1, 5, total=500 * GB, current_speed=30 * MB)
        harness = RebalanceHarness([top, low], stage_limit=55 * MB)
        for _ in range(10):
            harness.cycle()
        self.assertEqual(harness.limit_of("Show S01E01"), 0)
        limit_before = harness.limit_of("Show S01E05")

        harness.stage_limit = 30 * MB
        harness.cycle()

        self.assertEqual(harness.limit_of("Show S01E01"), 0)
        self.assertLess(harness.limit_of("Show S01E05"), limit_before)
        self.assertLessEqual(harness.limit_of("Show S01E05"), 10 * MB)

    def test_restart_does_not_stop_running_torrents(self):
        items = [episode("Show", 2, number) for number in range(1, 15)]
        harness = RebalanceHarness(items)
        harness.cycle()

        self.assertFalse(any(action.startswith("stop-") for _, action in harness.actions))

    def test_failed_qbittorrent_poll_does_not_stop_running_torrents(self):
        items = [episode("Show", 2, number, current_speed=2 * MB) for number in range(1, 15)]
        for failed_first in (True, False):
            with self.subTest(failed_first=failed_first):
                harness = RebalanceHarness([dict(item) for item in items])
                if not failed_first:
                    harness.cycle()
                history = dict(harness.state["speed_history"])
                harness.qbt_down = True
                harness.cycle()
                self.assertEqual(harness.state["speed_history"], history)
                harness.qbt_down = False
                harness.cycle()

                self.assertFalse(any(action.startswith("stop-") for _, action in harness.actions))

    def test_new_torrent_is_not_held_because_of_its_own_speed(self):
        harness = RebalanceHarness([episode("Dead", 1, 1)], stage_limit=45 * MB)
        harness.cycle()
        harness.items.append(make_item("Fast movie", total=500 * GB, current_speed=44 * MB))
        harness.cycle()

        self.assertEqual(harness.actions, [])

    def test_new_torrent_is_held_when_others_fill_the_budget(self):
        harness = RebalanceHarness([make_item("Running movie", total=500 * GB, current_speed=44 * MB)], stage_limit=45 * MB)
        harness.cycle()
        harness.items.append(episode("Show", 1, 5, total=500 * GB, current_speed=1 * MB))
        harness.cycle()

        self.assertEqual(harness.actions, [("Show S01E05", "stop-hold-ramp")])

    def test_queue_order_sync_is_rate_limited(self):
        items = [episode("Show", 2, 2), episode("Show", 2, 1)]
        harness = RebalanceHarness(items)
        harness.cycle()
        items.append(episode("Show", 1, 1))
        harness.cycle()
        harness.cycle(seconds=app.QBT_QUEUE_SYNC_MIN_SECONDS)
        harness.cycle()

        self.assertEqual(harness.orders, [["Show S02E01", "Show S02E02"], ["Show S01E01", "Show S02E01", "Show S02E02"]])

    def test_diagnostics_are_bounded_and_titles_stay_out_of_summary(self):
        items = [episode("Show", 1, 1), episode("Show", 1, 2)]
        harness = RebalanceHarness(items)
        with patch.object(app, "QUEUE_DIAGNOSTIC_MAX_ITEMS", 1):
            harness.cycle(diagnostics=True)
        output = harness.output.getvalue()

        self.assertIn("[REBALANCE]", output)
        self.assertIn("[QUEUE] rank=1", output)
        self.assertIn('title="Show S01E01"', output)
        self.assertIn("omitted=1", output)
        self.assertNotIn("Show S01E02", output)


class QbittorrentMappingTests(unittest.TestCase):
    def fetch(self, torrents, toggles=None, now=20_000):
        session = Mock()
        session.get.return_value.json.return_value = torrents
        with (
            patch.object(app, "qbt_login_session", return_value=session),
            patch.object(app, "qbt_recent_toggles", toggles if toggles is not None else {}),
        ):
            return app.qbt_get_downloads(now=now)

    def torrent(self, **overrides):
        torrent = {
            "hash": "abc",
            "name": "Show S01E01",
            "state": "downloading",
            "added_on": 1,
            "size": 1000,
            "completed": 100,
            "priority": 3,
            "tags": "TorrentLeech",
            "dl_limit": 0,
        }
        torrent.update(overrides)
        return torrent

    def test_queue_position_comes_from_priority_field(self):
        self.assertEqual(self.fetch([self.torrent(priority=2)])[0]["qbt_pos"], 2)

    def test_magnet_without_metadata_has_unknown_size(self):
        item = self.fetch([self.torrent(has_metadata=False, size=16384, completed=0)])[0]

        self.assertEqual(item["total_size"], 0)
        self.assertIsNone(item["remaining_bytes"])

    def test_stopped_with_held_tag_is_throttlarr_held(self):
        item = self.fetch([self.torrent(state="stoppedDL", tags=f"TorrentLeech, {app.HELD_TAG}")])[0]

        self.assertTrue(item["is_paused"])
        self.assertFalse(item["is_manual_pause"])

    def test_stopped_without_held_tag_is_manual_pause(self):
        item = self.fetch([self.torrent(state="stoppedDL")])[0]

        self.assertTrue(item["is_manual_pause"])
        self.assertEqual(app.queue_priority_order([item]), [])

    def test_recent_start_is_not_mistaken_for_manual_pause(self):
        item = self.fetch([self.torrent(state="stoppedDL")], toggles={"abc": (True, 19_990)})[0]

        self.assertFalse(item["is_manual_pause"])
        self.assertFalse(item["is_paused"])

    def test_running_with_held_tag_was_started_by_user(self):
        item = self.fetch([self.torrent(tags=app.HELD_TAG)])[0]

        self.assertTrue(item["user_started"])
        self.assertFalse(item["is_paused"])

    def test_recent_stop_still_running_counts_as_held(self):
        item = self.fetch([self.torrent(tags=app.HELD_TAG)], toggles={"abc": (False, 19_990)})[0]

        self.assertTrue(item["is_paused"])
        self.assertFalse(item["user_started"])

    def test_old_downloads_are_still_managed(self):
        self.assertEqual(len(self.fetch([self.torrent(added_on=1)], now=10**9)), 1)


class QbittorrentApplyTests(unittest.TestCase):
    def test_actions_tag_before_stop_untag_after_start_and_log_reasons(self):
        session = Mock()
        session.post.return_value.status_code = 200
        stop = episode("Show", 1, 5, queue_tier="episode")
        start = episode("Show", 1, 1, is_paused=True, queue_tier="prefetch")
        user = episode("Show", 1, 2, user_started=True, queue_tier="episode")
        output = StringIO()
        toggles = {}

        with (
            redirect_stdout(output),
            patch.object(app, "qbt_login_session", return_value=session),
            patch.object(app, "qbt_recent_toggles", toggles),
        ):
            app.qbt_apply_actions(
                [stop, start, user],
                {"Show S01E05": "stop-hold-ramp", "Show S01E01": "start-priority"},
                now=100,
            )

        endpoints = [call.args[0].rsplit("/", 1)[-1] for call in session.post.call_args_list]
        self.assertEqual(endpoints, ["addTags", "stop", "start", "removeTags"])
        removed = session.post.call_args_list[-1].kwargs["data"]["hashes"].split("|")
        self.assertEqual(sorted(removed), ["Show S01E01", "Show S01E02"])
        log = output.getvalue()
        self.assertIn("[QBT] stop id=Show S01 tier=episode reason=stop-hold-ramp", log)
        self.assertIn("[QBT] start id=Show S01 tier=prefetch reason=start-priority", log)
        self.assertIn("[QBT] release id=Show S01 tier=episode reason=user-started", log)
        self.assertEqual(toggles, {"Show S01E05": (False, 100), "Show S01E01": (True, 100)})

    def test_limits_are_grouped_and_only_sent_when_changed(self):
        session = Mock()
        items = [
            episode("Show", 1, 1, dl_limit=0),
            episode("Show", 1, 2, dl_limit=10 * MB),
            episode("Show", 1, 3, dl_limit=10 * MB),
        ]

        with redirect_stdout(StringIO()), patch.object(app, "qbt_login_session", return_value=session):
            sent = app.qbt_apply_torrent_limits(
                items, {"Show S01E01": 0, "Show S01E02": int(10.5 * MB), "Show S01E03": app.TORRENT_LIMIT_FLOOR}
            )

        self.assertEqual(sent, 1)
        session.post.assert_called_once_with(
            f"{app.QBT_HOST}/api/v2/torrents/setDownloadLimit",
            data={"hashes": "Show S01E03", "limit": app.TORRENT_LIMIT_FLOOR},
            timeout=10,
        )

    def test_queue_sync_skips_when_queueing_disabled_or_in_order(self):
        with patch.object(app, "qbt_login_session") as login:
            self.assertTrue(app.qbt_sync_queue_order([episode("A", 1, 1, qbt_pos=0), episode("B", 1, 1, qbt_pos=0)]))
            self.assertTrue(app.qbt_sync_queue_order([episode("A", 1, 1, qbt_pos=1), episode("B", 1, 1, qbt_pos=3)]))
        login.assert_not_called()

    def test_queueing_warning_is_hourly_and_only_when_torrents_are_queued(self):
        output = StringIO()
        with redirect_stdout(output), patch.object(app, "qbt_preferences_state", {"checked_at": 0}):
            app.qbt_check_queueing([episode("A", 1, 1)], now=10_000)
            app.qbt_check_queueing([episode("A", 1, 1, state="queueddl")], now=10_000)
            app.qbt_check_queueing([episode("A", 1, 1, state="queueddl")], now=10_100)

        self.assertEqual(output.getvalue().count("[QBT] 1 started torrents are queued"), 1)


class LoggingTests(unittest.TestCase):
    def test_error_sanitizer_redacts_known_secrets_and_credentials(self):
        message = (
            "request failed https://sab/api?apikey=sab-secret "
            "Authorization: Bearer trace-secret https://user:pass@host/api"
        )

        with (
            patch.object(app, "SAB_API_KEY", "sab-secret"),
            patch.object(app, "TRACEARR_TOKEN", "trace-secret"),
            patch.object(app, "QBT_PASS", "pass"),
        ):
            sanitized = app.sanitize_log_text(message)

        for secret in ("sab-secret", "trace-secret", "user:pass"):
            self.assertNotIn(secret, sanitized)
        self.assertIn("[REDACTED]", sanitized)





class ThroughputCoordinationTests(unittest.TestCase):
    def test_remaining_capacity_is_given_to_the_other_client(self):
        sab_response = Mock(status_code=200)
        qbt_session = Mock()

        with (
            patch.object(app, "SAB_API_KEY", "sab-key"),
            patch.object(app, "last_applied_sab_limit", None),
            patch.object(app, "last_applied_qbt_limit", None),
            patch.object(app, "last_applied_qbt_mode", None),
            patch.object(app, "throttle_level", 1),
            patch.object(app.requests, "get", return_value=sab_response) as sab_get,
            patch.object(app, "qbt_login_session", return_value=qbt_session),
        ):
            app.apply_rate_limits(
                total_speed_limit=100_000,
                current_qbt_speed=60_000,
                current_sab_speed=20_000,
                active_items=[{"source": "qbit"}],
            )

        self.assertEqual(sab_get.call_args.kwargs["params"]["value"], "39.06K")
        self.assertNotIn("apikey", sab_get.call_args.args[0])
        preferences = qbt_session.post.call_args_list[0].kwargs["data"]["json"]
        self.assertEqual(app.json.loads(preferences)["dl_limit"], 100_000)

    def test_sab_request_failure_does_not_log_api_key(self):
        output = StringIO()
        qbt_session = Mock()
        failure = app.requests.ConnectionError(
            "request failed at https://sab/api?apikey=sab-secret&mode=config"
        )

        with redirect_stdout(output):
            with (
                patch.object(app, "SAB_API_KEY", "sab-secret"),
                patch.object(app, "last_applied_sab_limit", None),
                patch.object(app, "last_applied_qbt_limit", None),
                patch.object(app, "last_applied_qbt_mode", None),
                patch.object(app, "throttle_level", 1),
                patch.object(app.requests, "get", side_effect=failure),
                patch.object(app, "qbt_login_session", return_value=qbt_session),
            ):
                app.apply_rate_limits(
                    total_speed_limit=100_000,
                    current_qbt_speed=0,
                    current_sab_speed=0,
                    active_items=[{"source": "sab"}],
                )

        self.assertNotIn("sab-secret", output.getvalue())
        self.assertIn("[REDACTED]", output.getvalue())


class ThrottleTransitionTests(unittest.TestCase):
    def setUp(self):
        self.previous_level = app.throttle_level
        app.throttle_level = 2
        self.rebalance = Mock()
        self.rebalance_patch = patch.object(app, "rebalance_downloads", self.rebalance)
        self.rebalance_patch.start()

    def tearDown(self):
        self.rebalance_patch.stop()
        app.throttle_level = self.previous_level

    def test_webhook_cannot_downgrade_hard_throttle(self):
        app.set_throttles(1, "webhook")

        self.assertEqual(app.throttle_level, 2)
        self.rebalance.assert_not_called()

    def test_tracearr_can_downgrade_hard_throttle_to_soft(self):
        app.set_throttles(1, "Tracearr lower load", allow_downgrade=True)

        self.assertEqual(app.throttle_level, 1)
        self.rebalance.assert_called_once_with()


class HealthEndpointTests(unittest.TestCase):
    def test_health_endpoint_returns_ok_without_token(self):
        client = app.app.test_client()
        for token in ("", "configured-secret"):
            with self.subTest(token_configured=bool(token)):
                with patch.object(app, "THROTTLARR_API_TOKEN", token):
                    response = client.get("/health")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {"status": "ok"})


class StatusTagTests(unittest.TestCase):
    def test_dominant_reason_precedence(self):
        held = make_item("Held S01E01", id="h1", is_paused=True)
        manual = make_item("Manual S01E01", id="m1", is_manual_pause=True)
        top = make_item("Top S01E01", id="t1")
        lower = make_item("Lower S01E02", id="t2")
        items = [held, manual, top, lower]
        limits = {"t1": 0, "t2": 5 * 1024 * 1024}

        # SAB priority beats capped and stream stages; held/manual get None.
        self.assertEqual(
            app.plan_status_tags(items, limits, stage=2, sab_priority=True),
            {
                "h1": None,
                "m1": None,
                "t1": app.STATUS_TAG_SAB_PRIORITY,
                "t2": app.STATUS_TAG_SAB_PRIORITY,
            },
        )
        # Without SAB priority, per-torrent cap beats stream stage.
        self.assertEqual(
            app.plan_status_tags(items, limits, stage=2, sab_priority=False),
            {
                "h1": None,
                "m1": None,
                "t1": app.STATUS_TAG_STREAM_HARD,
                "t2": app.STATUS_TAG_CAPPED,
            },
        )
        # Stage 1 tags the uncapped torrent as stream-soft.
        self.assertEqual(
            app.plan_status_tags(items, limits, stage=1, sab_priority=False),
            {
                "h1": None,
                "m1": None,
                "t1": app.STATUS_TAG_STREAM_SOFT,
                "t2": app.STATUS_TAG_CAPPED,
            },
        )
        # Stage 0 leaves the uncapped torrent untagged.
        self.assertEqual(
            app.plan_status_tags(items, limits, stage=0, sab_priority=False),
            {
                "h1": None,
                "m1": None,
                "t1": None,
                "t2": app.STATUS_TAG_CAPPED,
            },
        )

    def test_sync_status_tags_diffs_and_cleans_stale_without_touching_other_tags(self):
        session = Mock()
        items = [
            make_item("A", id="a1", tags={"radarr", app.STATUS_TAG_STREAM_SOFT}),
            make_item("B", id="b1", tags={"TorrentLeech", app.STATUS_TAG_CAPPED}),
            make_item("C", id="c1", tags={app.HELD_TAG, app.STATUS_TAG_STREAM_SOFT}),
        ]
        desired = {
            "a1": app.STATUS_TAG_SAB_PRIORITY,
            "b1": app.STATUS_TAG_CAPPED,  # unchanged
            "c1": None,  # held: strip informational tag only, keep HELD_TAG
        }
        stale = {"done1": {app.STATUS_TAG_STREAM_SOFT}}

        with patch.object(app, "qbt_login_session", return_value=session), redirect_stdout(StringIO()):
            changed = app.qbt_sync_status_tags(items, desired, stale_tags=stale)

        self.assertEqual(changed, 4)
        self.assertEqual(stale, {})
        calls = [(c.args[0].rsplit("/", 1)[-1], c.kwargs["data"]) for c in session.post.call_args_list]
        self.assertEqual(
            calls,
            [
                ("removeTags", {"hashes": "a1|c1|done1", "tags": app.STATUS_TAG_STREAM_SOFT}),
                ("addTags", {"hashes": "a1", "tags": app.STATUS_TAG_SAB_PRIORITY}),
            ],
        )

    def test_sync_status_tags_skips_api_when_unchanged(self):
        session = Mock()
        items = [make_item("A", id="a1", tags={app.STATUS_TAG_STREAM_SOFT})]
        with patch.object(app, "qbt_login_session", return_value=session):
            changed = app.qbt_sync_status_tags(items, {"a1": app.STATUS_TAG_STREAM_SOFT}, stale_tags={})

        self.assertEqual(changed, 0)
        session.post.assert_not_called()

    def test_qbt_get_downloads_captures_stale_status_tags_on_completed_torrents(self):
        response = Mock()
        response.json.return_value = [
            {
                "hash": "done1",
                "name": "Finished.Show.S01E01",
                "state": "uploading",
                "tags": f"radarr, {app.STATUS_TAG_STREAM_SOFT}",
            },
            {
                "hash": "dl1",
                "name": "Active.Show.S01E01",
                "state": "downloading",
                "size": 1000,
                "completed": 100,
                "dlspeed": 50,
                "tags": f"sonarr, {app.STATUS_TAG_CAPPED}",
            },
        ]
        session = Mock()
        session.get.return_value = response
        stale = {}
        with (
            patch.object(app, "qbt_login_session", return_value=session),
            patch.object(app, "qbt_stale_status_tags", stale),
        ):
            downloads = app.qbt_get_downloads(now=100)

        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["tags"], {"sonarr", app.STATUS_TAG_CAPPED})
        self.assertEqual(stale, {"done1": {app.STATUS_TAG_STREAM_SOFT}})

    def test_rebalance_strips_stale_status_tags_when_queue_empties(self):
        session = Mock()
        stale = {"done1": {app.STATUS_TAG_SAB_PRIORITY}}
        with (
            patch.object(app, "update_prefetch_shows"),
            patch.object(app, "qbt_get_downloads", return_value=[]),
            patch.object(app, "sab_get_downloads", return_value=[]),
            patch.object(app, "qbt_check_queueing"),
            patch.object(app, "apply_rate_limits"),
            patch.object(app, "qbt_stale_status_tags", stale),
            patch.object(app, "qbt_login_session", return_value=session),
            redirect_stdout(StringIO()),
        ):
            app.rebalance_downloads()

        self.assertEqual(stale, {})
        session.post.assert_called_once()
        self.assertTrue(session.post.call_args.args[0].endswith("/api/v2/torrents/removeTags"))
        self.assertEqual(
            session.post.call_args.kwargs["data"],
            {"hashes": "done1", "tags": app.STATUS_TAG_SAB_PRIORITY},
        )

    def test_rebalance_assigns_dominant_tags_across_cascade_and_sab_priority(self):
        top = episode("Show", 1, 1, id="q1", current_speed=20 * 1024 * 1024)
        lower = episode("Show", 1, 2, id="q2", current_speed=10 * 1024 * 1024)
        harness = RebalanceHarness([top, lower], stage_limit=35 * 1024 * 1024)
        harness.cycle(throttle_level=1)

        self.assertEqual(
            harness.status_tags[-1],
            {"q1": app.STATUS_TAG_STREAM_SOFT, "q2": app.STATUS_TAG_CAPPED},
        )

        # Adding a higher-priority active SAB download switches both to sab-priority.
        sab = episode(
            "Nearly Done",
            1,
            1,
            source="sab",
            id="s1",
            current_speed=20 * 1024 * 1024,
            total=200 * 1024 * 1024,
            completed=100 * 1024 * 1024,
            state="downloading",
        )
        harness.items.append(sab)
        harness.cycle(throttle_level=1)

        self.assertEqual(
            harness.status_tags[-1],
            {"q1": app.STATUS_TAG_SAB_PRIORITY, "q2": app.STATUS_TAG_SAB_PRIORITY},
        )


if __name__ == "__main__":
    unittest.main()
