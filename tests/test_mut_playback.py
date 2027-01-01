"""Lückenschluss nach Mutationstests: Wiedergabe-Index, Weiter/Zurück, Wiederholen, Zufall, Vorladen, Queue.

Kein Netzwerk, kein Audio-Backend: der QMediaPlayer des Fensters, yt_dlp.YoutubeDL und der
Prefetch-Worker sind ersetzt; Cache, Favoriten und Verlauf liegen in tmp_path.
"""
import os
import threading
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QRunnable
from PyQt6.QtGui import QPixmap
from PyQt6.QtMultimedia import QMediaPlayer

PLAYING = QMediaPlayer.PlaybackState.PlayingState
STOPPED = QMediaPlayer.PlaybackState.StoppedState
STATUS = QMediaPlayer.MediaStatus


def tid(n):
    return f"track{n:06d}"


def make_track(n):
    return {"id": tid(n), "title": f"Titel {n}", "uploader": f"Künstler {n}", "duration": "3:00", "thumbnail": ""}


@pytest.fixture
def env(yp, monkeypatch, tmp_path):
    """Isolierte Dateien und Attrappen; liefert die Liste der angeforderten Prefetch-IDs."""
    audio = tmp_path / "audio"
    audio.mkdir()
    monkeypatch.setattr(yp, "CACHE_AUDIO", audio)
    monkeypatch.setattr(yp, "FAVORITES_FILE", tmp_path / "favorites.json")
    monkeypatch.setattr(yp, "HISTORY_FILE", tmp_path / "history.json")

    class NoNetwork:
        def __init__(self, params=None):
            raise AssertionError("yt-dlp darf in diesen Tests nicht benutzt werden")

    monkeypatch.setattr(yp.yt_dlp, "YoutubeDL", NoNetwork)
    prefetched = []

    class RecordingPrefetch(QRunnable):
        def __init__(self, track_id, is_cancelled):
            super().__init__()
            prefetched.append(track_id)

        def run(self):
            pass

    monkeypatch.setattr(yp, "PrefetchWorker", RecordingPrefetch)
    return prefetched


@pytest.fixture
def win(env, yp, window):
    player = MagicMock()
    player.playbackState.return_value = STOPPED
    player.position.return_value = 0
    player.duration.return_value = 0
    player.source.return_value.isEmpty.return_value = True
    window.player = player
    window.queue = []
    window.history = []
    window.favorites = []
    window.current_index = -1
    return window


@pytest.fixture
def queue(yp, win):
    """build(n, cached=True): Queue mit n Titeln (optional alle im Cache)."""
    def build(count, cached=True, start=1):
        win.queue = [make_track(n) for n in range(start, start + count)]
        if cached:
            for track in win.queue:
                (yp.CACHE_AUDIO / f"{track['id']}.webm").write_bytes(b"\0" * 2048)
        return win
    return build


