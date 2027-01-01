"""Regressionstests: "Lieder gehen manchmal nicht weiter".

Jeder Test steht für eine Ursache, aus der die Warteschlange stehen bleiben konnte
(siehe auch tools/playback_soak.py, den Dauertest mit echtem QMediaPlayer).

Der größte Teil läuft schnell und deterministisch gegen einen einfachen Ersatz-Player;
yt-dlp ist eine Attrappe (kein Netzwerk). Die Tests am Ende spielen echte, mit ffmpeg
erzeugte Kurzdateien über den echten QMediaPlayer und werden übersprungen, wenn ffmpeg
oder ein funktionierendes Multimedia-Backend fehlt.
"""
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtMultimedia import QMediaPlayer

PLAYING = QMediaPlayer.PlaybackState.PlayingState
PAUSED = QMediaPlayer.PlaybackState.PausedState
STOPPED = QMediaPlayer.PlaybackState.StoppedState
STATUS = QMediaPlayer.MediaStatus


def tid(n):
    return f"conti{n:06d}"


def make_track(n, title=None):
    return {"id": tid(n), "title": title or f"Titel {n}", "uploader": "Künstler", "duration": "3:00", "thumbnail": ""}


def wait_until(qapp, condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return condition()


def pump(qapp, seconds=0.15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)


class FakePlayer:
    """Minimaler, vorhersagbarer Ersatz für QMediaPlayer."""

    def __init__(self):
        self._source = QUrl()
        self.state = STOPPED
        self.pos = 0
        self.dur = 0
        self.sources = []       # Dateinamen aller gestarteten Quellen
        self.play_calls = 0
        self.seeks = []
        self.on_stop = None     # wird in stop() aufgerufen (Signale des Backends nachstellen)
        self.on_set_source = None

    def setSource(self, url):
        self._source = url
        self.pos = 0
        if not url.isEmpty():
            self.sources.append(os.path.basename(url.toLocalFile()))
        if self.on_set_source:
            self.on_set_source(url)

    def source(self):
        return self._source

    def play(self):
        self.play_calls += 1
        self.state = PLAYING

    def pause(self):
        self.state = PAUSED

    def stop(self):
        self.state = STOPPED
        if self.on_stop:
            self.on_stop()

    def setPosition(self, pos):
        self.seeks.append(pos)
        self.pos = pos

    def position(self):
        return self.pos

    def duration(self):
        return self.dur

    def playbackState(self):
        return self.state

    def mediaStatus(self):
        return STATUS.NoMedia if self._source.isEmpty() else STATUS.BufferedMedia

    def error(self):
        return QMediaPlayer.Error.NoError


class Net:
    """Steuert die yt-dlp-Attrappe: Ergebnis je Titel und Versuch."""

    def __init__(self):
        self.default = "ok"
        self.plans = {}         # Titel-ID -> Liste der Ergebnisse je Versuch (das letzte gilt weiter)
        self.calls = []
        self.gates = {}         # Titel-ID -> Event; der Download wartet, bis es gesetzt ist
        self.lock = threading.Lock()

    def outcome(self, track_id):
        with self.lock:
            self.calls.append(track_id)
            plan = self.plans.get(track_id)
            if not plan:
                return self.default
            return plan.pop(0) if len(plan) > 1 else plan[0]

    def attempts(self, track_id):
        with self.lock:
            return self.calls.count(track_id)


def network_error(yp, track_id="x"):
    """DownloadError, wie yt-dlp ihn bei einem Netzwerkfehler auslöst."""
    from yt_dlp.networking.exceptions import TransportError
    cause = TransportError("Temporary failure in name resolution")
    try:
        raise cause
    except TransportError:
        return yp.yt_dlp.utils.DownloadError(f"ERROR: [youtube] {track_id}: Unable to download API page", sys.exc_info())


def unavailable_error(yp, track_id="x"):
    """DownloadError, wie yt-dlp ihn für ein nicht verfügbares Video auslöst."""
    err = yp.yt_dlp.utils.ExtractorError("Video unavailable", expected=True, video_id=track_id, ie="youtube")
    return yp.yt_dlp.utils.DownloadError(f"ERROR: {err}", (type(err), err, None))


@pytest.fixture
def net(yp, monkeypatch):
    state = Net()

    class FakeYDL:
        def __init__(self, params=None):
            self.params = params or {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def download(self, urls):
            track_id = urls[0].rsplit("=", 1)[1]
            result = state.outcome(track_id)
            gate = state.gates.get(track_id)
            # Ohne Fortschrittsmeldung wirkt der Download wie ein hängendes yt-dlp
            while gate is not None and not gate.wait(0.01) and state.default != "abort":
                if result == "progress":
                    for hook in self.params.get("progress_hooks", []):
                        hook({"status": "downloading", "downloaded_bytes": 1})
            if result == "network":
                raise network_error(yp, track_id)
            if result == "dead":
                raise unavailable_error(yp, track_id)
            if result == "nofile":
                return
            target = self.params["outtmpl"].replace("%(ext)s", "webm")
            with open(target + ".part", "wb") as fh:
                fh.write(b"\0" * 2048)
            os.replace(target + ".part", target)

    monkeypatch.setattr(yp.yt_dlp, "YoutubeDL", FakeYDL)
    yield state
    state.default = "abort"
    for gate in state.gates.values():
        gate.set()


@pytest.fixture(autouse=True)
def clean_cache(yp, net):
    def wipe():
        for p in yp.CACHE_AUDIO.iterdir():
            if p.is_file():
                p.unlink()

    wipe()
    yield
    net.default = "abort"
    for gate in net.gates.values():
        gate.set()
    deadline = time.monotonic() + 5
    while yp._INFLIGHT_DOWNLOADS and time.monotonic() < deadline:
        time.sleep(0.01)
    wipe()


@pytest.fixture
def fast(yp, monkeypatch):
    """Keine Wartezeiten: Überspringen und Wiederholversuche laufen sofort."""
    monkeypatch.setattr(yp, "AUTO_SKIP_DELAY_MS", 0)
    monkeypatch.setattr(yp, "DOWNLOAD_RETRY_DELAYS_MS", (0, 0))
    monkeypatch.setattr(yp, "NETWORK_WAIT_DELAYS_MS", (0, 0))


@pytest.fixture
def cwin(window, qapp):
    """Fenster mit Ersatz-Player; der Wächter wird in den Tests von Hand getaktet."""
    window._watchdog_timer.stop()
    window.player = FakePlayer()
    window.queue = []
    window.current_index = -1
    return window


def make_cached(yp, n, ext="webm"):
    path = yp.CACHE_AUDIO / f"{tid(n)}.{ext}"
    path.write_bytes(b"\0" * 2048)
    return path


def cached_queue(yp, win, numbers):
    for n in numbers:
        make_cached(yp, n)
    win.queue = [make_track(n) for n in numbers]
    return win


def status(win):
    return win.lbl_stream_status.text()


def end_of_media(win, position=0, duration=0):
    """Das Backend meldet das Titelende (StoppedState, dann EndOfMedia)."""
    win.player.pos = position
    win.player.dur = duration
    win.player.state = STOPPED
    win.on_playback_state_changed(STOPPED)
    win.on_media_status_changed(STATUS.EndOfMedia)


def tick(win, count=1):
    for _ in range(count):
        win._watchdog_tick()


# ---------------------------------------------------------------------------
# Ursache 1: Titelende wurde verworfen (Vergleich von Position und Dauer)
# ---------------------------------------------------------------------------
def test_end_of_media_advances_when_duration_is_unknown(yp, cwin):
    """Dateien ohne Dauer im Kopf melden duration() == 0 - früher ging es danach nie weiter."""
    win = cached_queue(yp, cwin, [1, 2])
    win.play_index(0)
    end_of_media(win, position=0, duration=0)
    assert win.current_index == 1
    assert win.player.sources == [f"{tid(1)}.webm", f"{tid(2)}.webm"]
    assert win.player.state == PLAYING


def test_end_of_media_advances_when_file_is_shorter_than_its_header_says(yp, cwin):
    """Abgeschnittene Datei / falsche Dauer: Ende weit vor der gemeldeten Dauer."""
    win = cached_queue(yp, cwin, [3, 4])
    win.play_index(0)
    end_of_media(win, position=61000, duration=180000)
    assert win.current_index == 1


def test_end_of_media_at_queue_end_shows_ende(yp, cwin):
    win = cached_queue(yp, cwin, [5])
    win.play_index(0)
    end_of_media(win)
    assert win.current_index == 0 and status(win) == "ENDE"


@pytest.mark.parametrize("repeat, shuffle, expected", [
    ("off", False, 1), ("all", False, 1), ("one", False, 0), ("off", True, 1), ("all", True, 1), ("one", True, 0),
])
def test_end_of_media_in_every_mode_without_duration(yp, cwin, repeat, shuffle, expected):
    win = cached_queue(yp, cwin, [6, 7])
    win.repeat_mode = repeat
    win.is_shuffle = shuffle
    win.play_index(0)
    plays = win.player.play_calls
    end_of_media(win)
    assert win.current_index == expected
    assert win.player.play_calls == plays + 1 and win.player.state == PLAYING
    if repeat == "one":
        assert win.player.seeks[-1] == 0


def test_repeat_all_wraps_and_single_track_restarts_same_file(yp, cwin):
    win = cached_queue(yp, cwin, [8])
    win.repeat_mode = "all"
    win.play_index(0)
    for _ in range(3):
        end_of_media(win, 1000, 1000)
    assert win.current_index == 0 and win.player.play_calls == 4


def test_end_of_media_from_own_stop_is_not_a_track_end(yp, cwin, net):
    """Ein Backend, das beim Stoppen/Umschalten "EndOfMedia" meldet, überspringt keinen Titel."""
    win = cached_queue(yp, cwin, [9])
    win.queue += [make_track(10), make_track(11)]
    net.gates[tid(10)] = threading.Event()
    win.play_index(0)
    win.player.on_stop = lambda: win.on_media_status_changed(STATUS.EndOfMedia)
    win.player.on_set_source = lambda url: win.on_media_status_changed(STATUS.EndOfMedia)
    win.play_index(1)           # nicht im Cache: der alte Titel wird gestoppt
    assert win.current_index == 1
    # Auch ein verspätetes Titelende des gestoppten Titels zählt nicht
    win.on_media_status_changed(STATUS.EndOfMedia)
    assert win.current_index == 1


def test_end_of_media_while_switching_to_cached_track_is_ignored(yp, cwin):
    win = cached_queue(yp, cwin, [12, 13, 14])
    win.play_index(0)
    win.player.on_set_source = lambda url: win.on_media_status_changed(STATUS.EndOfMedia)
    win.play_index(1)
    assert win.current_index == 1


def test_play_after_ende_can_end_again(yp, cwin):
    """Nach "ENDE" startet Play den letzten Titel neu; sein Ende wird wieder verarbeitet."""
    win = cached_queue(yp, cwin, [15, 16])
    win.play_index(1)
    end_of_media(win)
    assert status(win) == "ENDE"
    win.toggle_play_pause()
    assert win.player.state == PLAYING
    win.repeat_mode = "all"
    end_of_media(win)
    assert win.current_index == 0


# ---------------------------------------------------------------------------
# Ursache 2: Fehlschläge beim Laden hielten die Warteschlange an
# ---------------------------------------------------------------------------
def test_classification_of_download_errors(yp):
    assert yp.is_transient_download_error(network_error(yp)) is True
    assert yp.is_transient_download_error(unavailable_error(yp)) is False
    assert yp.is_transient_download_error(OSError("Connection reset")) is True
    assert yp.is_transient_download_error(TimeoutError()) is True
    assert yp.is_transient_download_error(yp.DownloadRejected("Livestream")) is False
    assert yp.is_transient_download_error(ValueError("Ungültige Titel-ID")) is False
    # Unbekanntes gilt als vorübergehend: ein Versuch mehr schadet nicht
    assert yp.is_transient_download_error(RuntimeError("???")) is True
    # yt-dlp markiert Netzwerkfehler beim Extrahieren als "expected" - trotzdem vorübergehend
    from yt_dlp.networking.exceptions import TransportError
    wrapped = yp.yt_dlp.utils.ExtractorError("Unable to download webpage", expected=True, cause=TransportError("x"))
    assert yp.is_transient_download_error(yp.yt_dlp.utils.DownloadError("ERROR", (type(wrapped), wrapped, None)))
    # Zyklische Ursachenketten dürfen nicht hängen
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert yp.is_transient_download_error(a) is True


def test_transient_error_is_retried_and_then_plays(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(20), make_track(21)]
    net.plans[tid(20)] = ["network", "network", "ok"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(20)}.webm"])
    assert win.current_index == 0 and net.attempts(tid(20)) == 3
    assert status(win) == "SPIELT"


def test_retry_status_is_visible(yp, cwin, qapp, net, monkeypatch):
    monkeypatch.setattr(yp, "DOWNLOAD_RETRY_DELAYS_MS", (60000,))
    win = cwin
    win.queue = [make_track(22), make_track(23)]
    net.plans[tid(22)] = ["network"]
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("NEUER VERSUCH 1/1"))
    assert win.current_index == 0


def test_transient_error_skips_after_bounded_retries(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(24), make_track(25)]
    net.plans[tid(24)] = ["network"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(25)}.webm"])
    # Ein Versuch plus genau zwei Wiederholungen - keine Dauerschleife
    assert net.attempts(tid(24)) == 3
    win.on_media_status_changed(STATUS.BufferedMedia)
    assert win._consecutive_failures == 0 and win._network_failures == 0


def test_permanent_error_skips_without_retry(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(26), make_track(27)]
    net.plans[tid(26)] = ["dead"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(27)}.webm"])
    assert net.attempts(tid(26)) == 1


def test_missing_file_after_download_skips(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(28), make_track(29)]
    net.plans[tid(28)] = ["nofile"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(29)}.webm"])


def test_many_unavailable_tracks_in_a_row_do_not_stop_the_queue(yp, cwin, qapp, net, fast):
    """Früher war nach drei Fehlschlägen in Folge still Schluss."""
    win = cwin
    win.queue = [make_track(n) for n in range(30, 38)]
    for n in range(30, 37):
        net.plans[tid(n)] = ["dead"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(37)}.webm"], timeout=10)
    assert win.current_index == 7


def test_queue_without_any_playable_track_halts_with_clear_status(yp, cwin, qapp, net, fast):
    win = cwin
    win.repeat_mode = "all"     # sonst endet es einfach am Ende der Warteschlange
    win.queue = [make_track(n) for n in range(40, 44)]
    net.default = "dead"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("ANGEHALTEN"), timeout=10)
    assert "kein abspielbarer Titel" in status(win)
    calls = len(net.calls)
    pump(qapp, 0.3)
    assert len(net.calls) == calls      # keine Dauerschleife


