"""Sicherheitstests für Bilder, Bild-Abruf, Audio-Download und gespeicherte Kontodaten.

Es findet kein Netzwerkzugriff statt: der Bild-Opener und yt_dlp sind ersetzt bzw.
werden nur bis zu dem Punkt ausgeführt, an dem eine Anfrage abgelehnt wird.
"""
import io
import json
import logging
import os
import struct
import threading
import time
import urllib.error
import urllib.request
import urllib.response
import zlib
from email.message import Message

import pytest
import yt_dlp

# Das Original merken: die Tests ersetzen yt_dlp.YoutubeDL durch eine Attrappe
REAL_YOUTUBE_DL = yt_dlp.YoutubeDL

VID = "dQw4w9WgXcQ"
VID2 = "aaaaaaaaaaa"
GOOD_URL = "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"


# ---------------------------------------------------------------------------
# Hilfsmittel
# ---------------------------------------------------------------------------
def encoded_image(width=4, height=4, fmt="PNG"):
    from PyQt6.QtCore import QBuffer, QIODevice
    from PyQt6.QtGui import QImage

    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(0xFF336699)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, fmt)
    return bytes(buf.data())


def _png_chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def png_header_only(width, height):
    """Winzige Datei, deren Kopf riesige Abmessungen behauptet (Dekompressionsbombe im Kleinen)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(b"\0" * 64))


def png_real(width, height):
    """Vollständiges, gültiges PNG (einfarbig -> wenige hundert Bytes trotz großer Fläche)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = zlib.compress((b"\0" + b"\0" * (width * 4)) * height, 9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", raw) + _png_chunk(b"IEND", b"")


SVG_BOMB = (b'<svg xmlns="http://www.w3.org/2000/svg" width="8000" height="8000">'
            b'<rect width="8000" height="8000"/></svg>')
SVG_LOCAL_FILE = (b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" '
                  b'xmlns:xlink="http://www.w3.org/1999/xlink" width="10" height="10">'
                  b'<image xlink:href="/etc/hostname" width="10" height="10"/></svg>')


@pytest.fixture(scope="module")
def png(qapp):
    return encoded_image()


@pytest.fixture
def thumbs(yp, tmp_path, monkeypatch):
    d = tmp_path / "thumbs"
    d.mkdir()
    monkeypatch.setattr(yp, "CACHE_THUMBS", d)
    return d


@pytest.fixture
def audio_dir(yp, tmp_path, monkeypatch):
    d = tmp_path / "audio"
    d.mkdir()
    monkeypatch.setattr(yp, "CACHE_AUDIO", d)
    return d


class FakeResponse:
    """Antwort-Attrappe; `drip` liefert je Lesevorgang nur so viele Bytes (tröpfelnder Server)."""

    def __init__(self, data, url=GOOD_URL, headers=None, drip=None, on_read=None):
        self._data = data
        self._pos = 0
        self._url = url
        self._drip = drip
        self._on_read = on_read
        self.headers = headers if headers is not None else {}
        self.reads = 0
        self.closed = False

    def read1(self, amt=-1):
        self.reads += 1
        if self._on_read:
            self._on_read()
        if amt is None or amt < 0:
            amt = len(self._data)
        if self._drip:
            amt = min(amt, self._drip)
        chunk = self._data[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk

    read = read1

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


@pytest.fixture
def opener(yp, monkeypatch):
    """Ersetzt den Bild-Opener; zeichnet die angefragten Adressen auf."""
    state = type("State", (), {"response": None, "calls": []})()

    def fake_open(req, timeout=None):
        state.calls.append(req.full_url)
        return state.response

    monkeypatch.setattr(yp._IMAGE_OPENER, "open", fake_open)
    return state


def forbid_network(monkeypatch):
    import socket

    def boom(*a, **k):
        raise AssertionError("Netzwerkzugriff im Test")

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)


# ---------------------------------------------------------------------------
# 1. Bild-/Dekompressionsbomben
# ---------------------------------------------------------------------------
def test_normal_images_are_still_accepted(yp, qapp):
    for data in (encoded_image(1280, 720, "JPG"), encoded_image(480, 360, "PNG"), encoded_image(88, 88, "PNG")):
        assert yp._is_valid_image(data)
        assert yp._decode_image(data) is not None
    limit = yp.IMAGE_MAX_DIMENSION
    assert yp._decode_image(png_real(limit, 8)).width() == limit


def test_webp_and_gif_are_accepted_when_qt_supports_them(yp, qapp):
    from PyQt6.QtGui import QImageWriter

    writable = {bytes(f).decode() for f in QImageWriter.supportedImageFormats()}
    for fmt in ("webp", "gif"):
        assert fmt in yp.IMAGE_FORMATS
        if fmt in writable:
            assert yp._is_valid_image(encoded_image(16, 16, fmt.upper()))


@pytest.mark.parametrize("size", [(8000, 8000), (60000, 60000), (4097, 4), (4, 4097)])
def test_huge_declared_dimensions_are_rejected_before_decoding(yp, qapp, size, monkeypatch):
    from PyQt6.QtGui import QImageReader

    def no_read(self, *a):
        raise AssertionError("Bild darf nicht dekodiert werden")

    monkeypatch.setattr(QImageReader, "read", no_read)
    data = png_header_only(*size)
    assert len(data) < 200
    assert yp._decode_image(data) is None
    assert yp._decode_image(data, max_edge=240) is None
    assert not yp._is_valid_image(data)


def test_real_oversized_image_is_rejected(yp, qapp):
    data = png_real(yp.IMAGE_MAX_DIMENSION + 1, 8)
    assert len(data) < 5000
    assert not yp._is_valid_image(data)


@pytest.mark.parametrize("data", [SVG_BOMB, SVG_LOCAL_FILE, zlib.compress(SVG_BOMB), b"", b"kein bild", None])
def test_svg_and_garbage_are_rejected(yp, qapp, data):
    assert yp._decode_image(data) is None
    assert not yp._is_valid_image(data)


def test_gzipped_svg_is_rejected(yp, qapp):
    import gzip

    assert not yp._is_valid_image(gzip.compress(SVG_BOMB))


@pytest.mark.parametrize("fmt", ["BMP", "PPM", "XPM", "ICO"])
def test_other_qt_formats_are_rejected(yp, qapp, fmt):
    from PyQt6.QtGui import QImageWriter

    if fmt.lower().encode() not in [bytes(f) for f in QImageWriter.supportedImageFormats()]:
        pytest.skip(f"{fmt} kann hier nicht erzeugt werden")
    data = encoded_image(8, 8, fmt)
    from PyQt6.QtGui import QImage
    assert not QImage.fromData(data).isNull()  # Qt selbst könnte es lesen ...
    assert not yp._is_valid_image(data)        # ... die App nimmt es trotzdem nicht an


def test_allocation_limit_is_set_and_bounded(yp, qapp):
    from PyQt6.QtGui import QImageReader

    limit = QImageReader.allocationLimit()
    assert 0 < limit <= yp.IMAGE_ALLOC_LIMIT_MB <= 256
    # Das größte erlaubte Bild muss in das Limit passen
    assert yp.IMAGE_MAX_DIMENSION ** 2 * 4 <= limit * 1024 * 1024


def test_decode_scales_directly_to_display_size(yp, qapp):
    img = yp._decode_image(encoded_image(1280, 720, "JPG"), max_edge=240)
    assert (img.width(), img.height()) == (240, 135)
    img = yp._decode_image(encoded_image(90, 300, "PNG"), max_edge=240)
    assert (img.width(), img.height()) == (72, 240)
    # Kleine Bilder werden nicht vergrößert
    img = yp._decode_image(encoded_image(32, 16, "PNG"), max_edge=240)
    assert (img.width(), img.height()) == (32, 16)


def test_decode_rejects_data_over_byte_limit(yp, qapp, png, monkeypatch):
    monkeypatch.setattr(yp, "IMAGE_MAX_BYTES", len(png) - 1)
    assert yp._decode_image(png) is None


@pytest.mark.parametrize("payload", [SVG_BOMB, SVG_LOCAL_FILE, png_header_only(8000, 8000)])
def test_cached_bomb_is_discarded(yp, qapp, thumbs, payload):
    path = thumbs / f"{VID}.jpg"
    path.write_bytes(payload)
    assert yp._read_cached_image(path) is None
    assert not path.exists()


@pytest.mark.parametrize("payload", [SVG_BOMB, png_header_only(8000, 8000)])
def test_downloaded_bomb_is_neither_returned_nor_cached(yp, qapp, thumbs, opener, payload):
    opener.response = FakeResponse(payload)
    calls = []
    yp.ThumbnailLoader(GOOD_URL, VID, lambda tid, data: calls.append(tid)).run()
    assert opener.calls == [GOOD_URL]
    assert calls == [] and list(thumbs.iterdir()) == []


def test_window_thumbnail_paths_use_guarded_decoder(yp, qapp, window, monkeypatch):
    started = []
    monkeypatch.setattr(window.thumb_pool, "start", lambda task, *a: started.append(task), raising=False)
    track = {"id": VID, "title": "t", "thumbnail": GOOD_URL}
    window.request_thumbnail(track, yp.TrackRowWidget(track))
    callback = started[0].callback

    for bad in (SVG_BOMB, SVG_LOCAL_FILE, png_header_only(8000, 8000)):
        callback(VID, bad)
        window.on_thumb_loaded(VID, bad)
    qapp.processEvents()
    assert VID not in window.cached_pixmaps

    window.on_thumb_loaded(VID, encoded_image(1280, 720, "JPG"))
    pix = window.cached_pixmaps[VID]
    assert (pix.width(), pix.height()) == (window.THUMB_MAX_EDGE, 135)


def test_google_avatar_goes_through_guarded_decoder(yp, qapp, window, thumbs, png):
    avatar = thumbs / "google_avatar_tester.png"
    avatar.write_bytes(png)
    window.google_account_info = {"avatar_path": str(avatar)}
    assert window.get_google_avatar_pixmap(32) is not None

    avatar.write_bytes(SVG_BOMB)
    assert window.get_google_avatar_pixmap(32) is None
    avatar.write_bytes(png_header_only(30000, 30000))
    assert window.get_google_avatar_pixmap(32) is None


# ---------------------------------------------------------------------------
# 2. SSRF: Host-Allowlist und Weiterleitungen
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://i.ytimg.com/vi/x/hqdefault.jpg",
    "https://i9.ytimg.com/vi/x/hq720.jpg?sqp=abc&rs=def",
    "https://lh3.googleusercontent.com/abc=w544-h544-l90-rj",
    "https://yt3.ggpht.com/abc=s88-c-k-c0x00ffffff-no-rj",
    "https://yt3.googleusercontent.com/abc",
    "https://www.gstatic.com/youtube/img/x.png",
    "https://music.youtube.com/img/x.png",
    "https://ytimg.com/x.png",
    "https://I.YTIMG.COM:443/x.png",
])
def test_known_image_hosts_are_allowed(yp, url):
    # Das Ergebnis wird aus den geprüften Teilen neu zusammengesetzt: Schema und Host klein geschrieben
    assert yp._normalize_image_url(url) == url.replace("I.YTIMG.COM", "i.ytimg.com")


