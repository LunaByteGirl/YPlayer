"""Livestreams: werden gestreamt statt geladen, verbinden sich nach Abbrüchen neu und scheitern
ohne Schleife, wenn sie nie anlaufen (z.B. Qt-Versionen ohne Netzwerk-Streaming).

Kein Netzwerk, kein Audio-Backend: Player und Download-Worker sind Attrappen (siehe test_mut_playback).
"""
import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtMultimedia import QMediaPlayer

from test_mut_playback import FakeDownload, downloads, env, make_track, queue, record, win  # noqa: F401

PLAYING = QMediaPlayer.PlaybackState.PlayingState
PAUSED = QMediaPlayer.PlaybackState.PausedState
STATUS = QMediaPlayer.MediaStatus
URL = "https://manifest.googlevideo.com/api/manifest/hls_playlist/id/x/playlist/index.m3u8"


@pytest.fixture
def live(queue, downloads):  # noqa: F811
    """Warteschlange mit drei ungecachten Titeln; Titel 2 (Index 1) läuft als Livestream."""
    w = queue(3, cached=False)
    w.play_index(1)
    w._on_download_live(w._download_token, w.queue[1], URL)
    w.player.playbackState.return_value = PLAYING
    w.player.source.return_value.isEmpty.return_value = False
    return w


def running(w, position=5000):
    """Die Position des Streams bewegt sich: er ist angelaufen."""
    w.player.position.return_value = position
    w.on_position_changed(position)


def test_live_stream_is_played_from_its_url(live):
    live.player.setSource.assert_called_with(QUrl(URL))
    live.player.play.assert_called()
    assert live._is_live_playback() and live._current_audio_path is None
    assert live.lbl_stream_status.text() == "LIVE"
    assert live.lbl_total.text() == "LIVE"
    live.on_duration_changed(0)
    assert live.lbl_total.text() == "LIVE"


def test_foreign_stream_url_is_refused_by_the_window_too(queue, downloads):  # noqa: F811
    w = queue(2, cached=False)
    w.play_index(0)
    w._on_download_live(w._download_token, w.queue[0], "https://evil.example/index.m3u8")
    assert not w._is_live_playback()
    assert all(c.args != (QUrl("https://evil.example/index.m3u8"),) for c in w.player.setSource.call_args_list)
    assert w.lbl_stream_status.text().startswith("FEHLER")


def test_stale_live_result_is_ignored(queue, downloads):  # noqa: F811
    w = queue(2, cached=False)
    w.play_index(0)
    token = w._download_token
    w.play_index(1)
    w._on_download_live(token, w.queue[0], URL)
    assert not w._is_live_playback()


def test_dropped_stream_reconnects_instead_of_skipping(live, monkeypatch, downloads):  # noqa: F811
    running(live)
    retries = record(monkeypatch, live, "_schedule_retry")
    live.on_media_status_changed(STATUS.EndOfMedia)
    assert len(retries) == 1
    assert live.current_index == 1 and not live._is_live_playback()
    assert live.lbl_stream_status.text().startswith("NEUER VERSUCH")
    # Der neue Versuch verbindet nur neu - er lädt nie die Aufzeichnung herunter
    (delay, generation), _ = retries[0]
    live._retry_current(generation)
    assert live.download_worker.live_only is True
    assert downloads[-1] == live.queue[1]["id"]


def test_every_reconnect_gets_the_full_retry_budget_once_it_runs_again(live, monkeypatch):
    running(live)
    live._track_attempts = 2
    running(live, 9000)
    assert live._track_attempts == 2            # derselbe Stream lief schon: nichts zurückgesetzt
    live._live_started_id = None
    running(live, 10000)
    assert live._track_attempts == 0


def test_stream_that_never_starts_fails_once_without_a_loop(live, monkeypatch):
    """Qt 6.5: "Operation not permitted", Position bleibt 0, Zustand bleibt "spielt"."""
    retries = record(monkeypatch, live, "_schedule_retry")
    live._playback_expected = True
    live.on_player_error(QMediaPlayer.Error.ResourceError, "Operation not permitted")
    assert retries == []
    assert live.lbl_stream_status.text() == "FEHLER: Livestream kann nicht abgespielt werden"
    assert not live._is_live_playback()


def test_player_error_while_running_reconnects(live, monkeypatch):
    running(live)
    retries = record(monkeypatch, live, "_schedule_retry")
    live._playback_expected = True
    live.on_player_error(QMediaPlayer.Error.NetworkError, "Connection reset")
    assert len(retries) == 1


def test_stalled_stream_reconnects(live, monkeypatch):
    running(live)
    retries = record(monkeypatch, live, "_schedule_retry")
    live._recover_stalled_playback(PLAYING)
    assert len(retries) == 1
    live.player.setPosition.assert_not_called()


def test_end_of_media_during_our_own_source_change_is_not_an_interruption(live, monkeypatch):
    retries = record(monkeypatch, live, "_schedule_retry")
    live._ignore_media_end = True
    live.on_media_status_changed(STATUS.EndOfMedia)
    assert retries == [] and live._is_live_playback()


def test_resume_after_pause_jumps_back_to_live(live, downloads):  # noqa: F811
    running(live)
    live.toggle_play_pause()                          # Pause
    live.player.pause.assert_called()
    live.player.playbackState.return_value = PAUSED
    started = len(downloads)
    live.toggle_play_pause()                          # Fortsetzen = neu verbinden
    assert len(downloads) == started + 1
    assert live.download_worker.live_only is True
    assert live.current_index == 1


def test_previous_leaves_a_live_stream_instead_of_seeking(live):
    running(live, 60000)
    live.play_prev()
    live.player.setPosition.assert_not_called()
    assert live.current_index == 0


def test_a_normal_track_after_a_live_one_plays_as_file(live, yp):
    path = yp.CACHE_AUDIO / f"{live.queue[2]['id']}.webm"
    path.write_bytes(b"\0" * 2048)
    live.play_index(2)
    assert not live._is_live_playback()
    assert live._current_audio_path == str(path)
    assert live.lbl_stream_status.text() == "SPIELT"


def test_retrying_another_track_never_uses_live_only(live, downloads):  # noqa: F811
    live._play_automatically(live.play_index, 0, kind="retry")
    assert live.download_worker.live_only is False
    assert live._live_track_id is None


def test_user_choosing_the_live_track_again_starts_normally(live, downloads):  # noqa: F811
    live.play_index(0)
    live.play_index(1)
    assert live.download_worker.live_only is False
