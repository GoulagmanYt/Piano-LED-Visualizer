"""Musical behavior through the public learning player, without a MIDI device."""

import mido
import pytest
from test_learnmidi_playback import play


def melody(player, monkeypatch, batches):
    player.practice = 0
    iterator = iter(batches)
    calls = []

    def drain():
        calls.append(player.clock.now)
        if len(calls) > 10:
            player.is_started_midi = False
            pytest.fail("the player did not accept the expected chord")
        return next(iterator, [])

    monkeypatch.setattr(player.input_adapter, "drain_note_events", drain)
    return calls


def test_mixed_hand_chord_scores_the_target_hands_using_input_timestamps(player, monkeypatch):
    melody(player, monkeypatch, [[
        (mido.Message("note_on", note=60), 1.10),
        (mido.Message("note_on", note=48), 1.20),
    ]])
    monkeypatch.setattr("lib.learnmidi.time.time", lambda: 1_000_000_000)
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=48, channel=2),
                  mido.Message("note_off", note=48, channel=2, time=480)])
    assert [point[0] for point in player.right_hand_timing] == [0.0]
    assert [point[1] for point in player.right_hand_timing] == pytest.approx([0.10])
    assert [point[0] for point in player.left_hand_timing] == [0.0]
    assert [point[1] for point in player.left_hand_timing] == pytest.approx([0.20])


def test_positive_delta_on_meta_separates_chords(player, monkeypatch):
    calls = melody(player, monkeypatch, [
        [(mido.Message("note_on", note=60), 1.10)],
        [(mido.Message("note_on", note=64), 1.60)],
    ])
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.MetaMessage("marker", text="next", time=480),
                  mido.Message("note_on", note=64, channel=1),
                  mido.Message("note_off", note=64, channel=1, time=480)])
    assert len(calls) == 2
    assert [point[0] for point in player.right_hand_timing] == pytest.approx([0.0, 0.5])
    assert [point[1] for point in player.right_hand_timing] == pytest.approx([0.10, 0.10])


def test_repressing_one_chord_note_does_not_farm_score(player, monkeypatch):
    melody(player, monkeypatch, [[
        (mido.Message("note_on", note=60), 1.10),
        (mido.Message("note_off", note=60), 1.11),
        (mido.Message("note_on", note=60), 1.12),
        (mido.Message("note_on", note=64), 1.13),
    ]])
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=64, channel=1),
                  mido.Message("note_off", note=60, channel=1, time=480)])
    assert len(player.right_hand_timing) == 2
    assert player.score_manager.get_combo() == 2


def test_hidden_wrong_note_still_penalizes_and_counts_a_mistake(player, monkeypatch):
    player.show_wrong_notes = 0
    melody(player, monkeypatch, [[
        (mido.Message("note_on", note=65), 1.10),
        (mido.Message("note_on", note=60), 1.20),
    ]])
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_off", note=60, channel=1, time=480)])
    assert player.mistakes_count == 1
    assert player.right_hand_mistakes == [0.0]


def test_a_final_chord_with_no_later_note_event_is_awaited(player, monkeypatch):
    calls = melody(player, monkeypatch, [[(mido.Message("note_on", note=60), 1.10)]])
    play(player, [mido.Message("note_on", note=60, channel=1)])
    assert len(calls) == 1
    assert len(player.right_hand_timing) == 1


def test_loading_many_tracks_keeps_protocol_channels_and_assigns_only_two_hands(player, song_path):
    song = mido.MidiFile()
    song.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000)]))
    for index in range(20):
        song.tracks.append(mido.MidiTrack([mido.Message("note_on", note=40 + index, channel=index % 16)]))
    song.save(song_path)
    player.load_midi(song_path.name)
    assert player.loading == 4
    notes = [(i, msg) for i, msg in enumerate(player.song_tracks) if msg.type == "note_on"]
    assert [msg.channel for _, msg in notes] == [i % 16 for i in range(20)]
    assert [player.song_hands[i] for i, _ in notes] == [1, 2] + [0] * 18