def test_unplayable_run_is_capped(yp, cwin, qapp, net, fast, monkeypatch):
    monkeypatch.setattr(yp, "MAX_UNPLAYABLE_IN_A_ROW", 4)
    win = cwin
    win.queue = [make_track(n) for n in range(50, 60)]
    net.default = "dead"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win) == "ANGEHALTEN: 4 Titel in Folge nicht abspielbar", timeout=10)
    assert win.current_index == 3


def test_failure_at_end_of_queue_keeps_error_status(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(60)]
    net.default = "dead"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("FEHLER"))
    pump(qapp, 0.2)
    assert status(win).startswith("FEHLER") and win.current_index == 0


def test_network_outage_waits_at_current_track_and_resumes(yp, cwin, qapp, net, monkeypatch):
    """Offline: nicht die ganze Warteschlange durchrasen, sondern warten und weitermachen."""
    monkeypatch.setattr(yp, "AUTO_SKIP_DELAY_MS", 0)
    monkeypatch.setattr(yp, "DOWNLOAD_RETRY_DELAYS_MS", (0,))
    monkeypatch.setattr(yp, "NETWORK_WAIT_DELAYS_MS", (150, 150, 150))
    win = cwin
    win.queue = [make_track(n) for n in range(70, 80)]
    net.default = "network"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("WARTET"), timeout=10)
    assert win.current_index == yp.MAX_CONSECUTIVE_FAILURES - 1
    assert win.player.sources == []
    net.default = "ok"          # Verbindung ist wieder da
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(72)}.webm"])
    assert win.current_index == 2 and status(win) == "SPIELT"
    win.on_media_status_changed(STATUS.BufferedMedia)
    assert (win._consecutive_failures, win._network_failures, win._network_wait_step) == (0, 0, 0)


