"""Admin playback controls and the automate hold (routes and controller, no network)."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support  # noqa: E402
from support import ADMIN, ApiTestCase, main, storage, track  # noqa: E402

from automate import (  # noqa: E402
    AutomateController,
    IDLE_POLL_SECS,
    _events_url,
    _is_wake_event,
)


def status(songid, position, duration=200000, paused=False):
    """A go-librespot /status payload for one track."""
    return {
        "track": {
            "uri": f"spotify:track:{songid}",
            "position": position,
            "duration": duration,
        },
        "paused": paused,
        "stopped": False,
    }


class FakeLibrespot:
    """Records control calls. skip/resume change the status the way go-librespot would.

    holds records each hold_at_end POST; calls records everything else.
    """

    def __init__(self):
        self.track_request_at = 0.0
        self.current = None
        self.hold_at_end = False  # go-librespot's in-memory flag, reported by get_status
        self.calls = []
        self.holds = []
        self.fail_next_pause = False
        self.fail_next_hold = False

    async def get_status(self):
        if self.current is None:
            return None
        return dict(self.current, hold_at_end=self.hold_at_end)

    async def set_hold_at_end(self, enabled):
        if self.fail_next_hold:
            self.fail_next_hold = False
            raise ValueError("Failed to set hold at end (HTTP 500)")
        self.holds.append(enabled)
        self.hold_at_end = enabled

    async def pause(self):
        self.calls.append("pause")
        if self.fail_next_pause:
            self.fail_next_pause = False
            raise ValueError("Failed to pause playback (HTTP 500)")
        self.current = dict(self.current, paused=True)

    async def resume(self):
        self.calls.append("resume")
        self.current = dict(self.current, paused=False)

    async def play_pause(self):
        self.calls.append("play_pause")

    async def seek(self, position_ms):
        self.calls.append(("seek", position_ms))
        self.current = status(self.current["track"]["uri"].split(":")[-1], position_ms,
                              paused=self.current["paused"])

    async def skip(self):
        self.calls.append("skip")
        self.track_request_at = time.monotonic()
        self.current = status("next", 0, paused=True)

    async def previous(self):
        self.calls.append("previous")
        self.track_request_at = time.monotonic()
        self.current = status("prev", 0, paused=True)


class AutomateControllerTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeLibrespot()
        self.controller = AutomateController(self.fake)

    def set_automate(self, enabled):
        storage.write_automate(enabled)

    def tick(self):
        return self.run_async(self.controller.tick())

    def test_hold_is_native_and_not_timed(self):
        # Near the end with automate off: nothing is paused by a timer any more. The hold
        # is set on go-librespot instead.
        self.set_automate(False)
        self.fake.current = status("X", 199800)
        self.assertEqual(self.tick(), IDLE_POLL_SECS)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.holds, [True])

    def test_set_enabled_false_sets_the_hold(self):
        self.run_async(self.controller.set_enabled(False))
        self.assertEqual(self.fake.holds, [True])
        self.assertTrue(self.fake.hold_at_end)
        self.assertFalse(storage.read_automate())

    def test_set_enabled_true_clears_the_hold(self):
        self.set_automate(False)
        self.fake.hold_at_end = True
        self.fake.current = status("X", 100000)
        self.run_async(self.controller.set_enabled(True))
        self.assertEqual(self.fake.holds, [False])
        self.assertFalse(self.fake.hold_at_end)
        self.assertEqual(self.fake.calls, [])  # playing: nothing to resume

    def test_tick_posts_the_hold_only_when_it_differs(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.assertEqual(self.fake.holds, [True])
        self.tick()  # matching now: no second POST
        self.assertEqual(self.fake.holds, [True])

        # Automate changed without going through the controller: the next check corrects it.
        self.set_automate(True)
        self.tick()
        self.assertEqual(self.fake.holds, [True, False])
        self.tick()
        self.assertEqual(self.fake.holds, [True, False])

    def test_tick_reapplies_the_hold_after_a_go_librespot_restart(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.fake.hold_at_end = True
        self.tick()
        self.assertEqual(self.fake.holds, [])

        # go-librespot restarted: its flag is back to the default (false).
        self.fake.hold_at_end = False
        self.tick()
        self.assertEqual(self.fake.holds, [True])
        self.assertEqual(self.fake.calls, [])

    def test_tick_leaves_the_hold_alone_without_a_session(self):
        self.set_automate(False)
        self.fake.current = None
        self.tick()
        self.assertEqual(self.fake.holds, [])

    def test_event_stream_connect_sets_the_hold(self):
        self.set_automate(False)
        self.run_async(self.controller._hold_on_connect())
        self.assertEqual(self.fake.holds, [True])

    def test_event_stream_connect_clears_the_hold_when_automate_is_on(self):
        self.fake.hold_at_end = True
        self.run_async(self.controller._hold_on_connect())
        self.assertEqual(self.fake.holds, [False])

    def test_failed_hold_on_connect_is_logged_and_retried_by_tick(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.fake.fail_next_hold = True
        with self.assertLogs("automate", "WARNING"):
            self.run_async(self.controller._hold_on_connect())
        self.assertEqual(self.fake.holds, [])
        self.tick()
        self.assertEqual(self.fake.holds, [True])

    def test_unrequested_track_change_is_paused_and_rewound(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.fake.current = status("Y", 0)  # Y started by itself
        self.tick()
        self.assertEqual(self.fake.calls, ["pause", ("seek", 0)])

    def test_unrequested_paused_track_change_is_left_alone(self):
        # The native hold: the next song arrives paused at 0. No pause, no seek.
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.fake.current = status("Y", 0, paused=True)
        self.tick()
        self.assertEqual(self.fake.calls, [])
        self.assertTrue(self.fake.current["paused"])

    def test_stale_request_does_not_count(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.fake.track_request_at = time.monotonic() - 60
        self.fake.current = status("Y", 0)
        self.tick()
        self.assertEqual(self.fake.calls, ["pause", ("seek", 0)])

    def test_request_is_consumed_by_the_change_it_caused(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.run_async(self.controller.player_action("next"))
        self.tick()  # Y is seen as the requested change
        self.fake.current = status("Z", 0)  # a later change nobody asked for
        self.tick()
        self.assertEqual(self.fake.calls, ["skip", "pause", ("seek", 0)])

    def test_requested_track_change_plays_to_its_end(self):
        self.set_automate(False)
        self.fake.current = status("X", 150000)
        self.tick()
        self.fake.current = status("Y", 0)
        self.fake.track_request_at = time.monotonic()  # as skip() would set it
        self.tick()
        self.assertEqual(self.fake.calls, [])

        self.fake.current = status("Y", 199500)
        self.assertEqual(self.tick(), IDLE_POLL_SECS)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.current["paused"])

    def test_song_started_after_a_restart_is_rewound(self):
        self.set_automate(False)
        self.fake.current = status("Y", 2000)  # first sight of the API, Y just started
        self.tick()
        self.assertEqual(self.fake.calls, ["pause", ("seek", 0)])

    def test_song_seen_mid_way_after_a_restart_is_left_alone(self):
        self.set_automate(False)
        self.fake.current = status("Y", 60000)  # e.g. resumed by an admin
        self.tick()
        self.assertEqual(self.fake.calls, [])

    def test_failed_rewind_is_retried(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.tick()
        self.fake.current = status("Y", 0)
        self.fake.fail_next_pause = True
        with self.assertRaises(ValueError):
            self.tick()
        self.tick()  # the change is looked at again
        self.assertEqual(self.fake.calls, ["pause", "pause", ("seek", 0)])
        self.assertEqual(self.fake.current["track"]["position"], 0)
        self.assertTrue(self.fake.current["paused"])

    def test_event_stream_url_and_wake_events(self):
        self.assertEqual(_events_url("http://audio:3678"), "ws://audio:3678/events")
        self.assertEqual(_events_url("https://audio.example:3678"), "wss://audio.example:3678/events")
        self.assertTrue(_is_wake_event('{"type": "playing", "data": {}}'))
        self.assertTrue(_is_wake_event('{"type": "will_play"}'))
        self.assertFalse(_is_wake_event('{"type": "volume", "data": {"value": 3}}'))
        self.assertFalse(_is_wake_event("not json"))
        self.assertFalse(_is_wake_event(b"{}"))

    def test_play_of_a_held_song_does_not_seek(self):
        # The held song is paused at 0 by go-librespot; Play just resumes it.
        self.set_automate(False)
        self.fake.current = status("X", 0, paused=True)
        self.run_async(self.controller.player_action("playpause"))
        self.assertEqual(self.fake.calls, ["play_pause"])

    def test_manual_play_mid_song_does_not_seek(self):
        self.set_automate(False)
        self.fake.current = status("X", 50000, paused=True)
        self.run_async(self.controller.player_action("playpause"))
        self.assertEqual(self.fake.calls, ["play_pause"])

    def test_playpause_with_automate_on_does_not_seek(self):
        self.fake.current = status("X", 199800, paused=True)
        self.run_async(self.controller.player_action("playpause"))
        self.assertEqual(self.fake.calls, ["play_pause"])

    def test_next_and_prev_are_plain_commands(self):
        self.set_automate(False)
        self.run_async(self.controller.player_action("next"))
        self.run_async(self.controller.player_action("prev"))
        self.assertEqual(self.fake.calls, ["skip", "previous"])

    def test_unknown_action_rejected(self):
        with self.assertRaises(ValueError):
            self.run_async(self.controller.player_action("stop"))

    def test_turning_automate_on_resumes_a_held_song_without_skipping(self):
        self.set_automate(False)
        self.fake.hold_at_end = True
        self.fake.current = status("X", 199800, paused=True)  # held at its end
        self.run_async(self.controller.set_enabled(True))
        self.assertEqual(self.fake.calls, ["resume"])
        self.assertEqual(self.fake.holds, [False])
        self.assertFalse(self.fake.current["paused"])
        self.assertEqual(self.fake.current["track"]["uri"], "spotify:track:X")

    def test_turning_automate_on_near_the_end_does_not_skip(self):
        # Regression: turning automate on used to skip the song when paused a few seconds
        # before the end, because that counted as a hold.
        self.set_automate(False)
        self.fake.current = status("X", 195500, paused=True)
        self.run_async(self.controller.set_enabled(True))
        self.assertEqual(self.fake.calls, ["resume"])
        self.assertEqual(self.fake.current["track"]["uri"], "spotify:track:X")

    def test_turning_automate_on_resumes_a_plain_pause_mid_song_without_seek(self):
        self.set_automate(False)
        self.fake.current = status("X", 50000, paused=True)
        self.run_async(self.controller.set_enabled(True))
        self.assertEqual(self.fake.calls, ["resume"])
        self.assertEqual(self.fake.current["track"]["position"], 50000)

    def test_held_song_plays_out_into_the_next_without_a_rewind(self):
        self.set_automate(False)
        self.fake.hold_at_end = True
        self.fake.current = status("X", 199800, paused=True)
        self.run_async(self.controller.set_enabled(True))

        # The natural change after the resume: Y starts by itself. Automate is on, so
        # the rewind backstop does not apply.
        self.fake.current = status("Y", 0)
        self.tick()
        self.fake.current = status("Y", 1000)
        self.tick()
        self.assertEqual(self.fake.calls, ["resume"])
        self.assertFalse(self.fake.current["paused"])
        self.assertEqual(self.fake.holds, [False])

    def test_turning_automate_on_wakes_the_loop(self):
        self.set_automate(False)
        self.fake.current = status("X", 100000)
        self.controller._wake.clear()
        self.run_async(self.controller.set_enabled(True))
        self.assertTrue(self.controller._wake.is_set())

    def test_turning_automate_on_while_playing_does_nothing(self):
        self.set_automate(False)
        self.fake.current = status("X", 50000)
        self.run_async(self.controller.set_enabled(True))
        self.assertEqual(self.fake.calls, [])

    def test_turning_automate_on_while_playing_near_the_end_does_nothing(self):
        self.set_automate(False)
        self.fake.current = status("X", 199000)
        self.run_async(self.controller.set_enabled(True))
        self.tick()
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.fake.current["paused"])

    def test_automate_on_does_not_hold(self):
        self.fake.current = status("X", 199800)
        self.assertEqual(self.tick(), IDLE_POLL_SECS)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.holds, [])


class AutomateStorageTests(ApiTestCase):
    def test_defaults_to_on_and_persists(self):
        self.assertTrue(storage.read_automate())
        storage.write_automate(False)
        self.assertFalse(storage.read_automate())
        storage.write_automate(True)
        self.assertTrue(storage.read_automate())


class PlaybackRouteTests(ApiTestCase):
    def test_new_routes_require_key(self):
        for method, path in [
            ("POST", "/admin/player/next"),
            ("POST", "/admin/automate"),
            ("GET", "/admin/playback"),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.client.request(method, path, json={"enabled": True}).status_code, 403)

    def test_settings_include_automate_default_on(self):
        self.assertEqual(
            self.client.get("/admin/settings", headers=ADMIN).json()["automate"], "true"
        )

    def test_automate_route_persists(self):
        hold = self.patch(main.librespot, "set_hold_at_end", support.mock.AsyncMock())
        resp = self.client.post("/admin/automate", json={"enabled": False}, headers=ADMIN)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"success": True, "automate": "false"})
        hold.assert_awaited_once_with(True)
        self.assertEqual(
            self.client.get("/admin/settings", headers=ADMIN).json()["automate"], "false"
        )

    def test_player_routes_call_librespot(self):
        previous = self.patch(main.librespot, "previous", support.mock.AsyncMock())
        play_pause = self.patch(main.librespot, "play_pause", support.mock.AsyncMock())
        for action in ("next", "prev", "playpause"):
            with self.subTest(action=action):
                resp = self.client.post(f"/admin/player/{action}", headers=ADMIN)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"success": True})
        self.skip.assert_awaited_once()
        previous.assert_awaited_once()
        play_pause.assert_awaited_once()

    def test_unknown_action_is_400(self):
        resp = self.client.post("/admin/player/stop", headers=ADMIN)
        self.assertEqual(resp.status_code, 400)

    def test_playback_failure_is_502(self):
        self.skip.side_effect = ValueError("Failed to skip track (HTTP 500)")
        resp = self.client.post("/admin/player/next", headers=ADMIN)
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["detail"], "Failed to skip track (HTTP 500)")

    def test_playing_state_from_poller(self):
        main.spotify_playing["value"] = True
        self.assertEqual(
            self.client.get("/admin/playback", headers=ADMIN).json(),
            {"playing": True, "track": None, "next": None},
        )
        main.spotify_playing["value"] = None

    def set_snapshot(self, age, next_song=None, **current):
        """Pretend the poller read this track `age` seconds ago, with `next_song` queued after it."""
        self.patch(main, "latest_snapshot", {
            "current": track(**current),
            "queue": [next_song] if next_song else [],
            "polled_at": None,
            "monotonic": time.monotonic() - age,
        })

    def test_next_track_comes_from_the_poller_snapshot(self):
        queued = track("song2", playing=False)
        self.set_snapshot(0.5, next_song=queued, songid="song1", playing=True)
        body = self.client.get("/admin/playback", headers=ADMIN).json()
        self.assertEqual(body["next"], {
            "songid": "song2",
            "title": "Song song2",
            "artist": "Artist",
            "album": "Album",
            "cover": "",
        })
        self.skip.assert_not_awaited()

    def test_no_queued_track_gives_null_next(self):
        self.set_snapshot(0.5, songid="song1", playing=True)
        self.assertIsNone(self.client.get("/admin/playback", headers=ADMIN).json()["next"])

    def test_stale_snapshot_has_no_next_track(self):
        self.set_snapshot(main.REALTIME_SNAPSHOT_MAX_AGE + 1, next_song=track("song2"),
                          songid="song1", playing=True)
        self.assertIsNone(self.client.get("/admin/playback", headers=ADMIN).json()["next"])

    def test_track_position_advances_while_playing(self):
        self.set_snapshot(2.0, songid="song1", playing=True, progress_ms=1000)
        body = self.client.get("/admin/playback", headers=ADMIN).json()
        self.assertEqual(body["track"]["songid"], "song1")
        self.assertEqual(body["track"]["title"], "Song song1")
        self.assertEqual(body["track"]["artist"], "Artist")
        self.assertEqual(body["track"]["duration_ms"], 200000)
        self.assertGreaterEqual(body["track"]["progress_ms"], 3000)
        self.assertLess(body["track"]["progress_ms"], 4000)

    def test_paused_track_is_shown_at_its_position(self):
        self.set_snapshot(2.0, songid="song1", playing=False, progress_ms=1000)
        body = self.client.get("/admin/playback", headers=ADMIN).json()
        self.assertEqual(body["track"]["progress_ms"], 1000)

    def test_stale_snapshot_has_no_track(self):
        self.set_snapshot(main.REALTIME_SNAPSHOT_MAX_AGE + 1, songid="song1", playing=True)
        self.assertIsNone(self.client.get("/admin/playback", headers=ADMIN).json()["track"])

    def test_idle_player_has_no_track(self):
        self.set_snapshot(0.0, songid="", playing=False)
        self.assertIsNone(self.client.get("/admin/playback", headers=ADMIN).json()["track"])


if __name__ == "__main__":
    support.unittest.main()