@pytest.mark.parametrize("url", [
    "http://i.ytimg.com/vi/x/hqdefault.jpg",          # kein https
    "https://127.0.0.1/x.png",
    "https://localhost/x.png",
    "http://169.254.169.254/latest/meta-data/",
    "https://169.254.169.254/latest/meta-data/",
    "https://192.168.1.1/x.png",
    "https://[::1]/x.png",
    "https://example.com/x.png",
    "https://evilytimg.com/x.png",                    # kein Punkt vor dem Suffix
    "https://ytimg.com.evil.example/x.png",
    "https://i.ytimg.com.evil.example/x.png",
    "https://i.ytimg.com@127.0.0.1/x.png",            # Benutzerteil täuscht den Host vor
    "https://127.0.0.1#@i.ytimg.com/x.png",
    "https://127.0.0.1\\@i.ytimg.com/x.png",
    "https://i.ytimg.com:8443/x.png",                 # fremder Port
    "https://i.ytimg.com:0x1bb/x.png",
    "https://i.ytimg.com./x.png",
    "https://i.ytimg.com /x.png",
    "https://i.ytimg.com/x.png\r\nHost: intern",
    "https:///i.ytimg.com/x.png",
    "ftp://i.ytimg.com/x.png",
    "file:///etc/passwd",
    "file://i.ytimg.com/etc/passwd",
    "data:image/png;base64,AAAA",
    "//127.0.0.1/x.png",
    "i.ytimg.com/x.png",
    "", None, 5, b"https://i.ytimg.com/x.png",
])
def test_everything_else_is_refused(yp, url):
    assert yp._normalize_image_url(url) == ""