def test_network_outage_gives_up_with_clear_status_and_play_tries_again(yp, cwin, qapp, net, fast):
    win = cwin
    win.queue = [make_track(n) for n in range(80, 90)]
    net.default = "network"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("ANGEHALTEN"), timeout=10)
    assert "Laden mehrfach fehlgeschlagen" in status(win)
    assert win.current_index == yp.MAX_CONSECUTIVE_FAILURES - 1
    calls = len(net.calls)
    pump(qapp, 0.3)
    assert len(net.calls) == calls      # wirklich angehalten
    net.default = "ok"
    win.toggle_play_pause()             # der Nutzer drückt Play
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(82)}.webm"])


def test_pending_retry_is_dropped_when_user_picks_another_track(yp, cwin, qapp, net, monkeypatch):
    monkeypatch.setattr(yp, "DOWNLOAD_RETRY_DELAYS_MS", (100,))
    make_cached(yp, 92)
    win = cwin
    win.queue = [make_track(90), make_track(91), make_track(92)]
    net.plans[tid(90)] = ["network"]
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("NEUER VERSUCH"))
    win.play_index(2)
    pump(qapp, 0.4)
    assert win.current_index == 2 and net.attempts(tid(90)) == 1


def test_pending_retry_is_dropped_when_queue_is_cleared(yp, cwin, qapp, net, monkeypatch):
    monkeypatch.setattr(yp, "DOWNLOAD_RETRY_DELAYS_MS", (100,))
    win = cwin
    win.queue = [make_track(93), make_track(94)]
    net.plans[tid(93)] = ["network"]
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("NEUER VERSUCH"))
    win.clear_queue()
    pump(qapp, 0.4)
    assert net.attempts(tid(93)) == 1 and status(win) == "BEREIT"


def test_same_failure_reported_twice_counts_once(yp, cwin, qapp, fast):
    """Player-Fehler und "InvalidMedia" zum selben Titel sind ein Fehlschlag, nicht zwei."""
    win = cached_queue(yp, cwin, [95, 96, 97])
    win.play_index(0)
    win._handle_track_failure("kaputt")
    win._handle_track_failure("kaputt")
    assert win._consecutive_failures == 1
    assert wait_until(qapp, lambda: win.current_index == 1)
    pump(qapp, 0.1)
    assert win.current_index == 1       # nur einmal weitergesprungen


def test_file_deleted_before_start_is_downloaded_again(yp, cwin, qapp, net, fast):
    """Fehlt die Datei beim Start (Cache-Bereinigung), ist der Titel nicht "defekt"."""
    win = cached_queue(yp, cwin, [98])
    win.play_index(0)
    (yp.CACHE_AUDIO / f"{tid(98)}.webm").unlink()
    win.on_media_status_changed(STATUS.InvalidMedia)
    assert tid(98) not in win._invalid_media_ids
    assert wait_until(qapp, lambda: len(win.player.sources) == 2)
    assert net.attempts(tid(98)) == 1 and status(win) == "SPIELT"


def test_slow_download_of_next_track_is_awaited(yp, cwin, qapp, net):
    """Der nächste Titel lädt noch, während der aktuelle endet: danach geht es weiter."""
    win = cached_queue(yp, cwin, [100])
    win.queue.append(make_track(101))
    gate = net.gates[tid(101)] = threading.Event()
    win.play_index(0)           # stößt das Vorladen von 101 an
    assert wait_until(qapp, lambda: yp.is_download_in_flight(tid(101)))
    end_of_media(win, 1000, 1000)
    assert win.current_index == 1 and status(win) == "LÄDT CACHE..."
    gate.set()
    assert wait_until(qapp, lambda: win.player.sources[-1] == f"{tid(101)}.webm")
    assert win.player.state == PLAYING


def test_failed_prefetch_does_not_count_against_the_playing_track(yp, cwin, qapp, net, fast):
    win = cached_queue(yp, cwin, [102])
    win.queue += [make_track(103), make_track(104)]
    net.plans[tid(103)] = ["dead"]
    win.play_index(0)
    assert wait_until(qapp, lambda: net.attempts(tid(103)) >= 1)
    pump(qapp, 0.2)
    assert win.current_index == 0 and status(win) == "SPIELT"
    assert getattr(win, "_consecutive_failures", 0) == 0
    end_of_media(win, 1000, 1000)
    assert wait_until(qapp, lambda: win.player.sources[-1] == f"{tid(104)}.webm")


