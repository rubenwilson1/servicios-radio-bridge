"""Regression tests for programme playlist routing, without audio or Qt."""
import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8-sig"))
def method(name):
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {'logging': Mock(), 'Qt': SimpleNamespace(UserRole=32)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<programme>", "exec"), ns)
    if name == '_duck_ramp':
        native_tree = ast.parse((Path(__file__).resolve().parents[1] / 'native_mixer.py').read_text(encoding='utf-8-sig'))
        ramp_node = next(n for n in native_tree.body if isinstance(n, ast.FunctionDef) and n.name == 'duck_ramp')
        ns['_lib'] = None
        exec(compile(ast.Module(body=[ramp_node], type_ignores=[]), '<native fallback>', 'exec'), ns)
    return ns[name]

class ProgrammeTests(unittest.TestCase):
    def principal(self, row, queue=()):
        tracks = Mock()
        tracks.count.return_value = 3
        tracks.currentRow.return_value = row
        tracks.get_item_path.side_effect = lambda item: 'music.mp3'
        jingles = Mock()
        jingles.count.return_value = 1
        jingles.item.return_value.data.return_value = 'jingle.mp3'
        obj = SimpleNamespace(
            deck_sintonias_list=jingles, _programme_deck=1, _playing_row=row, list_tracks=tracks,
            _priority_queue=list(queue), relay_live=False, _event_lock=False,
            _dtmf_active=False, _pending_scheduled_events=[],
            _hidden_event_active=lambda: False, _automatic_time_is_playing=lambda: False,
            audio_engine=SimpleNamespace(master_bus=SimpleNamespace(remote_audio=SimpleNamespace(receivers=[]))),
            _play_deck=Mock(), _play_sintonias=Mock(return_value=True))
        obj._prune_priority_queue = lambda: method('_prune_priority_queue')(obj)
        return obj
    def test_principal_wrap(self):
        obj = self.principal(2)
        method("_next_track_deck")(obj, 1, auto_advance=True)
        obj.list_tracks.setCurrentRow.assert_called_once_with(0)
        obj._play_deck.assert_called_once_with(1, auto_advance=True)
        obj._play_sintonias.assert_not_called()
    def test_principal_middle(self):
        obj = self.principal(0)
        method("_next_track_deck")(obj, 1, auto_advance=True)
        obj.list_tracks.setCurrentRow.assert_called_once_with(1)
        obj._play_sintonias.assert_not_called()
    def test_explicit_queue_switch(self):
        obj = self.principal(2, [(2, "jingle.mp3")])
        method("_next_track_deck")(obj, 1, auto_advance=True)
        obj._play_sintonias.assert_called_once_with(queued_path="jingle.mp3")
        obj._play_deck.assert_not_called()
    def test_stale_principal_advance(self):
        obj = self.principal(2)
        obj._programme_deck = 2
        method("_next_track_deck")(obj, 1, auto_advance=True)
        obj._play_deck.assert_not_called()
        obj._play_sintonias.assert_not_called()
    def test_invalid_queue_origin(self):
        obj = self.principal(2, [(3, "aux.mp3")])
        method("_next_track_deck")(obj, 1, auto_advance=True)
        obj.list_tracks.setCurrentRow.assert_called_once_with(0)
        obj._play_sintonias.assert_not_called()

    def test_orphaned_jingle_does_not_switch_principal(self):
        obj = self.principal(2, [(2, "removed.mp3")])
        method("_next_track_deck")(obj, 1, auto_advance=True)
        self.assertEqual(obj._priority_queue, [])
        obj._play_sintonias.assert_not_called()
        obj.list_tracks.setCurrentRow.assert_called_once_with(0)

    def test_queue_preserves_valid_order_and_origin(self):
        obj = self.principal(2, [(2, "removed.mp3"), (1, "music.mp3"),
                                 (2, "jingle.mp3"), (1, "jingle.mp3")])
        obj._prune_priority_queue()
        self.assertEqual(obj._priority_queue, [(1, "music.mp3"), (2, "jingle.mp3")])

    def test_sintonias_unauthorized(self):
        obj = SimpleNamespace(_programme_deck=1)
        fn = method("_play_sintonias")
        fn.__globals__["logging"] = Mock()
        self.assertFalse(fn(obj))
        self.assertEqual(obj._programme_deck, 1)

    def test_sintonias_stale_advance(self):
        obj = SimpleNamespace(_programme_deck=1)
        self.assertFalse(method("_advance_secondary_playlist")(obj, 2))

    def test_sintonias_wrap(self):
        widget = Mock()
        widget.count.return_value = 3
        widget.item.return_value.data.return_value = "jingle.mp3"
        obj = SimpleNamespace(_programme_deck=2, _secondary_playing_rows={2: 2},
                              _priority_queue=[], deck_sintonias_list=widget,
                              deck_auxiliar_list=Mock(), _play_sintonias=Mock(return_value=True))
        obj._prune_priority_queue = lambda: method("_prune_priority_queue")(obj)
        fn = method("_advance_secondary_playlist")
        fn.__globals__.update(os=SimpleNamespace(path=SimpleNamespace(isfile=lambda p: True)),
                              Qt=SimpleNamespace(UserRole=32))
        self.assertTrue(fn(obj, 2))
        widget.setCurrentRow.assert_called_once_with(0)
        obj._play_sintonias.assert_called_once_with(auto_advance=True)

    def test_retired_principal_completion(self):
        deck = SimpleNamespace(deck_num=1, _play_token=7, is_playing=False)
        event = {"_wait_for_tracks": [(1, 7), (2, 9)]}
        obj = SimpleNamespace(_programme_deck=2, _hidden_event_playback=None,
            _pending_scheduled_events=[event], _blocked_events=[], _dtmf_events=[],
            _automatic_time_playback=None, audio_engine=SimpleNamespace(
                principal_decks=[deck], player_principal=deck,
                player_sintonias=SimpleNamespace(deck_num=2),
                player_auxiliar=SimpleNamespace(deck_num=3),
                master_bus=SimpleNamespace(remote_audio=SimpleNamespace(receivers=[]))),
            _advance_secondary_playlist=Mock(), _next_track_deck=Mock())
        method("_on_deck_track_finished")(obj, 1, 7)
        self.assertEqual(event["_wait_for_tracks"], [(2, 9)])
        obj._advance_secondary_playlist.assert_not_called()
        obj._next_track_deck.assert_not_called()

    def test_stale_transition_token(self):
        deck = SimpleNamespace(deck_num=1, _play_token=8)
        obj = SimpleNamespace(audio_engine=SimpleNamespace(principal_decks=[deck],
            player_sintonias=SimpleNamespace(deck_num=2),
            player_auxiliar=SimpleNamespace(deck_num=3)), _next_track_deck=Mock())
        obj._prune_priority_queue = Mock()
        obj._prune_priority_queue = lambda: method("_prune_priority_queue")(obj)
        method("_transition_ready")(obj, 1, 7)
        obj._next_track_deck.assert_not_called()

    def test_inactive_principal_transition(self):
        deck = SimpleNamespace(deck_num=1, _play_token=7, is_playing=True)
        obj = SimpleNamespace(_programme_deck=2, audio_engine=SimpleNamespace(
            principal_decks=[deck], player_principal=deck,
            player_sintonias=SimpleNamespace(deck_num=2),
            player_auxiliar=SimpleNamespace(deck_num=3)),
            _hidden_event_active=lambda: False, _next_track_deck=Mock(),
            _advance_secondary_playlist=Mock())
        obj._prune_priority_queue = lambda: method("_prune_priority_queue")(obj)
        method("_transition_ready")(obj, 1, 7)
        obj._next_track_deck.assert_not_called()
        obj._advance_secondary_playlist.assert_not_called()

    def test_hourly_overlap_keeps_sintonias(self):
        deck = SimpleNamespace(deck_num=1, _play_token=7, is_playing=True)
        obj = SimpleNamespace(_programme_deck=2, _time_fade_token=(deck, 7),
            _event_lock=False, relay_live=False, _pending_scheduled_events=[],
            _priority_queue=[], list_tracks=Mock(), deck_sintonias_list=Mock(),
            audio_engine=SimpleNamespace(principal_decks=[deck], player_principal=deck,
                player_sintonias=SimpleNamespace(deck_num=2),
                player_auxiliar=SimpleNamespace(deck_num=3), time_fades={"overlap": 1}),
            _hidden_event_active=lambda: False, _next_track_deck=Mock(),
            _advance_secondary_playlist=Mock(return_value=True))
        obj.list_tracks.count.return_value = 3
        obj.deck_sintonias_list.count.return_value = 3
        obj._prune_priority_queue = lambda: method("_prune_priority_queue")(obj)
        method("_transition_ready")(obj, 1, 7)
        obj._advance_secondary_playlist.assert_called_once_with(2)
        obj._next_track_deck.assert_not_called()
        self.assertFalse(obj._hourly_sintonias_overlap)
        self.assertIsNone(obj._time_fade_token)

    def test_deferred_hourly_preserves_scheduled_time(self):
        import datetime
        scheduled = datetime.datetime(2026, 12, 1, 12, 0)
        deck = SimpleNamespace(_play_token=7, is_playing=False)
        obj = SimpleNamespace(_deferred_hourly_announcement=(deck, 7),
            _deferred_hourly_time=scheduled,
            _start_automatic_hourly_announcement=Mock(return_value=True))
        self.assertTrue(method("_finish_deferred_hourly_announcement")(obj))
        obj._start_automatic_hourly_announcement.assert_called_once_with(scheduled)
        self.assertIsNone(obj._deferred_hourly_announcement)
        self.assertIsNone(obj._deferred_hourly_time)

    def test_hourly_filename_12_hour_midnight(self):
        import datetime
        obj = SimpleNamespace(audio_engine=SimpleNamespace(time_announcement_format=12))
        fn = method("_time_announcement_filename")
        self.assertEqual(fn(obj, datetime.datetime(2026, 12, 1, 0, 0)),
                         fn(obj, datetime.datetime(2026, 12, 1, 12, 0)))

    def test_tok_fade_five_second_envelope(self):
        gain = method("_toks_fade_gain")
        for now, expected in [(49, 1), (50, 1), (51, .8), (52, .6),
                              (53, .4), (54, .2), (55, 0), (56, 0)]:
            with self.subTest(now=now):
                self.assertAlmostEqual(gain(55, now), expected)
        self.assertEqual(gain(0, 55), 1)

    def test_delayed_event_busy_on_either_programme_deck(self):
        fn = method("_programme_track_busy")
        from itertools import product
        for principal, alternate, sintonias, silence in product((False, True), repeat=4):
            with self.subTest(principal=principal, alternate=alternate, sintonias=sintonias, silence=silence):
                active = SimpleNamespace(is_playing=principal)
                standby = SimpleNamespace(is_playing=alternate)
                obj = SimpleNamespace(audio_engine=SimpleNamespace(
                    player_principal=active,
                    principal_decks=[active, standby],
                    player_sintonias=SimpleNamespace(is_playing=sintonias)),
                    _silence_timer=SimpleNamespace(isActive=lambda: silence))
                self.assertEqual(fn(obj), principal or alternate or sintonias or silence)

    def test_unlocked_m3u_waits_for_current_track(self):
        from collections import deque
        event = {"action": "Reproducir Archivo", "param": "show.m3u", "immediate": False}
        obj = SimpleNamespace(_event_lock=None, _blocked_events=deque([event]),
            _pending_scheduled_events=deque(), _check_pending_expiry=Mock(),
            audio_engine=SimpleNamespace(scheduler_paused=False,
                principal_decks=[SimpleNamespace(deck_num=1, _play_token=7, is_playing=True), SimpleNamespace(deck_num=5, _play_token=8, is_playing=False)],
                player_sintonias=SimpleNamespace(deck_num=2, _play_token=9, is_playing=False)),
            _automatic_time_is_playing=lambda: False, _programme_track_busy=lambda: True,
            _execute_scheduled_event=Mock())
        fn = method("_check_event_lock")
        speech = Mock()
        fn.__globals__["accessibility"] = speech
        queue = method("_queue_pending_events")
        queue.__globals__.update(accessibility=speech, time=SimpleNamespace(monotonic=lambda: 100.0))
        obj._queue_pending_events = lambda events, front=False: queue(obj, events, front)
        self.assertFalse(fn(obj))
        expected = dict(event, _queued_at=100.0, _waiting_announced=True, _wait_for_tracks=[(1, 7)])
        self.assertEqual(list(obj._pending_scheduled_events), [expected])
        obj._execute_scheduled_event.assert_not_called()
        self.assertFalse(obj._blocked_events)
        speech.speak_player.assert_any_call("Evento sin nombre en espera", interrupt=False)
        obj._queue_pending_events([obj._pending_scheduled_events.popleft()], front=True)
        self.assertEqual(list(obj._pending_scheduled_events), [expected])
        self.assertEqual(sum(call.args[0] == "Evento sin nombre en espera"
                             for call in speech.speak_player.call_args_list), 1)

    def test_options_restore_thread_interval_on_cancel_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                system = Mock()
                system.getswitchinterval.return_value = .005
                dialog = Mock()
                dialog.exec.return_value = 0
                factory = Mock(return_value=dialog)
                if fail:
                    factory.side_effect = RuntimeError("construction")
                fn = method("_show_settings_dialog")
                fn.__globals__.update(sys=system, AudioSettingsDialog=factory,
                    QDialog=SimpleNamespace(Accepted=1), time=SimpleNamespace(perf_counter=lambda: 1.0))
                if fail:
                    with self.assertRaises(RuntimeError):
                        fn(SimpleNamespace())
                else:
                    fn(SimpleNamespace())
                    dialog.save_settings.assert_not_called()
                self.assertEqual([c.args[0] for c in system.setswitchinterval.call_args_list], [.001, .005])

    def test_lazy_tabs_ignore_other_pages_and_already_loaded(self):
        for name, attr, builder in (("_ensure_vst_tab", "_vst_placeholder", "_build_vst_tab"),
                                    ("_ensure_encoder_tab", "_encoder_placeholder", "_build_encoder_tab")):
            fn = method(name)
            obj = SimpleNamespace(tabs=Mock())
            setattr(obj, builder, Mock())
            for placeholder in (object(), None):
                setattr(obj, attr, placeholder)
                obj.tabs.widget.return_value = object()
                fn(obj, 0)
                getattr(obj, builder).assert_not_called()


    def test_ducking_ramp_independent_speeds(self):
        ramp = method("_duck_ramp")
        self.assertEqual(ramp(1.0, .3, 0, 500, 480, 48000), (.3, .3))
        start, end = ramp(1.0, .3, 100, 500, 480, 48000)
        self.assertAlmostEqual(start, 1.0)
        self.assertAlmostEqual(end, .9)
        start, end = ramp(.3, 1.0, 100, 500, 480, 48000)
        self.assertAlmostEqual(end, .32)
        self.assertEqual(ramp(.31, .3, 100, 500, 480, 48000), (.31, .3))

    def test_ducking_manual_and_voice_priority_without_input_mutation(self):
        cfg = SimpleNamespace(ducking_voice_enabled=True,
            ducking_voice_sources=["mic_1", "line_2"],
            ducking_voice_threshold_db=-35, ducking_voice_hold_ms=350,
            ducking_attenuation_pct=20, ducking_voice_pct=40,
            ducking_manual_down_ms=0, ducking_manual_up_ms=0,
            ducking_voice_down_ms=0, ducking_voice_up_ms=0,
            mic1_active=True, line2_active=True)
        clock = SimpleNamespace(now=10.0)
        # Scalar stand-in for the RMS calculation; no audio dependencies in CI.
        class Block:
            def __init__(self, rms):
                self.rms = rms
            def __mul__(self, other):
                return self.rms ** 2
        import math
        np_stub = SimpleNamespace(sqrt=math.sqrt, max=lambda x: x,
                                  mean=lambda x, axis: x)
        fn = method("_ducking_envelope")
        fn.__globals__.update(audio_config=cfg, np=np_stub, voice_rms=lambda block: block.rms,
                              duck_control=lambda *args: None,
                              time=SimpleNamespace(monotonic=lambda: clock.now))
        bus = SimpleNamespace(block_size=480, sample_rate=48000,
                              manual_ducking=False, _duck_ramp=method("_duck_ramp"))
        inputs = {"mic_1": Block(.1), "line_2": Block(0)}
        self.assertAlmostEqual(fn(bus, inputs), .4)
        bus.manual_ducking = True
        self.assertAlmostEqual(fn(bus, inputs), .2)
        bus.manual_ducking = False
        self.assertAlmostEqual(fn(bus, inputs), .4)
        inputs["mic_1"] = Block(0)
        clock.now = 10.2
        self.assertAlmostEqual(fn(bus, inputs), .4)
        clock.now = 10.4
        self.assertAlmostEqual(fn(bus, inputs), 1.0)
        inputs["line_2"] = Block(.1)
        self.assertAlmostEqual(fn(bus, inputs), .4)
        cfg.ducking_voice_enabled = False
        self.assertAlmostEqual(fn(bus, inputs), 1.0)
        self.assertTrue(cfg.mic1_active)
        self.assertTrue(cfg.line2_active)
        self.assertEqual(inputs["line_2"].rms, .1)

if __name__ == "__main__":
    unittest.main()