def test_one_playable_track_after_conductor_is_right_hand(player, song_path):
    song = mido.MidiFile()
    song.tracks.extend([mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000)]),
                        mido.MidiTrack([mido.Message("note_on", note=60, channel=0)])])
    song.save(song_path)
    player.load_midi(song_path.name)
    assert player.loading == 4
    index = next(i for i, msg in enumerate(player.song_tracks) if msg.type == "note_on")
    assert player.song_hands[index] == 1
    assert player.song_tracks[index].channel == 0


def test_note_off_on_one_input_channel_does_not_release_another(player, monkeypatch):
    melody(player, monkeypatch, [[
        (mido.Message("note_on", note=60, channel=0), 1.10),
        (mido.Message("note_on", note=60, channel=1), 1.11),
        (mido.Message("note_off", note=60, channel=0), 1.12),
        (mido.Message("note_on", note=64, channel=0), 1.13),
    ]])
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=64, channel=1)])
    assert player.learning_state == "stopped"
    assert player.score_manager.get_combo() == 2


def test_pending_accompaniment_survives_wrong_key_and_keeps_original_channel(player, monkeypatch):
    player.hands = 1
    melody(player, monkeypatch, [[
        (mido.Message("note_on", note=65), 1.10),
        (mido.Message("note_on", note=60), 1.20),
    ]])
    # Accompaniment occurs before the target in the same MIDI tick group.
    player.song_hands = [2, 1, 2]
    play(player, [mido.Message("note_on", note=48, channel=7),
                  mido.Message("note_on", note=60, channel=4),
                  mido.Message("note_off", note=48, channel=7, time=480)])
    assert [(msg.type, msg.channel, msg.note) for msg, _ in player.sent] == [
        ("note_on", 7, 48), ("note_off", 7, 48)]
    assert player.mistakes_count == 1


def test_stop_uses_nonblocking_panic_and_start_waits_until_it_finishes(player, monkeypatch):
    from unittest.mock import Mock

    request = Mock(return_value=True)
    player.midiports.request_all_notes_off = request
    player.stop_learning()
    request.assert_called_once()
    player.midiports.send_all_notes_off.assert_not_called()
    player.midiports.is_silencing_output = lambda: True
    run = Mock()
    monkeypatch.setattr(player, "_run_learning", run)
    player.learn_midi()
    run.assert_not_called()
    assert player.stop_event.is_set()



@pytest.mark.parametrize("release_in_same_batch", [True, False])
def test_melody_advances_through_a_quick_tap_with_real_queues(player, monkeypatch, release_in_same_batch):
    player.practice = 0
    queues = player.midiports.queues
    wait = player._wait_or_stopped
    waits_for_input = 0

    def play_input(delay):
        nonlocal waits_for_input
        if delay == 1:
            queues.enqueue_live(mido.Message("note_on", note=60), 1.10)
            if release_in_same_batch:
                queues.enqueue_live(mido.Message("note_off", note=60), 1.12)
        elif delay == 0.001:
            waits_for_input += 1
            if waits_for_input > 4:
                player.stop_event.set()
        elif delay >= 0.49:
            if not release_in_same_batch:
                queues.enqueue_live(mido.Message("note_off", note=60), 1.12)
            queues.enqueue_live(mido.Message("note_on", note=64), 1.60)
        return wait(delay)

    monkeypatch.setattr(player, "_wait_or_stopped", play_input)
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=64, channel=1, time=480)])
    assert [position for position, _ in player.right_hand_timing] == [0.0, 0.5]
    assert len(queues.drain_live_for_visualizer()) == 3