# ---------------------------------------------------------------------------
# Ursache 3: Ausnahme zwischen "Titel zu Ende" und "nächster Titel läuft"
# ---------------------------------------------------------------------------
def boom(*args, **kwargs):
    raise RuntimeError("Anzeige kaputt")


@pytest.mark.parametrize("broken", [
    "update_discord_status", "add_to_history", "update_current_fav_ui", "refresh_queue_view",
    "prefetch_next_track", "start_cache_prune",
])
def test_exception_in_ui_or_presence_does_not_block_the_advance(yp, cwin, monkeypatch, broken):
    win = cached_queue(yp, cwin, [110, 111])
    win.play_index(0)
    win.content_stack.setCurrentIndex(yp.PAGE_QUEUE)
    monkeypatch.setattr(win, broken, boom)
    end_of_media(win, 1000, 1000)
    assert win.current_index == 1
    assert win.player.sources[-1] == f"{tid(111)}.webm" and win.player.state == PLAYING


def test_track_with_broken_metadata_still_plays(yp, cwin):
    win = cached_queue(yp, cwin, [112, 113])
    win.queue[1]["title"] = None
    win.queue[1]["uploader"] = 123
    win.play_index(0)
    end_of_media(win)
    assert win.current_index == 1 and win.player.state == PLAYING


def test_exception_in_presence_does_not_block_the_auto_skip(yp, cwin, qapp, net, fast, monkeypatch):
    win = cwin
    win.queue = [make_track(114), make_track(115)]
    net.plans[tid(114)] = ["dead"]
    monkeypatch.setattr(win, "update_discord_status", boom)
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(115)}.webm"])


def test_unexpected_error_while_advancing_falls_back_to_auto_skip(yp, cwin, qapp, fast, monkeypatch):
    """Selbst ein Fehler im Kern des Titelwechsels endet nicht in Stille."""
    win = cached_queue(yp, cwin, [116, 117, 118])
    win.play_index(0)
    real = win.on_audio_ready
    calls = []

    def flaky(track, path):
        calls.append(track["id"])
        if len(calls) == 1:
            raise RuntimeError("unerwartet")
        return real(track, path)

    monkeypatch.setattr(win, "on_audio_ready", flaky)
    end_of_media(win, 1000, 1000)
    assert wait_until(qapp, lambda: win.player.sources[-1] == f"{tid(118)}.webm")


# ---------------------------------------------------------------------------
# Ursache 4: Wiedergabe steht, ohne dass der Player ein Ende oder einen Fehler meldet
# ---------------------------------------------------------------------------
def test_watchdog_leaves_healthy_playback_alone(yp, cwin):
    win = cached_queue(yp, cwin, [120, 121])
    win.play_index(0)
    for i in range(yp.PLAYBACK_STALL_TICKS * 3):
        win.player.pos = (i + 1) * 1000
        tick(win)
    assert win.current_index == 0 and win.player.sources == [f"{tid(120)}.webm"]


def test_watchdog_ignores_pause_and_seeking(yp, cwin):
    win = cached_queue(yp, cwin, [122, 123])
    win.play_index(0)
    win.toggle_play_pause()
    tick(win, yp.PLAYBACK_STALL_TICKS * 2)
    assert win.current_index == 0 and status(win) == "PAUSIERT"
    win.toggle_play_pause()
    win.is_seeking = True
    tick(win, yp.PLAYBACK_STALL_TICKS * 2)
    assert win.current_index == 0 and len(win.player.sources) == 1


def test_watchdog_advances_when_end_of_media_never_arrives(yp, cwin):
    """Position steht am Ende, der Player bleibt aber "spielend" (z.B. Datei nur mit Videospur)."""
    win = cached_queue(yp, cwin, [124, 125])
    win.play_index(0)
    win.player.pos = win.player.dur = 2000
    tick(win, yp.PLAYBACK_STALL_TICKS)
    assert win.current_index == 0       # noch innerhalb der Frist
    tick(win)
    assert win.current_index == 1 and win.player.state == PLAYING


def test_watchdog_advances_when_player_stopped_without_telling(yp, cwin):
    win = cached_queue(yp, cwin, [126, 127])
    win.play_index(0)
    win.player.pos, win.player.dur = 30000, 180000
    win.player.state = STOPPED          # gestoppt, aber weder EndOfMedia noch InvalidMedia
    tick(win, yp.PLAYBACK_STALL_TICKS + 1)
    assert win.current_index == 1


def test_watchdog_reloads_once_mid_track_then_skips(yp, cwin, qapp, fast):
    win = cached_queue(yp, cwin, [128, 129])
    win.audio_output = type("Out", (), {"setDevice": lambda self, dev: None})()
    win.play_index(0)
    win.player.pos, win.player.dur = 30000, 180000
    tick(win, yp.PLAYBACK_STALL_TICKS + 1)
    # Erster Eingriff: dieselbe Datei neu laden und an derselben Stelle fortsetzen
    assert win.current_index == 0
    assert win.player.sources == [f"{tid(128)}.webm"] * 2
    assert win.player.seeks[-1] == 30000 and win.player.state == PLAYING
    win.player.pos = 30000
    tick(win, yp.PLAYBACK_STALL_TICKS + 1)
    # Zweiter Eingriff: Titel aufgeben und weiterspringen
    assert status(win).startswith("FEHLER: Wiedergabe kommt nicht voran")
    assert wait_until(qapp, lambda: win.current_index == 1 and win.player.state == PLAYING)


def test_watchdog_does_nothing_after_queue_end_or_stop(yp, cwin):
    win = cached_queue(yp, cwin, [130])
    win.play_index(0)
    end_of_media(win, 1000, 1000)
    plays = win.player.play_calls
    tick(win, yp.PLAYBACK_STALL_TICKS * 3)
    assert status(win) == "ENDE" and win.player.play_calls == plays


def test_watchdog_gives_up_on_a_download_without_progress(yp, cwin, qapp, net, fast, monkeypatch):
    monkeypatch.setattr(yp, "DOWNLOAD_STALL_TICKS", 5)
    make_cached(yp, 133)
    win = cwin
    win.queue = [make_track(132), make_track(133)]
    net.gates[tid(132)] = threading.Event()     # yt-dlp hängt
    win.play_index(0)
    assert wait_until(qapp, lambda: yp.download_activity(tid(132)) is not None)
    tick(win, 5)
    assert win.current_index == 0
    tick(win, 2)
    assert status(win).startswith("FEHLER: Download reagiert nicht")
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(133)}.webm"])


def test_watchdog_keeps_a_download_that_makes_progress(yp, cwin, qapp, net, monkeypatch):
    monkeypatch.setattr(yp, "DOWNLOAD_STALL_TICKS", 3)
    win = cwin
    win.queue = [make_track(134), make_track(135)]
    net.plans[tid(134)] = ["progress"]
    net.gates[tid(134)] = threading.Event()
    win.play_index(0)
    assert wait_until(qapp, lambda: yp.download_activity(tid(134)) is not None)
    for _ in range(12):
        before = yp.download_activity(tid(134))
        assert wait_until(qapp, lambda before=before: yp.download_activity(tid(134)) != before)
        tick(win)
    assert win.current_index == 0 and status(win) == "LÄDT CACHE..."
    net.gates[tid(134)].set()
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(134)}.webm"])
    assert yp.download_activity(tid(134)) is None