def test_fetch_never_contacts_disallowed_hosts(yp, qapp, opener, png):
    opener.response = FakeResponse(png)
    for url in ("http://127.0.0.1:8080/admin?delete=1", "https://169.254.169.254/", "ftp://127.0.0.1/x",
                "http://i.ytimg.com/x.jpg", "https://example.com/a.png"):
        assert yp._fetch_image_bytes(url) is None
    assert opener.calls == []
    assert yp._fetch_image_bytes(GOOD_URL) == png


def test_cleaned_thumbnails_only_keep_allowed_hosts(yp):
    track = yp._clean_ytm_track({"videoId": VID, "thumbnails": [
        {"url": "http://127.0.0.1:9/x"}, {"url": "https://intern.lan/x.png"},
        {"url": "https://lh3.googleusercontent.com/ok"},
    ]})
    assert track["thumbnails"] == [{"url": "https://lh3.googleusercontent.com/ok"}]
    entry = yp.SearchWorker._normalize_entry({"id": VID, "thumbnail": "http://169.254.169.254/x"})
    assert entry["thumbnail"] == f"https://i.ytimg.com/vi/{VID}/hqdefault.jpg"


@pytest.mark.parametrize("target", [
    "http://127.0.0.1:8080/admin?delete=1",
    "ftp://127.0.0.1/x",
    "file:///etc/passwd",
    "https://127.0.0.1/x",
    "http://i.ytimg.com/x.jpg",
    "https://i.ytimg.com@127.0.0.1/x",
    "/relativ",
])
def test_redirect_handler_refuses_before_following(yp, target):
    handler = yp._ImageRedirectHandler()
    req = urllib.request.Request(GOOD_URL)
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(req, io.BytesIO(b""), 302, "Found", Message(), target)


def test_redirect_handler_allows_known_hosts(yp):
    handler = yp._ImageRedirectHandler()
    req = urllib.request.Request(GOOD_URL)
    new = handler.redirect_request(req, io.BytesIO(b""), 302, "Found", Message(), "https://yt3.ggpht.com/b")
    assert new.full_url == "https://yt3.ggpht.com/b"
    assert handler.max_redirections <= 5


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://127.0.0.1/x", "http://127.0.0.1:1/x", "data:text/plain,hallo",
])
def test_opener_has_no_handler_for_other_schemes(yp, monkeypatch, url):
    forbid_network(monkeypatch)
    with pytest.raises(urllib.error.URLError):
        yp._IMAGE_OPENER.open(url, timeout=1)
    kinds = {type(h).__name__ for h in yp._IMAGE_OPENER.handlers}
    assert "HTTPSHandler" in kinds
    assert not kinds & {"HTTPHandler", "FTPHandler", "FileHandler", "DataHandler", "HTTPRedirectHandler"}


def _redirect_response(req, location):
    headers = Message()
    headers["Location"] = location
    return urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)


@pytest.mark.parametrize("location", [
    "http://127.0.0.1:8080/admin?delete=1", "ftp://127.0.0.1/x", "https://127.0.0.1/x", "file:///etc/passwd",
])
def test_real_opener_does_not_follow_forbidden_redirect(yp, qapp, monkeypatch, location):
    """Der echte Opener: nur die https-Transportschicht ist ersetzt (kein Socket)."""
    forbid_network(monkeypatch)
    requested = []

    def fake_https_open(self, req):
        requested.append(req.full_url)
        resp = _redirect_response(req, location)
        resp.msg = "Found"
        return resp

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
    assert yp._fetch_image_bytes(GOOD_URL) is None
    assert requested == [GOOD_URL]  # das Weiterleitungsziel wurde nie angefragt


def test_real_opener_follows_allowed_redirect(yp, qapp, monkeypatch, png):
    forbid_network(monkeypatch)
    requested = []
    final = "https://yt3.ggpht.com/bild"

    def fake_https_open(self, req):
        requested.append(req.full_url)
        if req.full_url == final:
            resp = urllib.response.addinfourl(io.BytesIO(png), Message(), req.full_url, 200)
            resp.msg = "OK"
            return resp
        resp = _redirect_response(req, final)
        resp.msg = "Found"
        return resp

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
    assert yp._fetch_image_bytes(GOOD_URL) == png
    assert requested == [GOOD_URL, final]


def test_real_opener_limits_redirect_chain(yp, qapp, monkeypatch):
    forbid_network(monkeypatch)
    requested = []

    def fake_https_open(self, req):
        requested.append(req.full_url)
        resp = _redirect_response(req, f"https://i.ytimg.com/hop{len(requested)}")
        resp.msg = "Found"
        return resp

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_https_open)
    assert yp._fetch_image_bytes(GOOD_URL) is None
    assert len(requested) <= yp.IMAGE_MAX_REDIRECTS + 1