def test_rhythm_scores_in_timed_intervals_without_delaying_accompaniment(player, monkeypatch):
    player.practice = 1
    player.hands = 1
    player.song_hands = [1, 2, 1, 2]
    queues = player.midiports.queues
    wait = player._wait_or_stopped

    def play_input(delay):
        if delay == 1:
            for msg, timestamp in [
                (mido.Message("note_on", note=65), 1.10),
                (mido.Message("note_off", note=65), 1.11),
                (mido.Message("note_on", note=60), 1.20),
                (mido.Message("note_off", note=60), 1.21),
                (mido.Message("note_on", note=64), 1.50),
            ]:
                queues.enqueue_live(msg, timestamp)
        return wait(delay)

    monkeypatch.setattr(player, "_wait_or_stopped", play_input)
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=48, channel=2),
                  mido.Message("note_on", note=64, channel=1, time=480),
                  mido.Message("note_off", note=48, channel=2, time=480)])
    assert player.right_hand_mistakes == [0.0]
    assert [timing[0] for timing in player.right_hand_timing] == [0.0, 0.5]
    assert [timing[1] for timing in player.right_hand_timing] == pytest.approx([0.20, 0.0])
    assert [(msg.note, due) for msg, due in player.sent] == [(48, 1.0), (48, 2.0)]


def test_preview_reuses_the_indexed_scan_and_recomputes_after_a_setting_change(player):
    class ObservedTrack(list):
        reads = 0

        def __getitem__(self, index):
            assert not isinstance(index, slice)
            self.reads += 1
            return super().__getitem__(index)

    player.song_tracks = ObservedTrack([
        mido.Message("note_on", note=64, channel=1),
        mido.Message("note_on", note=67, channel=2, time=480),
    ] * 1000)
    player.practice = 0
    player.show_future_notes = 1
    player.predict_future_notes(0, len(player.song_tracks), {60})
    first_reads = player.song_tracks.reads
    for _ in range(10):
        player.predict_future_notes(0, len(player.song_tracks), {60})
    assert player.song_tracks.reads == first_reads

    player.hands = 2
    player.predict_future_notes(0, len(player.song_tracks), {60})
    assert player.song_tracks.reads > first_reads



def test_melody_keeps_the_unassigned_suffix_for_the_next_chord(player, monkeypatch):
    player.practice = 0
    queues = player.midiports.queues
    wait = player._wait_or_stopped

    def play_input(delay):
        if delay == 1:
            for msg, timestamp in [
                (mido.Message("note_on", note=60), 1.10),
                (mido.Message("note_on", note=60, velocity=0), 1.12),
                (mido.Message("note_on", note=64), 1.50),
            ]:
                queues.enqueue_live(msg, timestamp)
        if player.clock.now > 1.6:
            player.stop_event.set()
        return wait(delay)

    monkeypatch.setattr(player, "_wait_or_stopped", play_input)
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=64, channel=1, time=480)])
    assert [position for position, _ in player.right_hand_timing] == [0.0, 0.5]
    assert player.mistakes_count == 0


def test_loop_cutover_discards_old_events_before_the_first_new_tap(player, monkeypatch):
    player.practice = 0
    player.is_loop_active = True
    queues = player.midiports.queues
    wait = player._wait_or_stopped
    loop = 0

    def play_input(delay):
        nonlocal loop
        if delay == 1:
            loop += 1
            if loop == 1:
                queues.enqueue_live(mido.Message("note_on", note=60), 1.10)
                queues.enqueue_live(mido.Message("note_on", note=65), 2.10)
            else:
                player.is_loop_active = False
                queues.enqueue_live(mido.Message("note_on", note=60), 2.25)
        if player.clock.now > 2.5:
            player.stop_event.set()
        return wait(delay)

    monkeypatch.setattr(player, "_wait_or_stopped", play_input)
    play(player, [mido.Message("note_on", note=60, channel=1)])
    assert loop == 2
    assert player.right_hand_timing == [(0.0, 0.25)]
    assert player.mistakes_count == 0