def test_watchdog_timer_runs_in_the_real_window(window):
    assert window._watchdog_timer.isActive()
    assert window._watchdog_timer.interval() == 1000


def test_player_error_and_device_change_are_logged_not_raised(yp, cwin, caplog):
    win = cached_queue(yp, cwin, [136])
    win.play_index(0)
    with caplog.at_level(logging.DEBUG, logger="yplayer"):
        win.on_player_error(QMediaPlayer.Error.ResourceError, "Could not open file")
        win.on_player_error(QMediaPlayer.Error.NoError, "")
        win.on_audio_outputs_changed()
    assert "Player-Fehler: ResourceError" in caplog.text
    assert win.current_index == 0


# ---------------------------------------------------------------------------
# Weiteres
# ---------------------------------------------------------------------------
def test_prune_protects_wrap_around_successor_and_prefetch(yp, cwin, monkeypatch):
    win = cached_queue(yp, cwin, [140, 141, 142])
    win.repeat_mode = "all"
    started = []
    monkeypatch.setattr(win.thread_pool, "start", started.append)
    win.current_index = 2
    win._prefetch_state = (tid(141), threading.Event())
    win.start_cache_prune()
    prune = [w for w in started if isinstance(w, yp.CachePruneWorker)][0]
    assert set(prune.protected_ids) == {tid(142), tid(140), tid(141)}


def test_playback_log_lines_never_contain_titles(yp, cwin, qapp, net, fast, caplog):
    secret = "GeheimerSongtitel"
    make_cached(yp, 150)
    win = cwin
    win.queue = [make_track(150, secret), make_track(151, secret), make_track(152, secret)]
    # Der erste Versuch kann auch vom Vorladen stammen
    net.plans[tid(151)] = ["network", "network", "dead"]
    with caplog.at_level(logging.DEBUG, logger="yplayer"):
        win.play_index(0)
        end_of_media(win, 1000, 1000)
        assert wait_until(qapp, lambda: win.player.sources[-1] == f"{tid(152)}.webm")
        win.player.pos = win.player.dur = 500
        tick(win, yp.PLAYBACK_STALL_TICKS + 1)
    text = caplog.text
    assert secret not in text
    # Die Übergänge, nach denen man bei einer Fehlermeldung fragen kann, stehen im Protokoll
    for needle in ("Wiedergabe gestartet: id=", "Titelende: id=", "neuer Versuch 1/2", "Wiedergabe fehlgeschlagen: id=",
                   "Überspringe id=", "Wiedergabe steht: id="):
        assert needle in text, needle


# ---------------------------------------------------------------------------
# Ursache 5: Suchlauf genau ans Ende / "Zurück" nach dem Ende
# ---------------------------------------------------------------------------
def test_seek_never_lands_exactly_on_the_end(yp, cwin):
    """Ein Sprung genau auf die Dauer ließ den Player "spielend" stehen - ohne Titelende."""
    win = cached_queue(yp, cwin, [160, 161])
    win.play_index(0)
    win.player.dur = 6000
    win.player.pos = 5500
    win.seek_relative(5000)                 # Pfeil-rechts kurz vor Schluss
    assert win.player.seeks[-1] == 6000 - yp.SEEK_END_MARGIN_MS
    win.slider_progress.setValue(1000)      # Regler ganz nach rechts
    win.on_seek_released()
    assert win.player.seeks[-1] == 6000 - yp.SEEK_END_MARGIN_MS
    win.player.dur = 100                    # kürzer als der Abstand: nie negativ
    win.seek_relative(5000)
    assert win.player.seeks[-1] == 0


def test_click_on_progress_bar_seeks(yp, cwin, qapp):
    from PyQt6.QtWidgets import QAbstractSlider
    win = cached_queue(yp, cwin, [162])
    win.play_index(0)
    win.player.dur = 100000
    win.slider_progress.setValue(100)
    win.slider_progress.triggerAction(QAbstractSlider.SliderAction.SliderPageStepAdd)
    pump(qapp, 0.05)
    expected = int(win.slider_progress.value() / 1000 * 100000)
    assert win.slider_progress.value() > 100 and win.player.seeks[-1] == expected
    # Während des Ziehens springt nichts (das erledigt das Loslassen)
    seeks = len(win.player.seeks)
    win.on_seek_action(QAbstractSlider.SliderAction.SliderMove.value)
    pump(qapp, 0.05)
    assert len(win.player.seeks) == seeks


def test_prev_after_queue_end_restarts_the_last_track(yp, cwin):
    win = cached_queue(yp, cwin, [163, 164])
    win.play_index(1)
    end_of_media(win, 180000, 180000)
    assert status(win) == "ENDE" and win.player.state == STOPPED
    win.play_prev()
    assert win.player.seeks[-1] == 0 and win.player.state == PLAYING
    assert win.current_index == 1 and status(win) == "SPIELT"
    end_of_media(win, 180000, 180000)       # und sein Ende zählt wieder
    assert status(win) == "ENDE"


# ---------------------------------------------------------------------------
# Weitere Befunde im selben Code
# ---------------------------------------------------------------------------
def test_user_selection_resets_failure_counters(yp, cwin, qapp, net, fast):
    """Nach einem Stopp wegen Fehlern zählt die nächste Auswahl des Nutzers wieder von vorn."""
    win = cwin
    win.queue = [make_track(n) for n in range(170, 176)]
    win._consecutive_failures = 7
    win._network_failures = 7
    net.plans[tid(170)] = ["dead"]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(171)}.webm"])
    assert win._consecutive_failures == 1   # nicht 8: es wurde automatisch weitergesprungen


def test_automatic_advance_keeps_failure_counters(yp, cwin, qapp, net, fast, monkeypatch):
    monkeypatch.setattr(yp, "MAX_UNPLAYABLE_IN_A_ROW", 3)
    win = cwin
    win.queue = [make_track(n) for n in range(176, 182)]
    net.default = "dead"
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win).startswith("ANGEHALTEN"))
    assert win._consecutive_failures == 3 and win.current_index == 2


def test_player_error_without_recovery_by_qt_reloads_the_track(yp, cwin, qapp, monkeypatch):
    monkeypatch.setattr(yp, "PLAYER_ERROR_GRACE_MS", 0)
    win = cached_queue(yp, cwin, [182, 183])
    win.audio_output = type("Out", (), {"setDevice": lambda self, dev: None})()
    win.play_index(0)
    win.player.pos, win.player.dur = 40000, 180000
    win.player.state = STOPPED
    win.on_player_error(QMediaPlayer.Error.ResourceError, "device lost")
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(182)}.webm"] * 2)
    assert win.player.seeks[-1] == 40000 and win.player.state == PLAYING and win.current_index == 0