# ---------------------------------------------------------------------------
# 3. Audio-Download: Livestreams, Dauer, Größe
# ---------------------------------------------------------------------------
class FakeYDL:
    """Steuerbare yt_dlp.YoutubeDL-Attrappe, die Filter und Hooks wie das Original aufruft."""
    info = {}
    statuses = ()
    write_final = True
    params_seen = []

    def __init__(self, params=None):
        self.params = params or {}
        type(self).params_seen.append(self.params)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def download(self, urls):
        # Wie yt-dlp: ein vom Filter abgelehnter Titel endet ohne Ausnahme und ohne Datei
        if self.params["match_filter"](dict(type(self).info), incomplete=False) is not None:
            return 0
        target = self.params["outtmpl"].replace("%(ext)s", "webm")
        with open(target + ".part", "wb") as fh:
            fh.write(b"\0" * 2048)
        for status in type(self).statuses:
            for hook in self.params.get("progress_hooks", []):
                hook(dict(status))
        if type(self).write_final:
            os.replace(target + ".part", target)
        return 0

    def extract_info(self, url, download=True):
        # Nur die Abfrage der Stream-Adresse eines Livestreams (nie ein Download)
        assert download is False
        return dict(type(self).info)


@pytest.fixture
def ydl(yp, monkeypatch, audio_dir):
    FakeYDL.info = {"id": VID, "duration": 200, "is_live": False, "live_status": "not_live"}
    FakeYDL.statuses = ({"status": "downloading", "downloaded_bytes": 1024, "total_bytes": 2048},)
    FakeYDL.write_final = True
    FakeYDL.params_seen = []
    monkeypatch.setattr(yp.yt_dlp, "YoutubeDL", FakeYDL)
    return FakeYDL


def test_download_options_carry_all_guards(yp, ydl, audio_dir):
    path = yp.download_audio_to_cache(VID)
    assert path == str(audio_dir / f"{VID}.webm")
    opts = ydl.params_seen[0]
    assert opts["max_filesize"] == yp.AUDIO_MAX_FILE_BYTES == 500 * 1024 * 1024
    assert callable(opts["match_filter"]) and opts["progress_hooks"]
    assert opts["noplaylist"] is True
    assert yp.AUDIO_MAX_DURATION_SECONDS == 4 * 3600


@pytest.mark.parametrize("info,fragment", [
    ({"is_live": True}, "Livestreams"),
    ({"live_status": "is_live"}, "Livestreams"),
    ({"live_status": "is_upcoming"}, "noch nicht begonnen"),
    ({"duration": 4 * 3600 + 1}, "zu lang"),
    ({"duration": 86400.0, "live_status": "was_live"}, "zu lang"),
])
def test_reject_reasons(yp, info, fragment):
    assert fragment in yp.audio_reject_reason(info)


@pytest.mark.parametrize("info", [
    {}, {"duration": 215}, {"duration": 4 * 3600}, {"duration": None, "is_live": False},
    {"live_status": "was_live", "duration": 3600}, {"live_status": "not_live", "is_live": None},
    {"duration": "unbekannt"}, None,
])
def test_normal_tracks_are_not_rejected(yp, info):
    assert yp.audio_reject_reason(info) is None


@pytest.mark.parametrize("info,fragment", [
    ({"is_live": True, "live_status": "is_live"}, "Livestreams können nicht abgespielt werden"),
    ({"duration": 11 * 3600}, "zu lang"),
])
def test_rejected_track_raises_clear_error_and_leaves_no_file(yp, ydl, audio_dir, info, fragment):
    ydl.info = info
    with pytest.raises(yp.DownloadRejected) as exc:
        yp.download_audio_to_cache(VID)
    assert fragment in str(exc.value)
    assert list(audio_dir.iterdir()) == []
    assert not yp.is_download_in_flight(VID)


@pytest.mark.parametrize("status", [
    {"status": "downloading", "downloaded_bytes": 500 * 1024 * 1024 + 1},                # Größe unbekannt (HLS)
    {"status": "downloading", "downloaded_bytes": 10, "total_bytes": 3 * 1024 ** 3},     # Größe angekündigt
])
def test_oversized_download_is_aborted_and_partial_file_removed(yp, ydl, audio_dir, status):
    ydl.statuses = ({"status": "downloading", "downloaded_bytes": 4096}, status)
    with pytest.raises(yp.DownloadRejected) as exc:
        yp.download_audio_to_cache(VID)
    assert "zu groß" in str(exc.value)
    assert list(audio_dir.iterdir()) == []
    assert not yp.is_download_in_flight(VID)


def test_size_cap_does_not_touch_other_tracks(yp, ydl, audio_dir):
    other = audio_dir / f"{VID2}.webm"
    other.write_bytes(b"\0" * 10)
    ydl.statuses = ({"status": "downloading", "downloaded_bytes": yp.AUDIO_MAX_FILE_BYTES + 1},)
    with pytest.raises(yp.DownloadRejected):
        yp.download_audio_to_cache(VID)
    assert [p.name for p in audio_dir.iterdir()] == [other.name]


def test_finished_file_over_cap_is_removed(yp, ydl, audio_dir, monkeypatch):
    monkeypatch.setattr(yp, "AUDIO_MAX_FILE_BYTES", 1000)
    ydl.statuses = ()  # Downloader ohne Fortschrittsmeldungen
    with pytest.raises(yp.DownloadRejected):
        yp.download_audio_to_cache(VID)
    assert list(audio_dir.iterdir()) == []


def test_cancel_still_wins_over_size_check(yp, ydl, audio_dir):
    ydl.statuses = ({"status": "downloading", "downloaded_bytes": yp.AUDIO_MAX_FILE_BYTES + 1},)
    with pytest.raises(yp.DownloadCancelled):
        yp.download_audio_to_cache(VID, is_cancelled=_CancelOnHook())