def test_mode_switch_keeps_first_input_from_the_new_mode(player, monkeypatch):
    player.practice = 0
    queues = player.midiports.queues
    consume = player._consume_learning_notes
    observed_depths = []

    def switch_before_read(*args, **kwargs):
        if kwargs["mode"] == 0:
            player.practice = 1
            queues.enqueue_live(mido.Message("note_on", note=60))
            result = consume(*args, **kwargs)
            observed_depths.append(queues.snapshot_depths()["learning_input"])
            return result
        return consume(*args, **kwargs)

    monkeypatch.setattr(player, "_consume_learning_notes", switch_before_read)
    play(player, [mido.Message("note_on", note=60, channel=1)])
    assert observed_depths == [1]


@pytest.mark.parametrize("late_callback", [False, True])
def test_rhythm_scores_boundary_backlog_for_the_original_target(player, monkeypatch, late_callback):
    player.practice = 1
    player.hands = 1
    player.song_hands = [1, 1, 2, 1]
    queues = player.midiports.queues
    original_wait = player._wait_or_stopped
    original_render = player._render_learning_note
    published = player._publish_score
    accompaniment = []
    sent = False

    def wait(delay):
        nonlocal sent
        result = original_wait(delay)
        if not late_callback and delay > 0 and player.clock.now == 1.5 and not sent:
            sent = True
            for _ in range(128):
                queues.enqueue_live(mido.Message("note_off", note=60), 1.49)
            queues.enqueue_live(mido.Message("note_on", note=60), 1.49)
        return result

    def render(message, *args):
        nonlocal sent
        if late_callback and message.note == 64 and not sent:
            sent = True
            queues.enqueue_live(mido.Message("note_on", note=60), 1.49)
        return original_render(message, *args)

    def publish_score():
        player.clock.now += 0.02
        published()

    def schedule(message, *, due_time, source):
        accompaniment.append((message.note, due_time, player.clock.now))

    monkeypatch.setattr(player, "_wait_or_stopped", wait)
    monkeypatch.setattr(player, "_render_learning_note", render)
    monkeypatch.setattr(player, "_publish_score", publish_score)
    monkeypatch.setattr(player.midiports, "schedule_rtp_message", schedule)
    play(player, [mido.Message("note_on", note=60, channel=1),
                  mido.Message("note_on", note=64, channel=1, time=480),
                  mido.Message("note_on", note=48, channel=2),
                  mido.Message("note_off", note=64, channel=1, time=480)])
    assert player.right_hand_timing == [(0.0, pytest.approx(0.49))]
    assert accompaniment == [(48, 1.5, 1.5)]
    assert player.mistakes_count == 0


def test_preview_replaces_retired_lights_and_redraws_after_its_layer_is_reset(player, monkeypatch):
    class Layer:
        def __init__(self):
            self.pixels = {}

        def setPixelColor(self, index, color):
            self.pixels[index] = color

        def clearPixel(self, index):
            self.pixels.pop(index, None)

        def show(self):
            pass

    monkeypatch.setattr("lib.learnmidi.get_note_position", lambda note, *_: note)
    player._learning_strip = Layer()
    player._preview_strip = Layer()
    player._learning_strip.setPixelColor(60, 42)
    player.song_tracks = [mido.Message("note_on", note=64, channel=1),
                          mido.Message("note_on", note=67, channel=2)]
    player.practice = 0
    player.show_future_notes = 1
    player.predict_future_notes(0, 2, {60})
    assert sorted(player._preview_strip.pixels) == [64, 67]

    player.hands = 2
    player.predict_future_notes(0, 2, {60})
    assert sorted(player._preview_strip.pixels) == [67]
    player._preview_strip.clearPixel(67)
    player.predict_future_notes(0, 2, {60})
    assert sorted(player._preview_strip.pixels) == [67]

    player.show_future_notes = 0
    player.predict_future_notes(0, 2, {60})
    assert player._preview_strip.pixels == {}
    assert player._learning_strip.pixels == {60: 42}