def test_player_error_is_ignored_when_playback_continues(yp, cwin, qapp, monkeypatch):
    monkeypatch.setattr(yp, "PLAYER_ERROR_GRACE_MS", 0)
    win = cached_queue(yp, cwin, [184, 185])
    win.play_index(0)
    win.on_player_error(QMediaPlayer.Error.FormatError, "kleiner Dekodierfehler")
    pump(qapp, 0.1)
    assert win.player.sources == [f"{tid(184)}.webm"] and win.current_index == 0


def test_same_track_queued_twice_removes_the_clicked_entry(yp, cwin):
    win = cached_queue(yp, cwin, [186])
    extra = make_track(187)
    make_cached(yp, 187)
    win.add_to_queue(extra)
    win.add_to_queue(extra)                 # zweimal "+": zwei eigenständige Einträge
    assert win.queue[1] is not win.queue[2]
    win.play_index(1)
    win.remove_from_queue(win.queue[2])     # den späteren Eintrag entfernen
    assert win.current_index == 1 and len(win.queue) == 2
    # Der laufende Titel wurde weder entfernt noch neu gestartet
    assert win.queue[1]["id"] == tid(187) and win.player.sources[-1] == f"{tid(187)}.webm"
    assert win.player.sources.count(f"{tid(187)}.webm") == 1


def test_blocking_cache_entries_are_removed_before_download(yp, cwin, qapp, net, fast, tmp_path):
    """Symlink, Ordner oder fremde Endung unter "<id>.*": yt-dlp hielte den Titel für geladen."""
    target = tmp_path / "ziel.webm"
    target.write_bytes(b"x" * 10)
    link = yp.CACHE_AUDIO / f"{tid(188)}.webm"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("keine Symlinks auf diesem System")
    folder = yp.CACHE_AUDIO / f"{tid(188)}.m4a"
    folder.mkdir()
    (folder / "inhalt").write_bytes(b"x")
    odd = yp.CACHE_AUDIO / f"{tid(188)}.unknown_video"
    odd.write_bytes(b"x" * 10)
    part = yp.CACHE_AUDIO / f"{tid(188)}.opus.part"
    part.write_bytes(b"x" * 10)
    assert yp.get_cached_audio_path(tid(188)) is None

    win = cwin
    win.queue = [make_track(188)]
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.sources == [f"{tid(188)}.webm"])
    assert not link.is_symlink() and link.is_file()         # jetzt die echte, neu geladene Datei
    assert target.exists()                                  # das Ziel des Symlinks bleibt unberührt
    assert not folder.exists() and not odd.exists()
    assert part.exists()                                    # unfertige Downloads bleiben zum Fortsetzen


def test_prune_checks_protection_at_delete_time(yp):
    """Der Nutzer ist inzwischen zu einem anderen Titel gesprungen: dessen Datei bleibt."""
    old = make_cached(yp, 190)
    new = make_cached(yp, 191)
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    removed = yp.prune_audio_cache(1, protected_ids=(), current_protected_ids=lambda: {tid(190)})
    assert [os.path.basename(p) for p in removed] == [new.name] and old.exists()

    def broken():
        raise RuntimeError("Fenster schon weg")

    assert yp.prune_audio_cache(1, protected_ids=(), current_protected_ids=broken) == []
    assert old.exists()


@pytest.fixture
def presence(cwin, monkeypatch):
    seen = []
    cwin.discord_user = {"id": "1", "username": "tester"}
    cwin.settings["discord_rpc"] = True
    monkeypatch.setattr(cwin.discord_worker, "update_track",
                        lambda track, is_playing, position_ms=0, duration_ms=0:
                        seen.append((track.get("id"), is_playing, position_ms, duration_ms)))
    monkeypatch.setattr(cwin.discord_worker, "clear_track", lambda: seen.append(None))
    return seen


def test_discord_gets_duration_and_seeks(yp, cwin, presence):
    win = cached_queue(yp, cwin, [192, 193])
    win.play_index(0)
    win.player.dur = 180000
    win.on_playback_state_changed(PLAYING)      # jetzt kennt der Player die Dauer
    assert presence[-1] == (tid(192), True, 0, 180000)
    win.player.pos = 10000
    win.seek_relative(5000)
    assert presence[-1] == (tid(192), True, 15000, 180000)
    win.repeat_mode = "one"
    end_of_media(win, 180000, 180000)
    assert presence[-1] == (tid(192), True, 0, 180000)


def test_discord_is_cleared_at_queue_end_and_after_failure(yp, cwin, presence):
    win = cached_queue(yp, cwin, [194])
    win.play_index(0)
    end_of_media(win, 1000, 1000)
    assert status(win) == "ENDE" and presence[-1] is None
    win.play_index(0)
    assert presence[-1] is not None
    win._handle_track_failure("kaputt")
    assert presence[-1] is None


def test_player_commands_reach_the_real_player_through_signals(yp, window, qapp, tmp_path):
    """Die Befehle laufen als direkte Qt-Verbindung (ohne GIL) - und kommen wirklich an."""
    assert window._wired_player is window.player
    url = QUrl.fromLocalFile(str(tmp_path / "gibt-es-nicht.webm"))
    window._player_do("setSource", url)
    assert window.player.source() == url
    window._player_do("stop")
    window._player_do("setSource", QUrl())
    assert window.player.source().isEmpty()
    for action in ("play", "pause", "stop"):
        window._player_do(action)
    window._player_do("setPosition", 0)


def test_exit_watchdog_is_armed_only_by_the_real_application(yp, window, monkeypatch):
    armed = []
    monkeypatch.setattr(yp.faulthandler, "dump_traceback_later",
                        lambda timeout, exit=False, file=None: armed.append((timeout, exit)))
    monkeypatch.setattr(yp, "_EXIT_WATCHDOG_FILES", [])
    assert window.exit_watchdog_enabled is False
    window.close()
    assert armed == []                          # Tests schließen viele Fenster
    # Auch ein direkter Aufruf bleibt wirkungslos, solange der Prozess nicht YPlayer gehört
    assert yp.arm_exit_watchdog() is False
    assert armed == []
    monkeypatch.setitem(yp._PROCESS_OWNER, "owned", True)     # das setzt nur main() als Einstiegspunkt
    assert yp.arm_exit_watchdog() is True
    assert armed == [(yp.EXIT_WATCHDOG_SECONDS, True)]
    monkeypatch.setattr(yp.faulthandler, "cancel_dump_traceback_later", lambda: armed.append("cancelled"))
    yp.disarm_exit_watchdog()
    assert armed[-1] == "cancelled" and yp._EXIT_WATCHDOG_FILES == []


def test_close_arms_exit_watchdog_when_enabled(yp, window, monkeypatch):
    armed = []
    monkeypatch.setattr(yp, "arm_exit_watchdog", lambda: armed.append(True))
    window.exit_watchdog_enabled = True
    window.close()
    assert armed == [True]
    assert not window._watchdog_timer.isActive()