class _CancelOnHook:
    """Erst im Fortschritts-Hook 'abgebrochen' melden (vorherige Abfragen: nein)."""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.calls > 1


LIVE_URL = ("https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/ip/203.0.113.7"
            f"/id/{VID}.1/itag/234/sig/SECRETSIG/playlist/index.m3u8")
LIVE_INFO = {"id": VID, "is_live": True, "live_status": "is_live", "protocol": "m3u8_native",
             "format_id": "234", "url": LIVE_URL}


def _run_worker(yp, track, live_only=False):
    worker = yp.AudioDownloadWorker(track, live_only=live_only)
    got = {"error": [], "ready": [], "live": []}
    worker.error.connect(got["error"].append)
    worker.ready.connect(lambda *a: got["ready"].append(a))
    worker.live.connect(lambda *a: got["live"].append(a))
    worker.run()
    return worker, got


def test_livestream_is_streamed_not_downloaded(yp, qapp, ydl, audio_dir):
    """Ein laufender Livestream wird nie heruntergeladen: der Worker liefert die HLS-Adresse."""
    ydl.info = dict(LIVE_INFO)
    _, got = _run_worker(yp, {"id": VID, "title": "Radio"})
    assert got["error"] == [] and got["ready"] == []
    assert got["live"] == [({"id": VID, "title": "Radio"}, LIVE_URL)]
    assert list(audio_dir.iterdir()) == []
    assert not yp.is_download_in_flight(VID)
    # Nur die Audiospur, und auch hier nur der YouTube-Extraktor
    opts = ydl.params_seen[-1]
    assert opts["format"].startswith("bestaudio") and opts["allowed_extractors"] == ["youtube"]


def test_download_of_livestream_raises_live_stream_found(yp, ydl, audio_dir):
    ydl.info = {"is_live": True}
    with pytest.raises(yp.LiveStreamFound):
        yp.download_audio_to_cache(VID)
    assert issubclass(yp.LiveStreamFound, yp.DownloadRejected)
    assert list(audio_dir.iterdir()) == []


@pytest.mark.parametrize("url", [
    LIVE_URL,
    "https://rr3---sn-abc.googlevideo.com/videoplayback/index.m3u8",
    "https://manifest.googlevideo.com:443/x.m3u8",
])
def test_allowed_live_stream_urls(yp, url):
    assert yp.is_allowed_live_stream_url(url)


@pytest.mark.parametrize("url", [
    "http://manifest.googlevideo.com/x.m3u8",            # kein TLS
    "https://googlevideo.com/x.m3u8",                    # nur die nackte Domain
    "https://.googlevideo.com/x.m3u8",
    "https://evil.com/.googlevideo.com/x.m3u8",
    "https://manifest.googlevideo.com.evil.com/x.m3u8",
    "https://evilgooglevideo.com/x.m3u8",
    "https://user@manifest.googlevideo.com/x.m3u8",
    "https://manifest.googlevideo.com:8443/x.m3u8",
    "file:///etc/passwd",
    "https://manifest.googlevideo.com/x y.m3u8",
    "", None, 42, "https://manifest.googlevideo.com/" + "a" * 9000,
])
def test_rejected_live_stream_urls(yp, url):
    assert not yp.is_allowed_live_stream_url(url)


@pytest.mark.parametrize("change", [
    {"url": "https://evil.example/index.m3u8"},
    {"protocol": "https"},
    {"url": None},
])
def test_unsafe_live_stream_is_rejected(yp, qapp, ydl, audio_dir, change):
    ydl.info = dict(LIVE_INFO, **change)
    worker, got = _run_worker(yp, {"id": VID})
    assert got["live"] == [] and got["error"] == ["Livestream-Adresse wird nicht akzeptiert"]
    assert worker.error_transient is False


def test_reconnect_to_an_ended_livestream_does_not_load_the_recording(yp, qapp, ydl, audio_dir):
    ydl.info = {"id": VID, "duration": 3600, "is_live": False, "live_status": "was_live"}
    worker, got = _run_worker(yp, {"id": VID}, live_only=True)
    assert got["error"] == ["Livestream ist beendet"] and got["live"] == [] and got["ready"] == []
    assert worker.error_transient is False
    assert list(audio_dir.iterdir()) == []


def test_live_stream_url_is_never_logged(yp, qapp, ydl, audio_dir, caplog):
    """Die Adresse enthält IP-Adresse und Signatur des Nutzers."""
    ydl.info = dict(LIVE_INFO)
    with caplog.at_level(logging.DEBUG, logger="yplayer"):
        _run_worker(yp, {"id": VID})
    assert caplog.records
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRETSIG" not in text and "203.0.113.7" not in text and "googlevideo" not in text


def test_prefetch_of_livestream_is_silent_and_leaves_nothing(yp, ydl, audio_dir):
    ydl.info = {"live_status": "is_live"}
    yp.PrefetchWorker(VID).run()
    assert list(audio_dir.iterdir()) == []
    assert not yp.is_download_in_flight(VID)