def record(monkeypatch, obj, name):
    calls = []
    monkeypatch.setattr(obj, name, lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


def end_of_media(win, duration=180000, position=180000):
    win.player.duration.return_value = duration
    win.player.position.return_value = position
    win.on_media_status_changed(STATUS.EndOfMedia)


# ----------------------------------------------------------------------------
# play_index / play_track_now
# ----------------------------------------------------------------------------
@pytest.mark.parametrize("index", [-1, -3, 3, 99])
def test_play_index_out_of_range_changes_nothing(queue, index):
    win = queue(3)
    win.play_index(1)
    win.play_index(index)
    assert win.current_index == 1
    assert win.current_title_lbl.text() == "Titel 2"


def test_play_index_updates_labels_history_and_clears_old_cover(yp, queue, qapp):
    win = queue(2)
    cover = QPixmap(4, 4)
    cover.fill()
    win.current_thumb.setPixmap(cover)
    win.play_index(1)
    assert win.current_title_lbl.text() == "Titel 2"
    assert win.current_artist_lbl.text() == "Künstler 2"
    assert win.lbl_stream_status.text() == "SPIELT"
    assert win.current_thumb.pixmap().isNull()          # nicht das Cover des vorherigen Titels
    assert [h["id"] for h in win.history] == [tid(2)]
    assert [h["id"] for h in yp.load_json(yp.HISTORY_FILE, [])] == [tid(2)]


def test_play_index_shows_cached_cover(queue, qapp):
    win = queue(1)
    cover = QPixmap(4, 4)
    cover.fill()
    win.cached_pixmaps[tid(1)] = cover
    win.play_index(0)
    assert not win.current_thumb.pixmap().isNull()


def test_play_index_marks_current_favourite(queue, monkeypatch):
    win = queue(2)
    win.favorites = [make_track(2)]
    calls = record(monkeypatch, win, "update_current_fav_ui")
    win.play_index(0)
    win.play_index(1)
    assert [args[0] for args, _ in calls] == [False, True]


def test_play_index_with_invalid_id_neither_downloads_nor_enters_history(queue):
    win = queue(1)
    win.queue = [{"id": "../../etc/passwd", "title": "Böse"}]
    win.play_index(0)
    assert win.lbl_stream_status.text() == "FEHLER: Ungültige Titel-ID"
    assert win.history == []
    assert win.download_worker is None
    win.player.play.assert_not_called()


def test_play_track_now_jumps_to_existing_queue_entry(queue):
    win = queue(3)
    win.play_index(0)
    win.play_track_now(dict(make_track(3)))
    assert win.current_index == 2 and len(win.queue) == 3


@pytest.mark.parametrize("current,expected_pos", [(0, 1), (1, 2), (2, 3)])
def test_play_track_now_inserts_directly_after_the_current_track(yp, queue, current, expected_pos):
    win = queue(3)
    win.play_index(current)
    new = make_track(9)
    (yp.CACHE_AUDIO / f"{new['id']}.webm").write_bytes(b"\0" * 2048)
    win.play_track_now(new)
    assert win.current_index == expected_pos
    # Seit dem Umbau der Wiedergabe steht eine Kopie in der Warteschlange: spätere Änderungen
    # am Eintrag (oder am Suchergebnis) wirken nicht auf das jeweils andere zurück.
    inserted = win.queue[expected_pos]
    assert inserted == new and inserted is not new and len(win.queue) == 4
    assert [t["id"] for t in win.queue] == [tid(n) for n in (1, 2, 3)][:expected_pos] + [tid(9)] \
        + [tid(n) for n in (1, 2, 3)][expected_pos:]
    inserted["title"] = "geändert"
    assert new["title"] == "Titel 9"


def test_play_track_now_without_current_track_appends(yp, queue):
    win = queue(2)
    new = make_track(9)
    (yp.CACHE_AUDIO / f"{new['id']}.webm").write_bytes(b"\0" * 2048)
    win.play_track_now(new)
    assert [t["id"] for t in win.queue] == [tid(1), tid(2), tid(9)]
    assert win.current_index == 2


# ----------------------------------------------------------------------------
# Download-Signale
# ----------------------------------------------------------------------------
def test_results_without_any_running_download_are_ignored(queue):
    win = queue(1, cached=False)
    win.current_index = 0
    assert win.download_worker is None
    assert win._is_current_download(None) is False
    win._on_download_error(None, "veralteter Fehler")
    win._on_download_ready(None, win.queue[0], "/nirgendwo/x.webm")
    assert "FEHLER" not in win.lbl_stream_status.text()
    win.player.play.assert_not_called()


def test_finished_signal_for_unknown_download_is_ignored(win):
    win._on_download_finished(987654)


@pytest.mark.parametrize("running,wait_ok,kept", [(True, False, True), (True, True, False), (False, False, False)])
def test_finished_download_stays_referenced_until_its_thread_has_ended(win, running, wait_ok, kept):
    worker = MagicMock()
    worker.isRunning.return_value = running
    worker.wait.return_value = wait_ok
    win._retired_downloads = {worker}
    win._download_refs[41] = worker
    win._on_download_finished(41)
    assert 41 not in win._download_refs
    assert (worker in win._retired_downloads) is kept


# ----------------------------------------------------------------------------
# _has_next_track
# ----------------------------------------------------------------------------
@pytest.mark.parametrize("count,index,repeat,shuffle,expected", [
    (0, -1, "all", False, False),
    (0, -1, "off", True, False),
    (1, 0, "off", False, False),
    (1, 0, "off", True, False),          # Zufall mit nur einem Titel: kein Nachfolger
    (1, 0, "all", False, True),
    (3, 2, "off", False, False),
    (3, 1, "off", False, True),
    (3, 2, "off", True, True),           # Zufall: auch am Ende gibt es einen nächsten Titel
    (2, 1, "off", True, True),
    (3, 2, "one", False, False),
])
def test_has_next_track(queue, count, index, repeat, shuffle, expected):
    win = queue(count, cached=False)
    win.current_index = index
    win.repeat_mode = repeat
    win.is_shuffle = shuffle
    assert win._has_next_track() is expected


# ----------------------------------------------------------------------------
# Fehlerbehandlung
# ----------------------------------------------------------------------------
def test_track_failure_while_closing_touches_nothing(queue):
    win = queue(2)
    win.lbl_stream_status.setText("VORHER")
    win._closing = True
    try:
        win._handle_track_failure("zu spät")
    finally:
        win._closing = False
    assert win.lbl_stream_status.text() == "VORHER"
    assert getattr(win, "_consecutive_failures", 0) == 0


def test_unplayable_file_is_only_discarded_for_a_valid_current_id(yp, queue):
    win = queue(1)
    stray = yp.CACHE_AUDIO / "kurz.webm"
    stray.write_bytes(b"x")
    win.queue = [{"id": "kurz", "title": "x"}]
    win.current_index = 0
    win._current_audio_path = str(stray)
    win._discard_unplayable_file()
    assert stray.exists() and "kurz" not in win._invalid_media_ids
    assert win._current_audio_path is None


def test_unplayable_file_of_current_track_is_removed_and_remembered(yp, queue):
    win = queue(1)
    path = yp.CACHE_AUDIO / f"{tid(1)}.webm"
    win.current_index = 0
    win._current_audio_path = str(path)
    # Erstes Mal: Datei weg, der Titel darf genau einmal neu geladen werden (noch nicht "defekt")
    assert win._discard_unplayable_file() is True
    assert not path.exists() and win._current_audio_path is None
    assert win._invalid_media_ids == set() and win._redownloaded_ids == {tid(1)}
    # Auch die neu geladene Datei ist unbrauchbar: jetzt gilt der Titel in dieser Sitzung als defekt
    path.write_bytes(b"\0" * 2048)
    win._current_audio_path = str(path)
    assert win._discard_unplayable_file() is False
    assert not path.exists() and win._current_audio_path is None
    assert win._invalid_media_ids == {tid(1)} and win._redownloaded_ids == {tid(1)}


# ----------------------------------------------------------------------------
# Weiter / Zurück
# ----------------------------------------------------------------------------
def test_play_next_on_empty_queue_changes_nothing(win):
    win.lbl_stream_status.setText("BEREIT")
    win.repeat_mode = "all"
    win.play_next()
    win.repeat_mode = "off"
    win.play_next()
    assert win.lbl_stream_status.text() == "BEREIT" and win.current_index == -1


def test_play_prev_steps_back_one_track(queue):
    win = queue(3)
    win.play_index(2)
    win.play_prev()
    assert win.current_index == 1
    win.play_prev()
    assert win.current_index == 0
    win.play_prev()
    assert win.current_index == 2       # am Anfang: Sprung ans Ende


@pytest.mark.parametrize("position,restarts", [(0, False), (1000, False), (3000, False), (3001, True), (60000, True)])
def test_play_prev_restarts_only_after_three_seconds(queue, position, restarts):
    win = queue(2)
    win.play_index(1)
    win.player.position.return_value = position
    win.play_prev()
    if restarts:
        win.player.setPosition.assert_called_once_with(0)
        assert win.current_index == 1
    else:
        win.player.setPosition.assert_not_called()
        assert win.current_index == 0


def test_shuffle_with_a_single_track_does_not_crash_on_next(queue):
    win = queue(1)
    win.toggle_shuffle()
    win.play_index(0)
    win.play_next()
    assert win.current_index == 0 and win.lbl_stream_status.text() == "ENDE"


def test_shuffle_chooses_among_all_other_tracks(yp, queue, monkeypatch):
    win = queue(4)
    win.is_shuffle = True              # ohne toggle_shuffle: es gibt noch keinen Zufallsverlauf
    win.play_index(1)
    seen = []
    monkeypatch.setattr(yp.random, "choice", lambda candidates: seen.append(list(candidates)) or candidates[-1])
    win.play_next()
    assert seen == [[0, 2, 3]]
    assert win.current_index == 3


def test_shuffle_prev_walks_back_through_the_real_play_order(yp, queue, monkeypatch):
    win = queue(5)
    win.toggle_shuffle()
    win.play_index(0)
    script = [3, 1, 4]
    monkeypatch.setattr(yp.random, "choice", lambda candidates: script.pop(0))
    for _ in range(3):
        win.play_next()
    assert win.current_index == 4
    order = []
    for _ in range(3):
        win.play_prev()
        order.append(win.current_index)
    assert order == [1, 3, 0]


def test_shuffle_prev_skips_tracks_that_left_the_queue(queue):
    win = queue(4)
    win.toggle_shuffle()
    win.play_index(3)
    win._shuffle_history = [tid(3), "entfernt0001"]
    win.play_prev()
    assert win.current_index == 2


def test_shuffle_history_is_bounded(yp, queue, monkeypatch):
    win = queue(3)
    win.toggle_shuffle()
    win.play_index(0)
    monkeypatch.setattr(yp.random, "choice", lambda candidates: candidates[0])
    for _ in range(230):
        win.play_next()
    assert len(win._shuffle_history) == 200


# ----------------------------------------------------------------------------
# Titelende
# ----------------------------------------------------------------------------
def test_end_of_media_without_known_duration_advances(yp, queue):
    """Dateien ohne Dauer im Kopf (duration() == 0) enden wie jede andere: es geht weiter."""
    win = queue(2)
    win.play_index(0)
    end_of_media(win, duration=0, position=0)
    assert win.current_index == 1 and win.lbl_stream_status.text() == "SPIELT"
    assert win._current_audio_path == str(yp.CACHE_AUDIO / f"{tid(2)}.webm")


@pytest.mark.parametrize("position", [0, 7499, 7500, 10000, 20000])
def test_end_of_media_advances_wherever_the_position_stands(queue, position):
    """Position und Dauer werden beim Titelende bewusst nicht mehr verglichen (falsche Dauer im Kopf)."""
    win = queue(2)
    win.play_index(0)
    end_of_media(win, duration=10000, position=position)
    assert win.current_index == 1


@pytest.mark.parametrize("ignore_flag,audio_path,has_track,advances", [
    (False, "pfad", True, True),
    (True, "pfad", True, False),        # der Player wird gerade von uns gestoppt/umgeschaltet
    (False, None, True, False),         # es läuft gar kein Titel (noch im Download)
    (False, "pfad", False, False),      # kein aktueller Titel
])
def test_end_of_media_counts_only_for_a_running_track(queue, monkeypatch, ignore_flag, audio_path, has_track,
                                                      advances):
    win = queue(2)
    win.current_index = 0 if has_track else -1
    win._ignore_media_end = ignore_flag
    win._current_audio_path = audio_path
    nxt = record(monkeypatch, win, "play_next")
    end_of_media(win)
    assert len(nxt) == (1 if advances else 0)
    assert win._current_audio_path == audio_path


def test_end_of_queue_clears_the_discord_presence(queue, monkeypatch):
    """Am Ende der Warteschlange wird die Anzeige geleert - nicht der letzte Titel als "Pausiert" gemeldet."""
    win = queue(1)
    win.play_index(0)
    assert win._playback_expected is True
    calls = record(monkeypatch, win, "update_discord_status")
    cleared = record(monkeypatch, win.discord_worker, "clear_track")
    end_of_media(win)
    assert win.lbl_stream_status.text() == "ENDE"
    assert calls == [] and cleared == [((), {})]
    assert win._playback_expected is False and win.current_index == 0


# ----------------------------------------------------------------------------
# Vorladen
# ----------------------------------------------------------------------------
@pytest.fixture
def pqueue(yp, queue, env):
    """Queue mit drei Titeln, nur der erste liegt im Cache; liefert (Fenster, Prefetch-Liste)."""
    win = queue(3)
    for n in (2, 3):
        (yp.CACHE_AUDIO / f"{tid(n)}.webm").unlink()
    return win, env


def test_prefetch_loads_the_following_track(pqueue):
    win, prefetched = pqueue
    win.current_index = 0
    win.prefetch_next_track()
    assert prefetched == [tid(2)]
    assert win._prefetch_state[0] == tid(2)


def test_no_prefetch_while_closing(pqueue):
    win, prefetched = pqueue
    win.current_index = 0
    win._closing = True
    try:
        win.prefetch_next_track()
    finally:
        win._closing = False
    assert prefetched == []


def test_no_prefetch_without_a_current_track(yp, pqueue):
    win, prefetched = pqueue
    (yp.CACHE_AUDIO / f"{tid(1)}.webm").unlink()
    win.current_index = -1
    win.prefetch_next_track()
    assert prefetched == []


def test_single_track_on_repeat_all_does_not_prefetch_itself(yp, queue, env):
    win = queue(1, cached=False)
    win.current_index = 0
    win.repeat_mode = "all"
    win.prefetch_next_track()
    assert env == []


def test_no_prefetch_in_shuffle_mode_but_current_download_is_kept(pqueue):
    win, prefetched = pqueue
    win.current_index = 0
    win.is_shuffle = True
    own = threading.Event()
    win._prefetch_state = (tid(1), own)         # lädt gerade den aktuellen Titel
    win.prefetch_next_track()
    assert prefetched == [] and not own.is_set()
    other = threading.Event()
    win._prefetch_state = (tid(3), other)       # lädt einen Titel, der nicht mehr gebraucht wird
    win.prefetch_next_track()
    assert other.is_set() and win._prefetch_state is None


def test_prefetch_at_the_end_only_wraps_around_with_repeat_all(yp, pqueue):
    win, prefetched = pqueue
    (yp.CACHE_AUDIO / f"{tid(1)}.webm").unlink()
    win.current_index = 2
    win.prefetch_next_track()
    assert prefetched == []
    win.repeat_mode = "one"
    win.prefetch_next_track()
    assert prefetched == []
    win.repeat_mode = "all"
    win.prefetch_next_track()
    assert prefetched == [tid(1)]


def test_add_to_queue_prefetches_only_when_the_new_track_is_next(queue, monkeypatch):
    win = queue(1)
    win.play_index(0)
    calls = record(monkeypatch, win, "prefetch_next_track")
    win.add_to_queue(make_track(7))             # direkt hinter dem laufenden Titel
    assert len(calls) == 1
    win.add_to_queue(make_track(8))             # zwei Plätze dahinter
    assert len(calls) == 1


# ----------------------------------------------------------------------------
# Wiederholen, Spulen
# ----------------------------------------------------------------------------
def test_repeat_button_cycles_off_all_one_off(yp, win):
    """Der aktive Zustand ist eine dynamische Eigenschaft (gefärbt vom Stylesheet), kein eigenes Stylesheet."""
    assert win.repeat_mode == "off" and win.btn_repeat.property("active") is None
    assert win.btn_repeat.objectName() == "btn_ctrl_round"
    assert '#btn_ctrl_round[active="true"]' in yp.QSS_TEMPLATE.template
    seen = []
    for _ in range(4):
        win.toggle_repeat()
        seen.append((win.repeat_mode, win.btn_repeat.toolTip(), win.btn_repeat.property("active"),
                     win.btn_repeat.styleSheet()))
    assert seen == [
        ("all", "Wiederholen: Alle", True, ""),
        ("one", "Wiederholen: 1 Titel", True, ""),
        ("off", "Wiederholen: Aus", False, ""),
        ("all", "Wiederholen: Alle", True, ""),
    ]


@pytest.mark.parametrize("duration,position,delta,expected", [
    (0, 0, 5000, None), (-1, 0, 5000, None),
    # Nie genau ans Ende (SEEK_END_MARGIN_MS = 250): dort bliebe der Player bei manchen Dateien stehen
    (1, 0, 5000, 0), (250, 0, 100, 0), (251, 0, 100, 1), (400, 0, 100, 100),
    (60000, 10000, 5000, 15000), (60000, 58000, 5000, 59750), (60000, 2000, -5000, 0),
    (60000, 59000, 749, 59749), (60000, 59000, 750, 59750), (60000, 59000, 751, 59750),
    (60000, 59900, -100, 59750),
])
def test_seek_relative_is_clamped_to_the_track(yp, win, duration, position, delta, expected):
    assert yp.SEEK_END_MARGIN_MS == 250
    win.player.duration.return_value = duration
    win.player.position.return_value = position
    win.seek_relative(delta)
    if expected is None:
        win.player.setPosition.assert_not_called()
    else:
        win.player.setPosition.assert_called_once_with(expected)


# ----------------------------------------------------------------------------
# Favoriten, Verlauf, Queue-Ansichten
# ----------------------------------------------------------------------------
def test_toggle_favorite_refreshes_exactly_the_visible_list(yp, win, monkeypatch):
    favs = record(monkeypatch, win, "refresh_favs_view")
    search = record(monkeypatch, win, "populate_list")
    home = record(monkeypatch, win, "refresh_home_recent")
    win.search_results = [make_track(5)]

    win.content_stack.setCurrentIndex(yp.PAGE_FAVORITES)
    win.toggle_favorite(make_track(1))
    assert (len(favs), len(search), len(home)) == (1, 0, 0)

    win.content_stack.setCurrentIndex(yp.PAGE_SEARCH)
    win.toggle_favorite(make_track(2))
    assert (len(favs), len(search), len(home)) == (1, 1, 0)
    assert search[0] == ((win.list_search, win.search_results), {"is_queue": False})

    win.content_stack.setCurrentIndex(yp.PAGE_HOME)
    win.toggle_favorite(make_track(3))
    assert (len(favs), len(search), len(home)) == (1, 1, 1)

    win.content_stack.setCurrentIndex(yp.PAGE_HISTORY)
    win.toggle_favorite(make_track(4))
    assert (len(favs), len(search), len(home)) == (1, 1, 1)
    assert [f["id"] for f in win.favorites] == [tid(4), tid(3), tid(2), tid(1)]


def test_toggle_favorite_from_a_row_in_another_list_flips_that_rows_heart(yp, win, qapp):
    track = make_track(1)
    row = yp.TrackRowWidget(track, is_queue=False)
    row.fav_requested.connect(win.toggle_favorite)
    win.content_stack.setCurrentIndex(yp.PAGE_HISTORY)
    row.fav_requested.emit(track)
    assert row.is_fav is True and [f["id"] for f in win.favorites] == [tid(1)]
    row.fav_requested.emit(track)
    assert row.is_fav is False and win.favorites == []


def test_history_ignores_tracks_without_id_and_refreshes_home(yp, win, monkeypatch):
    home = record(monkeypatch, win, "refresh_home_recent")
    win.content_stack.setCurrentIndex(yp.PAGE_HOME)
    win.add_to_history({"title": "ohne ID"})
    win.add_to_history({"id": "", "title": "leere ID"})
    assert win.history == [] and home == []
    win.add_to_history(make_track(1))
    assert [h["id"] for h in win.history] == [tid(1)] and len(home) == 1
    win.content_stack.setCurrentIndex(yp.PAGE_QUEUE)
    win.add_to_history(make_track(2))
    assert len(home) == 1


def test_queue_view_is_rebuilt_only_while_visible(yp, queue, monkeypatch):
    win = queue(2)
    win.play_index(0)
    refreshed = record(monkeypatch, win, "refresh_queue_view")
    win.content_stack.setCurrentIndex(yp.PAGE_SEARCH)
    win.add_to_queue(make_track(7))
    win.remove_from_queue(win.queue[-1])
    assert refreshed == []
    win.content_stack.setCurrentIndex(yp.PAGE_QUEUE)
    win.add_to_queue(make_track(8))
    assert len(refreshed) == 1
    win.remove_from_queue(win.queue[-1])
    assert len(refreshed) == 2


def test_remove_from_queue_falls_back_to_the_id(queue):
    win = queue(3)
    win.play_index(0)
    win.remove_from_queue(dict(make_track(2)))      # gleiche ID, anderes Objekt
    assert [t["id"] for t in win.queue] == [tid(1), tid(3)]
    win.remove_from_queue({"id": "unbekannt00", "title": "x"})
    assert [t["id"] for t in win.queue] == [tid(1), tid(3)]


# ----------------------------------------------------------------------------
# Zweite Runde
# ----------------------------------------------------------------------------
class FakeDownload:
    """Download-Worker-Attrappe: startet nichts, merkt sich Start und Abbruch."""
    started = []

    def __init__(self, track, live_only=False):
        self.track = track
        self.live_only = live_only
        self.ready, self.live, self.error, self.finished = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        self.cancelled = False

    def start(self):
        type(self).started.append(self.track["id"])

    def isRunning(self):
        return not self.cancelled

    def isFinished(self):
        return self.cancelled

    def is_cancelled(self):
        return self.cancelled

    def cancel(self):
        self.cancelled = True


@pytest.fixture
def downloads(yp, monkeypatch):
    monkeypatch.setattr(FakeDownload, "started", [])
    monkeypatch.setattr(yp, "AudioDownloadWorker", FakeDownload)
    return FakeDownload.started


def test_generation_counter_starts_at_one_and_counts_up(win):
    if "_play_generation" in win.__dict__:
        del win.__dict__["_play_generation"]
    assert win._invalidate_pending_skip() == 1
    assert win._invalidate_pending_skip() == 2
    assert win._play_generation == 2


def test_choosing_another_track_cancels_a_pending_auto_skip(queue, monkeypatch):
    win = queue(3)
    win.play_index(0)
    pending = win._play_generation
    win.play_index(2)                       # der Benutzer wählt selbst
    skipped = record(monkeypatch, win, "play_next")
    win._auto_skip_failed(pending)
    assert skipped == []
    win._auto_skip_failed(win._play_generation)
    assert len(skipped) == 1


def test_invalid_ids_are_reported_in_the_status_line(queue):
    win = queue(1)
    win.lbl_stream_status.setText("SPIELT")
    win.play_track_now({"id": "../../etc", "title": "x"})
    assert win.lbl_stream_status.text() == "FEHLER: Ungültige Titel-ID"
    win.lbl_stream_status.setText("SPIELT")
    win.add_to_queue({"id": "kurz", "title": "x"})
    assert win.lbl_stream_status.text() == "FEHLER: Ungültige Titel-ID"
    assert len(win.queue) == 1


def test_queue_badge_follows_every_queue_change(yp, queue):
    win = queue(2)
    win.update_badge_counts()
    badge = win.btn_nav_queue.text
    assert badge().strip() == "Warteschlange (2)"
    win.play_track_now(make_track(7))
    assert badge().strip() == "Warteschlange (3)"
    win.add_to_queue(make_track(8))
    assert badge().strip() == "Warteschlange (4)"
    win.remove_from_queue(win.queue[3])
    assert badge().strip() == "Warteschlange (3)"
    win._replace_queue_and_play([make_track(1), make_track(2), {"id": "ungültig"}, "kein dict"])
    assert badge().strip() == "Warteschlange (2)"
    win.clear_queue()
    assert badge().strip() == "Warteschlange (0)"


def test_favourites_badge_follows_toggle(yp, win):
    win.update_badge_counts()
    win.toggle_favorite(make_track(1))
    assert win.btn_nav_favs.text().strip() == "Favoriten (1)"
    win.toggle_favorite(make_track(1))
    assert win.btn_nav_favs.text().strip() == "Favoriten (0)"


def test_uncached_track_shows_loading_and_stops_the_old_one(queue, downloads, monkeypatch):
    win = queue(2, cached=False)
    stopped = record(monkeypatch, win, "_stop_player")
    win.lbl_stream_status.setText("SPIELT")
    win.play_index(1)
    assert win.lbl_stream_status.text() == "LÄDT CACHE..."
    assert downloads == [tid(2)] and len(stopped) == 1
    win.play_index(1)                       # derselbe Titel lädt bereits: kein zweiter Download
    assert downloads == [tid(2)]
    first = win.download_worker
    win.play_index(0)
    assert downloads == [tid(2), tid(1)] and first.cancelled is True
    assert win._download_token != 0 and win.download_worker is not first


@pytest.mark.parametrize("case", ["invalid-id", "known-unplayable"])
def test_unplayable_choice_stops_the_running_track_and_its_download(queue, downloads, monkeypatch, case):
    win = queue(2, cached=False)
    win.play_index(0)
    running = win.download_worker
    stopped = record(monkeypatch, win, "_stop_player")
    if case == "invalid-id":
        win.queue[1]["id"] = "kaputt"
        expected = "FEHLER: Ungültige Titel-ID"
    else:
        win._invalid_media_ids.add(tid(2))
        expected = "FEHLER: Audiodatei kann nicht abgespielt werden"
    win.play_index(1)
    assert running.cancelled is True and win.download_worker is None
    assert len(stopped) == 1
    assert win.lbl_stream_status.text() == expected
    assert downloads == [tid(1)]


def test_result_with_matching_number_but_no_active_download_is_stale(win):
    win._download_token = 5
    win.download_worker = None
    assert win._is_current_download(5) is False
    win.download_worker = object()
    assert win._is_current_download(5) is True
    assert win._is_current_download(4) is False
    assert win._is_current_download(None) is False


def test_failure_text_in_the_status_line_is_limited_to_80_characters(queue):
    win = queue(1)
    win.current_index = 0
    win._handle_track_failure("x" * 300)
    assert win.lbl_stream_status.text() == "FEHLER: " + "x" * 79 + "…"


def test_audio_ready_starts_playback_of_exactly_that_file(yp, queue):
    win = queue(2)
    win.current_index = 0
    path = str(yp.CACHE_AUDIO / f"{tid(1)}.webm")
    win.on_audio_ready(win.queue[0], path)
    win.player.setSource.assert_called_once()
    assert os.path.normpath(win.player.setSource.call_args.args[0].toLocalFile()) == os.path.normpath(path)
    win.player.play.assert_called_once_with()
    assert win.lbl_stream_status.text() == "SPIELT"
    win.player.reset_mock()
    win.on_audio_ready(win.queue[1], path)          # verspätetes Ergebnis eines anderen Titels
    win.player.setSource.assert_not_called()
    win.player.play.assert_not_called()


def test_prefetch_for_the_end_of_the_queue_cancels_the_stale_one(yp, queue, env):
    win = queue(2)
    win.current_index = 1
    win.repeat_mode = "off"
    stale = threading.Event()
    win._prefetch_state = (tid(9), stale)
    win.prefetch_next_track()
    assert stale.is_set() and win._prefetch_state is None and env == []


@pytest.mark.parametrize("next_state", ["invalid-id", "cached", "known-unplayable"])
def test_prefetch_skips_tracks_it_must_not_or_need_not_load(yp, queue, env, next_state):
    win = queue(2, cached=False)
    win.current_index = 0
    if next_state == "invalid-id":
        win.queue[1]["id"] = "../kaputt"
    elif next_state == "cached":
        (yp.CACHE_AUDIO / f"{tid(2)}.webm").write_bytes(b"\0" * 10)
    else:
        win._invalid_media_ids.add(tid(2))
    win.prefetch_next_track()
    assert env == []


def test_prefetch_control_case_loads_the_uncached_next_track(yp, queue, env):
    win = queue(2, cached=False)
    win.current_index = 0
    win.prefetch_next_track()
    assert env == [tid(2)]


def test_shuffle_with_two_tracks_always_switches_to_the_other(queue):
    win = queue(2)
    win.is_shuffle = True
    win.current_index = 1
    win.play_next()
    assert win.current_index == 0
    assert win._shuffle_history[-1] == tid(2)


def test_play_prev_on_empty_queue_does_not_touch_the_player(win):
    win.player.position.return_value = 5000
    win.play_prev()
    win.player.setPosition.assert_not_called()


@pytest.mark.parametrize("has_track,source_empty,handled", [
    (True, False, True), (True, True, False), (False, False, False), (False, True, False),
])
def test_invalid_media_only_counts_for_a_loaded_current_track(queue, monkeypatch, has_track, source_empty, handled):
    win = queue(1)
    win.current_index = 0 if has_track else -1
    win.player.source.return_value.isEmpty.return_value = source_empty
    failures = record(monkeypatch, win, "_handle_track_failure")
    discarded = record(monkeypatch, win, "_discard_unplayable_file")
    win.on_media_status_changed(STATUS.InvalidMedia)
    assert (len(failures), len(discarded)) == ((1, 1) if handled else (0, 0))


def test_repeat_one_restarts_and_plays_again(queue, monkeypatch):
    win = queue(2)
    win.play_index(0)                   # ein Titelende zählt nur für einen laufenden Titel
    win.repeat_mode = "one"
    win.player.reset_mock()
    win._playback_expected = False
    win._stall_ticks = 5
    nxt = record(monkeypatch, win, "play_next")
    status = record(monkeypatch, win, "update_discord_status")
    end_of_media(win)
    win.player.setPosition.assert_called_once_with(0)
    win.player.play.assert_called_once_with()
    assert nxt == [] and win.current_index == 0
    assert win._playback_expected is True and win._stall_ticks == 0
    assert status == [((), {"is_playing": True})]


def test_end_of_a_very_short_track_still_advances(queue, monkeypatch):
    win = queue(2)
    win.play_index(0)
    nxt = record(monkeypatch, win, "play_next")
    end_of_media(win, duration=1, position=1)
    assert len(nxt) == 1


def test_discarding_an_unplayable_file_releases_it_from_the_player_first(yp, queue):
    win = queue(1)
    win.current_index = 0
    path = yp.CACHE_AUDIO / f"{tid(1)}.webm"
    win._current_audio_path = str(path)
    order = []
    win.player.setSource.side_effect = lambda url: order.append(("source-empty", url.isEmpty(), path.exists()))
    win._discard_unplayable_file()
    assert order == [("source-empty", True, True)]      # erst lösen (Windows-Dateisperre), dann löschen
    assert not path.exists()


def test_toggle_shuffle_resets_history_and_marks_the_button(yp, queue):
    win = queue(3)
    assert win.btn_shuffle.objectName() == "btn_ctrl_round"
    assert '#btn_ctrl_round[active="true"]' in yp.QSS_TEMPLATE.template
    assert win.btn_shuffle.property("active") is None
    win._shuffle_history = [tid(1), tid(2)]
    win.toggle_shuffle()
    assert win.is_shuffle is True and win._shuffle_history == []
    assert win.btn_shuffle.property("active") is True
    assert win.btn_shuffle.styleSheet() == ""           # Zustand statt Farbe im Code
    assert win.btn_shuffle.toolTip() == "Zufallswiedergabe"
    win._shuffle_history = [tid(3)]
    win.toggle_shuffle()
    assert win.is_shuffle is False and win._shuffle_history == []
    assert win.btn_shuffle.property("active") is False
    assert win.btn_shuffle.styleSheet() == ""
    assert win.btn_repeat.property("active") is None    # der Nachbarknopf bleibt unberührt


@pytest.mark.parametrize("on_queue_page", [True, False])
def test_clear_queue_resets_shuffle_history_and_rebuilds_only_the_visible_list(yp, queue, monkeypatch, on_queue_page):
    win = queue(3)
    win.current_index = 1
    win._shuffle_history = [tid(1)]
    win.content_stack.setCurrentIndex(yp.PAGE_QUEUE if on_queue_page else 0)
    refreshed = record(monkeypatch, win, "refresh_queue_view")
    win.clear_queue()
    assert win.queue == [] and win.current_index == -1 and win._shuffle_history == []
    assert len(refreshed) == (1 if on_queue_page else 0)
    assert win.lbl_stream_status.text() == "BEREIT"


@pytest.fixture
def icons(yp, monkeypatch):
    """Zeichnet auf, welche Symbole angefordert werden (Name, Farb-Token, Größe, Zusätze).
    Jedes gelieferte Symbol ist unterscheidbar; icons.keys[i] ist der cacheKey des i-ten Aufrufs."""
    from PyQt6.QtGui import QIcon

    class Drawn(list):
        keys = []

    drawn = Drawn()
    drawn.keys = []
    for name in ("repeat", "shuffle", "play", "pause"):
        def make(*args, _name=name, **kwargs):
            drawn.append((_name, *args, *sorted(kwargs.items())))
            icon = QIcon(QPixmap(2, 2))
            drawn.keys.append(icon.cacheKey())
            return icon
        monkeypatch.setattr(yp.IconFactory, name, staticmethod(make))
    return drawn


def test_repeat_button_icon_follows_the_mode(win, icons):
    win.repeat_mode = "off"
    shown = []
    for _ in range(3):
        win.toggle_repeat()
        shown.append(win.btn_repeat.icon().cacheKey())
    assert icons == [
        ("repeat", "accent_text", 18, ("one", False)),  # alle wiederholen
        ("repeat", "accent_text", 18, ("one", True)),   # einen wiederholen
        ("repeat", "icon", 18, ("one", False)),         # aus
    ]
    assert shown == icons.keys and len(set(shown)) == 3     # genau das angeforderte Symbol sitzt auf dem Knopf


def test_shuffle_button_icon_follows_the_mode(win, icons):
    win.is_shuffle = False
    shown = []
    for _ in range(2):
        win.toggle_shuffle()
        shown.append(win.btn_shuffle.icon().cacheKey())
    assert icons == [("shuffle", "accent_text", 18), ("shuffle", "icon", 18)]
    assert shown == icons.keys and len(set(shown)) == 2


def test_play_button_shows_pause_while_playing_and_play_after_a_failure(yp, queue, icons):
    win = queue(1)
    win.current_index = 0
    win.on_audio_ready(win.queue[0], str(yp.CACHE_AUDIO / f"{tid(1)}.webm"))
    assert icons == [("pause", "on_accent", 22)]
    assert win.btn_play_pause.icon().cacheKey() == icons.keys[-1]
    assert win._play_icon_pause is True             # ein Skin-Wechsel färbt genau dieses Symbol neu
    del icons[:]
    win._handle_track_failure("kaputt")
    assert icons == [("play", "on_accent", 22)]
    assert win.btn_play_pause.icon().cacheKey() == icons.keys[-1]
    assert win._play_icon_pause is False
    assert win.btn_play_pause.styleSheet() == "" and win.btn_play_pause.objectName() == "btn_play_main"


def test_skin_change_redraws_the_playback_icons_for_the_shown_state(win, icons):
    """Nach einem Skin-Wechsel werden Zufall, Wiederholen und Wiedergabe mit denselben Tokens neu gezeichnet."""
    win.is_shuffle = True
    win.repeat_mode = "one"
    win._set_play_icon(True)
    del icons[:]
    win._sync_playback_icons()
    assert sorted(icons) == [
        ("pause", "on_accent", 22),
        ("repeat", "accent_text", 18, ("one", True)),
        ("shuffle", "accent_text", 18),
    ]
    assert win.btn_shuffle.property("active") is True and win.btn_repeat.property("active") is True
    assert win.btn_repeat.toolTip() == "Wiederholen: 1 Titel"