# ---------------------------------------------------------------------------
# Echte Mediendateien über den echten QMediaPlayer
# ---------------------------------------------------------------------------
FFMPEG = shutil.which("ffmpeg")
SINE = ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.4"]
CLIPS = {
    "ok.webm": [*SINE, "-c:a", "libopus"],
    "ok.m4a": [*SINE, "-c:a", "aac"],
    # Ohne Dauer im Kopf: duration() bleibt 0
    "nodur.webm": [*SINE, "-c:a", "libopus", "-f", "webm", "-live", "1"],
    # Nur eine Videospur: der Player bleibt nach dem Ende "spielend" stehen
    "videoonly.webm": ["-f", "lavfi", "-i", "testsrc=s=32x32:d=0.4:r=10", "-c:v", "libvpx", "-an"],
}


@pytest.fixture(scope="session")
def media(tmp_path_factory, qapp):
    """Erzeugt kurze Testdateien und prüft, ob das Backend hier überhaupt abspielt."""
    if not FFMPEG:
        pytest.skip("ffmpeg ist nicht installiert")
    directory = tmp_path_factory.mktemp("media")
    for name, args in CLIPS.items():
        try:
            subprocess.run([FFMPEG, "-loglevel", "error", "-y", *args, str(directory / name)],
                           check=True, timeout=60, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            pytest.skip(f"ffmpeg kann {name} nicht erzeugen: {e}")
    garbage = directory / "garbage.webm"
    garbage.write_bytes(bytes(range(256)) * 8)

    from PyQt6.QtMultimedia import QAudioOutput
    player = QMediaPlayer()
    output = QAudioOutput()
    player.setAudioOutput(output)
    seen = []
    player.mediaStatusChanged.connect(seen.append)
    player.setSource(QUrl.fromLocalFile(str(directory / "ok.webm")))
    player.play()
    ok = wait_until(qapp, lambda: STATUS.EndOfMedia in seen or STATUS.InvalidMedia in seen, timeout=8)
    player.stop()
    player.setSource(QUrl())
    qapp.processEvents()
    if not ok or STATUS.EndOfMedia not in seen:
        pytest.skip("Das Qt-Multimedia-Backend spielt hier keine Dateien ab")
    return directory


@pytest.fixture
def real(yp, window, qapp, media, net, monkeypatch):
    """Echtes Fenster mit echtem Player; "Downloads" kopieren die Testdateien in den Cache."""
    monkeypatch.setattr(yp, "AUTO_SKIP_DELAY_MS", 0)
    clips = {}

    def queue(*names):
        window.queue = []
        for name in names:
            track = make_track(900 + len(clips), title=name)
            clips[track["id"]] = name
            shutil.copyfile(media / name, yp.CACHE_AUDIO / f"{track['id']}{os.path.splitext(name)[1]}")
            window.queue.append(track)
        return window

    window.started = []
    window.player.mediaStatusChanged.connect(
        lambda s: window.started.append(window.current_index) if s == STATUS.BufferedMedia else None)
    yield queue
    window.player.stop()
    window.player.setSource(QUrl())
    qapp.processEvents()


def test_real_queue_plays_through_mixed_formats(real, qapp):
    win = real("ok.webm", "ok.m4a", "ok.webm")
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win) == "ENDE", timeout=15)
    assert win.current_index == 2 and win.started == [0, 1, 2]


def test_real_file_without_duration_does_not_stop_the_queue(real, qapp):
    win = real("nodur.webm", "ok.webm")
    win.play_index(0)
    assert wait_until(qapp, lambda: win.current_index == 1, timeout=15)
    assert wait_until(qapp, lambda: status(win) == "ENDE", timeout=15)


def test_real_unplayable_file_is_skipped(real, qapp):
    win = real("garbage.webm", "ok.webm")
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win) == "ENDE", timeout=15)
    assert win.current_index == 1 and win.started == [1]


def test_real_repeat_one_and_same_file_twice(real, qapp):
    win = real("ok.webm")
    win.repeat_mode = "one"
    win.play_index(0)
    assert wait_until(qapp, lambda: len(win.started) >= 3, timeout=15)
    win.repeat_mode = "all"     # eine Warteschlange mit einem Titel: dieselbe Datei erneut laden
    count = len(win.started)
    assert wait_until(qapp, lambda: len(win.started) >= count + 2, timeout=15)
    assert win.current_index == 0


def test_real_stuck_player_is_rescued_by_the_watchdog(yp, real, qapp, monkeypatch):
    monkeypatch.setattr(yp, "PLAYBACK_STALL_TICKS", 3)
    win = real("videoonly.webm", "ok.webm")
    win._watchdog_timer.setInterval(100)
    win.play_index(0)
    assert wait_until(qapp, lambda: status(win) == "ENDE", timeout=15)
    assert win.current_index == 1


def make_wav(path, seconds=1.5, rate=8000):
    import math
    import struct
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 10))) for i in range(int(seconds * rate))))


def test_real_seek_to_the_very_end_still_advances(yp, real, qapp, media):
    for name in ("a.wav", "b.wav"):
        if not (media / name).exists():
            make_wav(media / name)
    win = real("a.wav", "b.wav")
    win.play_index(0)
    assert wait_until(qapp, lambda: win.player.position() > 100 and win.player.duration() > 0, timeout=8)
    win.slider_progress.setValue(1000)          # Regler ganz nach rechts
    win.on_seek_released()
    assert wait_until(qapp, lambda: win.current_index == 1, timeout=8)