def test_real_ytdlp_skips_rejected_entry_without_raising(yp, ydl, audio_dir, monkeypatch):
    """Belegt die Annahme über yt-dlp: Filter-Ablehnung = keine Ausnahme, keine Datei, kein Download."""
    forbid_network(monkeypatch)
    yp.download_audio_to_cache(VID)
    opts = dict(ydl.params_seen[0])
    (audio_dir / f"{VID}.webm").unlink()

    info = {
        "id": VID, "title": "24/7 Radio", "extractor": "youtube", "extractor_key": "Youtube",
        "webpage_url": f"https://www.youtube.com/watch?v={VID}", "is_live": True, "live_status": "is_live",
        "formats": [{"url": "http://127.0.0.1:1/a.m4a", "format_id": "140", "ext": "m4a",
                     "acodec": "mp4a.40.2", "vcodec": "none"}],
    }
    with REAL_YOUTUBE_DL(opts) as real:
        real.process_ie_result(info, download=True)
    assert list(audio_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 4. IDs
# ---------------------------------------------------------------------------
def test_single_video_id_validator(yp):
    assert yp._VIDEO_ID_RE is yp.TRACK_ID_RE
    assert yp.is_valid_track_id(VID)
    for bad in ("a/b", "../../etc/pw", VID + "x", VID[:-1], VID + "\n", "dQw4w9WgXc?", "", None, 5):
        assert not yp.is_valid_track_id(bad)


@pytest.mark.parametrize("video_id", [
    "a/b", "../../../etc", "v1", VID + "/../x", VID + "?x=1", "dQw4w9WgXc#", "a" * 12, "ä" * 11, 5, None, "", "   ",
])
def test_clean_ytm_track_rejects_invalid_ids(yp, video_id):
    assert yp._clean_ytm_track({"videoId": video_id, "title": "x"}) is None


def test_clean_ytm_track_keeps_valid_ids(yp):
    assert yp._clean_ytm_track({"videoId": VID, "title": "x"})["videoId"] == VID
    assert yp._clean_ytm_track({"videoId": f"  {VID} ", "title": "x"})["videoId"] == VID
    tracks = yp._clean_ytm_tracks([{"videoId": "a/b"}, {"videoId": VID}, {"videoId": "a_b"}])
    assert [t["videoId"] for t in tracks] == [VID]


def test_cache_file_stem_is_collision_free(yp):
    ids = ["a/b", "a_b", "a.b", "a\\b", "a b", "A_B", "a__b", "PL/x", "PL_x", "PL.x", "ä", "ö", "", "_"]
    stems = [yp._cache_file_stem(i) for i in ids]
    assert len(set(stems)) == len(ids)
    for stem in stems:
        assert yp.re.fullmatch(r"[A-Za-z0-9_-]*", stem) and len(stem) < 200
    # Saubere IDs (Video-, Playlist-, Album-IDs) behalten ihren Namen -> bestehender Cache bleibt gültig
    for clean in (VID, "PLabc-DEF_123", "MPREb_abcdef", "VLPLxyz", "LM"):
        assert yp._cache_file_stem(clean) == clean
    assert yp._cache_file_stem("a/b") == yp._cache_file_stem("a/b")
    assert yp._cache_file_stem("x" * 121) != yp._cache_file_stem("x" * 122)


def test_distinct_ids_get_distinct_thumbnail_files(yp, qapp, thumbs, opener, png):
    other = encoded_image(6, 6)
    opener.response = FakeResponse(png)
    yp.ThumbnailLoader(GOOD_URL, "PL/x", lambda *a: None).run()
    opener.response = FakeResponse(other)
    got = []
    yp.ThumbnailLoader(GOOD_URL, "PL_x", lambda tid, data: got.append(data)).run()
    assert got == [other]  # nicht das zuvor für "PL/x" gecachte Bild
    assert len(list(thumbs.iterdir())) == 2


# ---------------------------------------------------------------------------
# 5. Tröpfelnde Server & getrennter Thumbnail-Pool
# ---------------------------------------------------------------------------
def test_slow_drip_is_cut_off_by_total_deadline(yp, qapp, opener, png, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(yp.time, "monotonic", lambda: clock[0])

    def tick():
        clock[0] += 3.0  # jeder Lesevorgang "dauert" 3 Sekunden

    resp = FakeResponse(png * 50, drip=1, on_read=tick)
    opener.response = resp
    assert yp._fetch_image_bytes(GOOD_URL) is None
    assert resp.reads <= yp.IMAGE_FETCH_DEADLINE / 3 + 2
    assert resp.closed
    assert yp.IMAGE_FETCH_DEADLINE <= 30


def test_chunked_delivery_within_deadline_still_works(yp, qapp, opener, png):
    resp = FakeResponse(png, drip=7)
    opener.response = resp
    assert yp._fetch_image_bytes(GOOD_URL) == png
    assert resp.reads > 2


def test_read_is_bounded_per_call_and_in_total(yp, qapp, opener, png, monkeypatch):
    sizes = []

    class Recording(FakeResponse):
        def read1(self, amt=-1):
            sizes.append(amt)
            return super().read1(amt)

    opener.response = Recording(b"\0" * 300_000)
    assert yp._fetch_image_bytes(GOOD_URL, max_bytes=200_000) is None
    assert max(sizes) <= yp.IMAGE_READ_CHUNK == 64 * 1024
    assert sum(sizes) <= 200_001


def test_fetch_prefers_non_blocking_read1(yp, qapp, opener, png):
    class OnlyRead1(FakeResponse):
        def read(self, amt=None):
            raise AssertionError("read() blockiert bis zur vollen Blockgröße")

    opener.response = OnlyRead1(png)
    assert yp._fetch_image_bytes(GOOD_URL) == png


def test_thumbnails_use_their_own_bounded_pool(yp, qapp, window, monkeypatch):
    assert window.thumb_pool is not window.thread_pool
    assert 1 <= window.thumb_pool.maxThreadCount() <= 8
    general, thumbs_started = [], []
    monkeypatch.setattr(window.thread_pool, "start", lambda task, *a: general.append(task), raising=False)
    monkeypatch.setattr(window.thumb_pool, "start", lambda task, *a: thumbs_started.append(task), raising=False)
    track = {"id": VID, "title": "t", "thumbnail": GOOD_URL}
    window.request_thumbnail(track, yp.TrackRowWidget(track))
    assert general == [] and len(thumbs_started) == 1
    assert isinstance(thumbs_started[0], yp.ThumbnailLoader)


def test_stalled_thumbnails_do_not_block_general_pool(yp, qapp, window, monkeypatch):
    from PyQt6.QtCore import QRunnable

    gate = threading.Event()
    monkeypatch.setattr(yp, "_fetch_image_bytes", lambda *a, **k: gate.wait(10) and None)
    monkeypatch.setattr(yp, "_read_cached_image", lambda path: None)
    try:
        for i in range(window.thumb_pool.maxThreadCount() * 3):
            track = {"id": f"stall{i:06d}", "title": "t", "thumbnail": GOOD_URL}
            window.request_thumbnail(track, yp.TrackRowWidget(track))

        done = threading.Event()

        class Probe(QRunnable):
            def run(self):
                done.set()

        window.thread_pool.start(Probe())
        assert done.wait(5), "allgemeiner Pool ist durch Thumbnails blockiert"
    finally:
        gate.set()
        assert window.thumb_pool.waitForDone(5000)


def test_close_clears_and_waits_for_thumbnail_pool(yp, qapp, monkeypatch):
    win = yp.YPlayerWindow()
    calls = []
    real_clear, real_wait = win.thumb_pool.clear, win.thumb_pool.waitForDone
    monkeypatch.setattr(win.thumb_pool, "clear", lambda: (calls.append("clear"), real_clear())[1], raising=False)
    monkeypatch.setattr(win.thumb_pool, "waitForDone",
                        lambda ms=-1: (calls.append("wait"), real_wait(ms))[1], raising=False)
    win.close()
    assert calls == ["clear", "wait"]


def test_close_keeps_hanging_thumbnail_pool_alive(yp, qapp, monkeypatch):
    win = yp.YPlayerWindow()
    monkeypatch.setattr(win.thumb_pool, "waitForDone", lambda ms=-1: False, raising=False)
    pool = win.thumb_pool
    try:
        win.close()
        assert pool in yp._ORPHANED_THREADS
    finally:
        yp._ORPHANED_THREADS.discard(pool)


# ---------------------------------------------------------------------------
# 6. Gespeicherte Daten
# ---------------------------------------------------------------------------
@pytest.fixture
def account_file(yp):
    yp.GOOGLE_ACCOUNT_FILE.unlink(missing_ok=True)
    yield yp.GOOGLE_ACCOUNT_FILE
    for p in yp.DATA_DIR.glob("google_account.json*"):
        p.unlink()


@pytest.mark.parametrize("content", ['["liste"]', '"text"', "42", "null", "{kaputt"])
def test_non_dict_account_file_is_tolerated(yp, qapp, account_file, content):
    account_file.write_text(content, encoding="utf-8")
    win = yp.YPlayerWindow()
    try:
        assert win.google_account_info is None
        win.yt_instance = object()
        win.update_google_status_ui()
        assert win.lbl_google_username.text() == "Google-Konto"
        assert win.get_google_avatar_pixmap() is None
    finally:
        win.yt_instance = None
        win.close()


def test_avatar_path_outside_cache_is_dropped_on_load(yp, qapp, account_file, tmp_path, png):
    foreign = tmp_path / "google_avatar_fremd.png"
    foreign.write_bytes(png)
    account_file.write_text(json.dumps({"accountName": "Max", "avatar_path": str(foreign)}), encoding="utf-8")
    win = yp.YPlayerWindow()
    try:
        assert win.google_account_info == {"accountName": "Max"}
    finally:
        win.close()


def test_avatar_path_rules(yp, thumbs, tmp_path, png):
    inside = thumbs / "google_avatar_max.png"
    inside.write_bytes(png)
    assert yp._safe_google_avatar_path(str(inside)) == inside
    assert yp._safe_google_avatar_path(str(thumbs / "sub" / ".." / "google_avatar_max.png")) is not None

    secret = tmp_path / "google_avatar_geheim.png"
    secret.write_bytes(png)
    link = thumbs / "google_avatar_link.png"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        link = None
    bad = [str(secret), str(thumbs / ".." / "google_avatar_geheim.png"), str(thumbs / f"{VID}.jpg"),
           str(thumbs), "/etc/passwd", "google_avatar_x.png", "", None, 5, ["x"], str(inside) + "\x00"]
    if link is not None:
        bad.append(str(link))
    for value in bad:
        assert yp._safe_google_avatar_path(value) is None, value


def test_window_ignores_avatar_outside_cache(yp, qapp, window, thumbs, tmp_path, png):
    foreign = tmp_path / "google_avatar_fremd.png"
    foreign.write_bytes(png)
    window.google_account_info = {"avatar_path": str(foreign)}
    assert window.get_google_avatar_pixmap() is None
    assert foreign.exists()
    sanitize = yp.YPlayerWindow._sanitize_google_account
    assert sanitize({"accountName": "A", "avatar_path": str(foreign)}) == {"accountName": "A"}
    assert sanitize({"accountName": "A", "avatar_path": 7}) == {"accountName": "A"}
    inside = thumbs / "google_avatar_ok.png"
    inside.write_bytes(png)
    assert sanitize({"avatar_path": str(inside)}) == {"avatar_path": str(inside)}
    assert sanitize([1]) is None and sanitize(None) is None


def test_logout_removes_every_copy_of_the_session(yp, qapp, window, thumbs, png, monkeypatch):
    monkeypatch.setattr(yp, "message_question", lambda *a, **k: yp.QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(yp, "message_information", lambda *a, **k: yp.QMessageBox.StandardButton.Ok)
    data = yp.DATA_DIR
    doomed = [
        yp.SESSION_FILE,
        data / "google_session.json.corrupt",
        data / "google_session.json.abc123.tmp",
        data / "google_session.json.bak",
        yp.GOOGLE_ACCOUNT_FILE,
        data / "google_account.json.corrupt",
        thumbs / "google_avatar_alt.png",
        thumbs / "google_avatar_neu.png",
    ]
    kept = [data / "favorites.json", data / "google_sessionXjson", data / "discord_session.json",
            thumbs / "discord_avatar_1.png", thumbs / f"{VID}.jpg"]
    try:
        for path in doomed + kept:
            path.write_bytes(png if path.suffix in (".png", ".jpg") else b'{"cookie": "geheim"}')
        window.yt_instance = object()
        window.google_account_info = {"accountName": "Max", "avatar_path": str(thumbs / "google_avatar_neu.png")}

        window.handle_google_auth()

        assert window.yt_instance is None and window.google_account_info is None
        assert [p.name for p in doomed if p.exists()] == []
        assert [p.name for p in kept if not p.exists()] == []
    finally:
        for path in doomed + kept:
            if path.parent == data:
                path.unlink(missing_ok=True)


def test_session_expiry_also_removes_copies(yp, qapp, window, monkeypatch):
    monkeypatch.setattr(yp, "message_warning", lambda *a, **k: yp.QMessageBox.StandardButton.Ok)
    corrupt = yp.DATA_DIR / "google_session.json.corrupt"
    try:
        corrupt.write_text("cookie", encoding="utf-8")
        window.yt_instance = object()
        window._suspend_google_session()
        assert corrupt.exists()                     # ein Verdacht löscht nichts
        window._on_google_session_checked(True)     # die Gegenprobe bestätigt das 401
        assert not corrupt.exists()
    finally:
        corrupt.unlink(missing_ok=True)


def test_cached_image_size_is_checked_before_reading(yp, qapp, thumbs, png, monkeypatch):
    path = thumbs / f"{VID}.jpg"
    path.write_bytes(png + b"\0" * 100)
    monkeypatch.setattr(yp, "IMAGE_MAX_BYTES", len(png) + 50)

    def no_read(self):
        raise AssertionError("zu große Datei darf nicht gelesen werden")

    monkeypatch.setattr(yp.Path, "read_bytes", no_read)
    assert yp._read_cached_image(path) is None
    assert not path.exists()


def test_cached_image_still_read_when_small_enough(yp, qapp, thumbs, png):
    path = thumbs / f"{VID}.jpg"
    path.write_bytes(png)
    assert yp._read_cached_image(path) == png
    assert yp._read_cached_image(thumbs / "fehlt.jpg") is None


def _aged(path, size, age):
    path.write_bytes(b"\0" * size)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_thumb_cache_prunes_oldest_first_and_keeps_avatars(yp, thumbs):
    old = _aged(thumbs / "alt.jpg", 400, 5000)
    mid = _aged(thumbs / "mittel.jpg", 400, 3000)
    new = _aged(thumbs / "neu.jpg", 400, 10)
    g_avatar = _aged(thumbs / "google_avatar_max.png", 400, 90000)
    d_avatar = _aged(thumbs / "discord_avatar_1.png", 400, 90000)
    (thumbs / "unterordner").mkdir()

    removed = yp.prune_thumb_cache(max_bytes=1300)
    assert sorted(os.path.basename(p) for p in removed) == ["alt.jpg", "mittel.jpg"]
    assert not old.exists() and not mid.exists()
    assert new.exists() and g_avatar.exists() and d_avatar.exists()
    assert yp.prune_thumb_cache(max_bytes=10 ** 9) == []
    assert yp.prune_thumb_cache(max_bytes=0) == []


def test_thumb_cache_has_sane_default_limit(yp, thumbs):
    assert 20 * 1024 * 1024 <= yp.THUMB_CACHE_MAX_BYTES <= 1024 ** 3
    _aged(thumbs / "a.jpg", 100, 50)
    assert yp.prune_thumb_cache() == []


def test_audio_prune_behaviour_is_unchanged(yp, audio_dir, monkeypatch):
    old = _aged(audio_dir / f"{VID}.webm", 500, 5000)
    protected = _aged(audio_dir / f"{VID2}.webm", 500, 9000)
    removed = yp.prune_audio_cache(max_bytes=600, protected_ids=[VID2])
    assert removed == [str(old)] and protected.exists()
    assert yp.prune_audio_cache(max_bytes=0) == []


def test_used_thumbnail_counts_as_fresh(yp, qapp, thumbs, opener, png):
    path = yp.thumb_cache_path("track", VID, GOOD_URL)
    path.write_bytes(png)
    stamp = time.time() - 3 * 86400
    os.utime(path, (stamp, stamp))
    got = []
    yp.ThumbnailLoader(GOOD_URL, VID, lambda tid, data: got.append(data)).run()
    assert got == [png] and opener.calls == []
    assert time.time() - path.stat().st_mtime < 3600


def test_thumb_prune_runs_off_ui_thread_and_is_rate_limited(yp, qapp, window, monkeypatch):
    started = []
    monkeypatch.setattr(window.thread_pool, "start", lambda task, *a: started.append(task), raising=False)
    window.start_cache_prune()
    window.start_cache_prune()
    kinds = [type(t).__name__ for t in started]
    assert kinds.count("ThumbCachePruneWorker") == 1
    assert kinds.count("CachePruneWorker") == 2

    window._thumb_prune_at -= yp.THUMB_PRUNE_INTERVAL + 1
    window.start_cache_prune()
    assert [type(t).__name__ for t in started].count("ThumbCachePruneWorker") == 2

    # Auch bei abgeschalteter Audio-Begrenzung wird der Thumbnail-Cache gepflegt
    started.clear()
    window._thumb_prune_at = None
    window.settings["audio_cache_max_mb"] = 0
    window.start_cache_prune()
    assert [type(t).__name__ for t in started] == ["ThumbCachePruneWorker"]


def test_thumb_prune_worker_never_raises(yp, thumbs, monkeypatch):
    victim = _aged(thumbs / "alt.jpg", 100, 500)
    monkeypatch.setattr(yp, "THUMB_CACHE_MAX_BYTES", 10)
    yp.ThumbCachePruneWorker().run()
    assert not victim.exists()
    monkeypatch.setattr(yp, "prune_thumb_cache", lambda *a: 1 / 0)
    yp.ThumbCachePruneWorker().run()