def _mouse(widget, kind, x, y=None, button=None):
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QMouseEvent
    from PyQt6.QtWidgets import QApplication

    left = Qt.MouseButton.LeftButton
    button = left if button is None else button
    buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else left
    pos = QPointF(x, widget.height() / 2 if y is None else y)
    event = QMouseEvent(kind, pos, widget.mapToGlobal(pos), button if kind != QEvent.Type.MouseMove else Qt.MouseButton.NoButton,
                        buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def test_click_in_the_groove_seeks_to_the_click_position(yp, cwin, qapp):
    """Ein Klick in die Leiste springt genau dorthin - nicht nur einen Seitenschritt weiter."""
    from PyQt6.QtCore import QEvent

    win = cached_queue(yp, cwin, [165])
    win.play_index(0)
    win.player.dur = 200000
    slider = win.slider_progress
    assert isinstance(slider, yp.SeekSlider)
    slider.resize(500, 24)
    slider.setValue(100)
    seeks = len(win.player.seeks)

    _mouse(slider, QEvent.Type.MouseButtonPress, 375)          # drei Viertel der Leiste
    assert win.is_seeking and slider.isSliderDown()
    assert len(win.player.seeks) == seeks                      # gesprungen wird beim Loslassen
    assert 700 <= slider.value() <= 800
    clicked = slider.value()
    # Eine Positionsmeldung des Players darf den Regler jetzt nicht zurückholen
    win.on_position_changed(20000)
    assert slider.value() == clicked
    _mouse(slider, QEvent.Type.MouseButtonRelease, 375)
    assert not win.is_seeking and not slider.isSliderDown()
    assert win.player.seeks[-1] == int(clicked / 1000 * 200000)

    # Mit gehaltener Taste lässt sich von der Klickstelle aus weiterziehen
    _mouse(slider, QEvent.Type.MouseButtonPress, 100)
    low = slider.value()
    assert 150 <= low <= 250
    _mouse(slider, QEvent.Type.MouseMove, 250)
    assert 450 <= slider.value() <= 550 and len(win.player.seeks) == seeks + 1
    dragged = slider.value()
    _mouse(slider, QEvent.Type.MouseButtonRelease, 250)
    assert win.player.seeks[-1] == int(dragged / 1000 * 200000)

    # Ganz rechts: die Sicherheitsmarge vor dem Titelende bleibt
    _mouse(slider, QEvent.Type.MouseButtonPress, 499)
    _mouse(slider, QEvent.Type.MouseButtonRelease, 499)
    assert slider.value() == 1000 or win.player.seeks[-1] == 200000 - yp.SEEK_END_MARGIN_MS
    assert win.player.seeks[-1] == 200000 - yp.SEEK_END_MARGIN_MS


def test_click_in_the_groove_without_a_track_does_not_stick(yp, cwin, qapp):
    from PyQt6.QtCore import QEvent

    win = cwin
    slider = win.slider_progress
    slider.resize(500, 24)
    win.player.dur = 0
    seeks = len(win.player.seeks)
    _mouse(slider, QEvent.Type.MouseButtonPress, 300)
    _mouse(slider, QEvent.Type.MouseButtonRelease, 300)
    assert slider.value() == 0 and not win.is_seeking and len(win.player.seeks) == seeks


def test_seek_slider_leaves_other_buttons_and_the_handle_to_qt(yp, qapp):
    from PyQt6.QtCore import QEvent, Qt

    slider = yp.SeekSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 1000)
    slider.resize(500, 24)
    moved, released = [], []
    slider.sliderMoved.connect(moved.append)
    slider.sliderReleased.connect(lambda: released.append(True))
    _mouse(slider, QEvent.Type.MouseButtonPress, 250, button=Qt.MouseButton.RightButton)
    _mouse(slider, QEvent.Type.MouseButtonRelease, 250, button=Qt.MouseButton.RightButton)
    assert slider.value() == 0 and not moved and not released
    # Klick auf die aktuelle Stelle des Reglers (Griff): kein Sprung
    _mouse(slider, QEvent.Type.MouseButtonPress, 3)
    _mouse(slider, QEvent.Type.MouseButtonRelease, 3)
    assert slider.value() == 0 and released == [True]
    # Ein leerer Bereich (min == max) darf nicht rechnen
    slider.setRange(0, 0)
    _mouse(slider, QEvent.Type.MouseButtonPress, 250)
    _mouse(slider, QEvent.Type.MouseButtonRelease, 250)
    assert slider.value() == 0
    slider.deleteLater()


@pytest.mark.parametrize("text, state", [
    ("BEREIT", "idle"), ("LÄDT CACHE...", "idle"), ("PAUSIERT", "idle"), ("ENDE", "idle"),
    ("SPIELT", "playing"), ("SPIELT (NEU GESTARTET)", "playing"), ("LIVE", "playing"),
    ("NEUER VERSUCH 1/2: Zeitüberschreitung", "waiting"),
    ("WARTET: Laden fehlgeschlagen – neuer Versuch in 5 s", "waiting"),
    ("ANGEHALTEN: kein abspielbarer Titel in der Warteschlange", "error"),
    ("FEHLER: Ungültige Titel-ID", "error"),
])
def test_every_playback_status_has_a_themed_state(yp, qapp, text, state):
    """Die neuen Zustände (wartet, angehalten) werden wie alle anderen über das Stylesheet gefärbt."""
    label = yp.StatusLabel()
    label.setObjectName("stream_status")
    label.setText(text)
    assert label.property("state") == state
    assert state == "idle" or f'#stream_status[state="{state}"]' in yp.QSS_TEMPLATE.template
    label.deleteLater()


def test_status_texts_used_by_the_playback_code_are_all_classified(yp):
    """Jeder Statustext aus dem Quelltext fällt in einen bekannten Zustand; neue Präfixe fallen hier auf."""
    import re

    import pathlib

    source = pathlib.Path(yp.__file__).read_text(encoding="utf-8")
    texts = re.findall(r'lbl_stream_status\.setText(?:,\s*|\(\s*f?)"([A-ZÄÖÜ ]+)', source)
    prefixes = {t.strip() for t in texts}
    assert {"SPIELT", "WARTET", "ANGEHALTEN", "FEHLER", "NEUER VERSUCH"} <= prefixes
    idle = {p for p in prefixes if yp.StatusLabel.state_for(p) == "idle"}
    assert idle <= {"BEREIT", "LÄDT CACHE", "PAUSIERT", "ENDE"}, idle


def test_long_status_wraps_instead_of_ending_early(yp, qapp):
    """Die langen Meldungen (wartet, angehalten) sind in der Leiste ganz zu lesen: bis zu drei Zeilen."""
    from PyQt6.QtGui import QFontMetrics

    label = yp.StatusLabel(tracking=0.8)
    label.setObjectName("stream_status")
    text = "ANGEHALTEN: Laden mehrfach fehlgeschlagen – Verbindung prüfen, dann Play drücken"
    label.setText(text)
    assert label.text() == text                              # text() bleibt vollständig
    font = label._paint_font()
    width = QFontMetrics(font).horizontalAdvance(text) // 2
    lines, truncated = label._wrapped_lines(text, font, width, label.MAX_LINES)
    assert 2 <= len(lines) <= label.MAX_LINES and not truncated
    assert " ".join(lines) == text
    # Reicht auch das nicht, endet die letzte Zeile mit "…" und der Tooltip zeigt alles
    label.resize(90, 60)
    label.grab()
    assert "Play drücken" in label.toolTip()
    lines, truncated = label._wrapped_lines(text, font, 90, label.MAX_LINES)
    assert truncated and len(lines) == label.MAX_LINES and lines[-1].endswith("…")
    # Kurze Texte bleiben einzeilig und ohne Tooltip
    label.setText("SPIELT")
    label.resize(220, 60)
    label.grab()
    assert label.toolTip() == ""
    label.deleteLater()


def test_account_status_shrinks_slightly_before_it_is_cut(yp, qapp):
    """„● ANDERES KONTO“ ist etwas breiter als der Platz neben der Schaltfläche: erst fällt die
    Laufweite weg, dann schrumpft die Schrift um höchstens ein Pixel - gekürzt wird zuletzt."""
    from PyQt6.QtGui import QFontMetrics

    label = yp.ElidedLabel(tracking=0.6, shrink=1)
    font = label._paint_font()
    font.setPixelSize(10)
    text = "● ANDERES KONTO"
    full = QFontMetrics(font).horizontalAdvance(text)
    assert label._fitted_font(font, text, full) is font                 # passt: unverändert
    fitted = label._fitted_font(font, text, full - 8)
    assert QFontMetrics(fitted).horizontalAdvance(text) <= full - 8
    assert fitted.pixelSize() >= 9
    tight = label._fitted_font(font, text, full // 2)                   # viel zu schmal: höchstens 1 px kleiner
    assert tight.pixelSize() == 9
    plain = yp.ElidedLabel(tracking=0.6)
    assert plain._fitted_font(font, text, 10) is font                   # ohne shrink nie
    label.deleteLater()
    plain.deleteLater()
