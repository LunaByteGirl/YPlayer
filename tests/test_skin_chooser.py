"""Design-Auswahl in der Oberfläche: Seite, Karten, Tastatur, Live-Wechsel.

Wie in test_skins.py laufen die Tests über die Registry (yp.SKINS) und nennen keine
einzelnen Skins: ein neu angemeldetes Design wird automatisch mitgeprüft.
"""
import datetime
import json
import types

import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtGui import QFont, QFontInfo, QImage, QKeyEvent, QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QScrollArea

from conftest import close_window


def make_track(n):
    return {"id": f"vid{n:08d}", "title": f"Titel {n}", "uploader": f"Interpret {n}", "duration": "3:00", "thumbnail": ""}


def pump(qapp, rounds=25):
    for _ in range(rounds):
        qapp.processEvents()


@pytest.fixture(autouse=True)
def clean_state(yp):
    """Jeder Test startet ohne gespeicherte Dateien und endet im Standard-Skin (THEME ist modulweit)."""
    files = [yp.FAVORITES_FILE, yp.HISTORY_FILE, yp.SETTINGS_FILE, yp.GOOGLE_ACCOUNT_FILE, yp.DISCORD_SESSION_FILE]
    for f in files:
        f.unlink(missing_ok=True)
    registered = dict(yp.SKINS)
    yield
    yp.SKINS.clear()
    yp.SKINS.update(registered)
    yp.THEME.set(yp.DEFAULT_SKIN)
    for f in files:
        f.unlink(missing_ok=True)


@pytest.fixture
def shown(yp, qapp, window, monkeypatch):
    """Sichtbares Fenster in Mindestgröße auf der Design-Seite, ohne Thumbnail-Abrufe."""
    monkeypatch.setattr(window.thumb_pool, "start", lambda task, *a: None, raising=False)
    window.resize(960, 640)
    window.show()
    window.switch_view(yp.PAGE_DESIGN)
    pump(qapp)
    return window


def other_skin(yp, **wanted):
    """Ein Skin außer dem aktiven, optional mit bestimmten Eigenschaften (dark=True/False)."""
    for skin_id in yp.SKINS:
        if skin_id == yp.THEME.skin_id:
            continue
        if "dark" in wanted and yp.skin_is_dark(skin_id) != wanted["dark"]:
            continue
        return skin_id
    raise AssertionError("kein passender Skin angemeldet")


# -----------------------------------------------------------------------------
# Seite, Navigation, Karten aus der Registry
# -----------------------------------------------------------------------------
def test_design_page_is_last_and_reachable_from_sidebar(yp, window):
    stack = window.content_stack
    assert yp.PAGE_DESIGN == stack.count() - 1 and yp.PAGE_DESIGN > yp.PAGE_DISCORD_LOGIN
    assert stack.widget(yp.PAGE_DESIGN) is window.view_design
    btn = window.btn_nav_design
    assert window.nav_buttons[yp.PAGE_DESIGN] is btn
    assert btn.text().strip() == "Design" and not btn.icon().isNull()
    assert btn.styleSheet() == ""
    window.switch_view(yp.PAGE_QUEUE)
    btn.click()
    assert stack.currentIndex() == yp.PAGE_DESIGN
    assert bool(btn.property("active")) and not bool(window.btn_nav_queue.property("active"))


def test_cards_come_from_the_registry(yp, qapp, window):
    assert list(window.skin_cards) == list(yp.SKINS)
    assert [card.skin_id for card in window.skin_grid.cards] == list(yp.SKINS)
    for skin_id, card in window.skin_cards.items():
        skin = yp.SKINS[skin_id]
        assert card.name_lbl.text() == skin["name"]
        assert card.desc_lbl.text() == skin["description"]
        assert card.name_lbl.textFormat() == Qt.TextFormat.PlainText
        assert card.desc_lbl.textFormat() == Qt.TextFormat.PlainText
        assert card.dark == (yp.relative_luminance(skin["colors"]["bg"]) <= 0.5)
        assert card.mode_badge.label == ("DUNKEL" if card.dark else "HELL")
        assert card.focusPolicy() == Qt.FocusPolicy.StrongFocus
        assert card.accessibleName() == f"Design {skin['name']}"

    # Ein neu angemeldetes Design erscheint von selbst - mit Fremdtext als reinem Text
    colors = dict(yp.SKINS[yp.DEFAULT_SKIN]["colors"])
    yp.register_skin("t_neu", "<b>Neu</b>", "Frisch <i>angemeldet</i>", colors=colors, radius=3)
    window.switch_view(yp.PAGE_DESIGN)
    assert list(window.skin_cards) == list(yp.SKINS) and "t_neu" in window.skin_cards
    assert window.skin_cards["t_neu"].name_lbl.text() == "<b>Neu</b>"
    assert f"· {len(yp.SKINS)}" in window.lbl_design_count.text()
    assert window.select_skin("gibt-es-nicht") is None and yp.THEME.skin_id == yp.DEFAULT_SKIN


def test_exactly_the_active_skin_is_marked(yp, qapp, shown):
    def marked():
        return [s for s, card in shown.skin_cards.items() if card.is_active()]

    assert marked() == [yp.DEFAULT_SKIN]
    assert shown.lbl_design_name.text() == yp.SKINS[yp.DEFAULT_SKIN]["name"]
    for skin_id in list(yp.SKINS)[:6] + [yp.DEFAULT_SKIN]:
        shown.select_skin(skin_id)
        assert marked() == [skin_id]
        assert [s for s, c in shown.skin_cards.items() if c.property("active")] == [skin_id]
        assert shown.lbl_design_name.text() == yp.SKINS[skin_id]["name"]
        assert shown.lbl_design_desc.text() == yp.SKINS[skin_id]["description"]
    # Auch ein Wechsel am Auswahl-Weg vorbei (set_skin) zieht die Markierung nach
    target = other_skin(yp)
    shown.set_skin(target, persist=False)
    assert marked() == [target]


# -----------------------------------------------------------------------------
# Auswählen: sofort, gespeichert, ohne Nebenwirkungen
# -----------------------------------------------------------------------------
def test_clicking_a_card_applies_and_persists_without_side_effects(yp, qapp, shown):
    window = shown
    tracks = [make_track(i) for i in range(5)]
    window.queue = list(tracks)
    window.current_index = 3
    window.is_shuffle = True
    window.repeat_mode = "all"
    window._set_play_icon(True)             # es "läuft" etwas
    source_before = window.player.source()
    target = list(yp.SKINS)[-1]
    card = window.skin_cards[target]
    window.view_design.ensureWidgetVisible(card, 0, 10)
    pump(qapp)
    scroll_before = window.view_design.verticalScrollBar().value()
    assert scroll_before > 0
    play_icon_before = window.btn_play_pause.icon().cacheKey()

    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    pump(qapp)

    assert yp.THEME.skin_id == target and window.settings["skin"] == target
    assert window.styleSheet() == yp.build_stylesheet(target)
    assert json.loads(yp.SETTINGS_FILE.read_text(encoding="utf-8"))["skin"] == target
    assert window.content_stack.currentIndex() == yp.PAGE_DESIGN
    assert window.view_design.verticalScrollBar().value() == scroll_before
    assert window.queue == tracks and window.current_index == 3
    assert window.is_shuffle is True and window.repeat_mode == "all"
    assert window.player.source() == source_before
    # Das Symbol wird neu eingefärbt, bleibt aber "Pause"
    assert window.btn_play_pause.icon().cacheKey() != play_icon_before
    assert window._play_icon_pause is True
    assert window.btn_play_pause.icon().cacheKey() == yp.IconFactory.pause("on_accent", 22).cacheKey()
    assert card.is_active()

    # Nochmal dieselbe Karte: nichts passiert, nichts wird neu geschrieben
    yp.SETTINGS_FILE.unlink()
    generation = yp.THEME.generation
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    assert yp.THEME.generation == generation and not yp.SETTINGS_FILE.exists()

    # "Neustart": ein neues Fenster übernimmt die Auswahl
    window.select_skin(other_skin(yp))
    chosen = yp.THEME.skin_id
    yp.THEME.set(yp.DEFAULT_SKIN)
    win2 = yp.YPlayerWindow()
    try:
        assert yp.THEME.skin_id == chosen and win2.skin_cards[chosen].is_active()
    finally:
        close_window(win2)


def test_scroll_positions_of_other_pages_survive_a_switch(yp, qapp, shown):
    window = shown
    window.search_results = [make_track(i) for i in range(40)]
    window.switch_view(yp.PAGE_SEARCH)
    window.populate_list(window.list_search, window.search_results)
    pump(qapp)
    bar = window.list_search.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    position = bar.value()
    assert position > 0
    for skin_id in list(yp.SKINS)[:5]:
        window.set_skin(skin_id, persist=False)
        pump(qapp, 5)
        assert bar.value() == position
        assert window.content_stack.currentIndex() == yp.PAGE_SEARCH


def test_failed_save_is_reported_once(yp, qapp, shown, monkeypatch):
    monkeypatch.setattr(yp, "save_json", lambda *a, **k: False)
    shown.select_skin(other_skin(yp))
    assert shown.lbl_stream_status.text() == "FEHLER: Design nicht gespeichert"
    assert yp.THEME.skin_id != yp.DEFAULT_SKIN      # angewendet wird trotzdem


# -----------------------------------------------------------------------------
# Tastatur
# -----------------------------------------------------------------------------
def key(qapp, widget, which, kind=QEvent.Type.KeyPress):
    event = QKeyEvent(kind, which, Qt.KeyboardModifier.NoModifier)
    qapp.sendEvent(widget, event)
    return event


def test_arrow_keys_move_between_cards_and_enter_or_space_selects(yp, qapp, shown):
    window = shown
    grid = window.skin_grid
    cards = grid.visible_cards()
    columns = grid.columns()
    assert columns >= 2 and len(cards) > columns

    def focused():
        return next((c for c in cards if c.hasFocus()), None)

    cards[0].setFocus(Qt.FocusReason.TabFocusReason)
    if focused() is not cards[0]:
        pytest.skip("Plattform vergibt keinen Tastaturfokus")
    assert cards[0].property("kbfocus") is True
    key(qapp, cards[0], Qt.Key.Key_Right)
    assert focused() is cards[1] and cards[1].property("kbfocus") is True
    assert not cards[0].property("kbfocus")
    key(qapp, cards[1], Qt.Key.Key_Down)
    assert focused() is cards[1 + columns]
    key(qapp, cards[1 + columns], Qt.Key.Key_Left)
    assert focused() is cards[columns]
    key(qapp, cards[columns], Qt.Key.Key_Left)          # am linken Rand bleibt der Fokus
    assert focused() is cards[columns]
    key(qapp, cards[columns], Qt.Key.Key_Up)
    assert focused() is cards[0]
    key(qapp, cards[0], Qt.Key.Key_Up)
    assert focused() is cards[0]

    # Pfeile blättern die Karte ins Bild
    for _ in range(len(cards)):
        key(qapp, focused(), Qt.Key.Key_Down)
    pump(qapp)
    last = focused()
    assert last in cards[-columns:] or last is cards[-1]
    top = last.mapTo(window.view_design.viewport(), QPoint(0, 0)).y()
    assert 0 <= top and top + last.height() <= window.view_design.viewport().height()

    # Leertaste und Enter wählen aus - die Fenster-Shortcuts (Pause, Spulen) greifen hier nicht
    assert key(qapp, last, Qt.Key.Key_Space, QEvent.Type.ShortcutOverride).isAccepted()
    assert key(qapp, last, Qt.Key.Key_Left, QEvent.Type.ShortcutOverride).isAccepted()
    assert not key(qapp, last, Qt.Key.Key_M, QEvent.Type.ShortcutOverride).isAccepted()
    key(qapp, last, Qt.Key.Key_Space)
    assert yp.THEME.skin_id == last.skin_id and last.hasFocus()
    key(qapp, cards[0], Qt.Key.Key_Return)
    assert yp.THEME.skin_id == cards[0].skin_id


def test_tab_order_follows_the_visible_cards(yp, qapp, shown):
    shown.set_design_filter("light")
    cards = shown.skin_grid.visible_cards()
    assert len(cards) >= 2
    cards[0].setFocus(Qt.FocusReason.TabFocusReason)
    if not cards[0].hasFocus():
        pytest.skip("Plattform vergibt keinen Tastaturfokus")
    QTest.keyClick(cards[0], Qt.Key.Key_Tab)
    assert cards[1].hasFocus() and cards[1].property("kbfocus") is True


def test_shortcut_d_opens_the_page_and_returns(yp, qapp, shown):
    window = shown
    by_key = {s.key().toString(): s for s in window.shortcuts}
    assert by_key["D"].autoRepeat() is False
    window.switch_view(yp.PAGE_QUEUE)
    window.activateWindow()
    window.list_queue.setFocus()
    pump(qapp)
    QTest.keyClick(window.list_queue, Qt.Key.Key_D)
    pump(qapp)
    if window.content_stack.currentIndex() != yp.PAGE_DESIGN:
        pytest.skip("Plattform liefert keine Shortcuts")
    active = window.skin_cards[yp.THEME.skin_id]
    assert active.hasFocus() and active.property("kbfocus") is True
    QTest.keyClick(active, Qt.Key.Key_D)
    pump(qapp)
    assert window.content_stack.currentIndex() == yp.PAGE_QUEUE
    # Im Suchfeld bleibt "d" ein Buchstabe
    window.switch_view(yp.PAGE_SEARCH)
    window.search_input.setFocus()
    pump(qapp)
    QTest.keyClicks(window.search_input, "david")
    assert window.search_input.text() == "david"
    assert window.content_stack.currentIndex() == yp.PAGE_SEARCH


# -----------------------------------------------------------------------------
# Filter und Raster
# -----------------------------------------------------------------------------
def test_filter_chips(yp, qapp, shown):
    window = shown
    chips = window.design_filter_buttons
    assert [chips[k].text() for k in ("all", "light", "dark")] == ["Alle", "Hell", "Dunkel"]
    light = [s for s in yp.SKINS if not yp.skin_is_dark(s)]
    dark = [s for s in yp.SKINS if yp.skin_is_dark(s)]
    assert light and dark

    chips["light"].click()
    pump(qapp)
    assert [c.skin_id for c in window.skin_grid.visible_cards()] == light
    assert all(window.skin_cards[s].isHidden() for s in dark)
    assert chips["light"].property("active") is True and not chips["all"].property("active")
    assert window.lbl_design_count.text() == f"HELLE DESIGNS · {len(light)}"

    chips["dark"].click()
    pump(qapp)
    assert [c.skin_id for c in window.skin_grid.visible_cards()] == dark
    # Der Filter ändert nichts am aktiven Skin; D zeigt die aktive Karte wieder, auch wenn sie ausgefiltert ist
    window.select_skin(light[0])
    assert window.skin_cards[light[0]].isHidden() and yp.THEME.skin_id == light[0]
    window.switch_view(yp.PAGE_HOME)
    window.toggle_design_view()
    assert not window.skin_cards[light[0]].isHidden()
    assert chips["all"].property("active") is True

    chips["all"].click()
    assert len(window.skin_grid.visible_cards()) == len(yp.SKINS)
    assert all(chip.styleSheet() == "" for chip in chips.values())


@pytest.mark.parametrize("size", [(960, 640), (1280, 800), (1700, 900)])
def test_grid_reflows_without_overlap_or_clipping(yp, qapp, shown, size):
    window = shown
    window.resize(*size)
    pump(qapp)
    grid = window.skin_grid
    cards = grid.visible_cards()
    columns = grid.columns()
    assert columns == grid.columns_for(grid.width())
    assert columns >= (2 if size[0] == 960 else 3)
    rects = [card.geometry() for card in cards]
    for i, rect in enumerate(rects):
        assert grid.rect().contains(rect), (i, rect, grid.rect())
        assert rect.width() >= grid.MIN_CARD_WIDTH
        assert rect.height() == yp.SkinCard.height_for_width(rect.width())
        assert not any(rect.intersects(other) for other in rects[i + 1:])
    assert len({r.width() for r in rects}) == 1 and len({r.left() for r in rects}) == columns
    assert grid.height() == rects[-1].bottom() + 1
    # Innerhalb der Karte: Miniatur, Name und Beschreibung liegen untereinander und vollständig in der Karte
    card = cards[0]
    card.ensurePolished()
    preview, name, desc = card.preview.geometry(), card.name_lbl.geometry(), card.desc_lbl.geometry()
    assert preview.bottom() < name.top() and name.bottom() < desc.top() and desc.bottom() < card.height()
    assert preview.height() == yp.SkinPreview.aspect_height(preview.width())
    # Keine waagerechte Bildlaufleiste, nichts ragt aus der Seite
    assert window.view_design.horizontalScrollBar().maximum() == 0
    assert grid.width() <= window.view_design.viewport().width()
    # Die Seitenleiste passt samt neuem Eintrag ohne Blättern
    sidebar = next(s for s in window.findChildren(QScrollArea) if s.objectName() == "sidebar_scroll")
    assert sidebar.verticalScrollBar().maximum() == 0


# -----------------------------------------------------------------------------
# Miniaturen
# -----------------------------------------------------------------------------
def image_bytes(pixmap):
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB32)
    ptr = image.constBits()
    ptr.setsize(image.sizeInBytes())
    return bytes(ptr)


def test_previews_are_drawn_from_each_skins_own_palette(yp, qapp):
    yp.SkinPreview.clear_cache()
    yp.THEME.set(yp.DEFAULT_SKIN)
    generation, art_cache = yp.THEME.generation, dict(yp.ArtFactory._cache)
    rendered = {}
    for skin_id in yp.SKINS:
        pix = yp.SkinPreview.pixmap(skin_id, 240, 150)
        assert (pix.width(), pix.height()) == (round(240 * pix.devicePixelRatio()), round(150 * pix.devicePixelRatio()))
        rendered[skin_id] = image_bytes(pix)
        # Die Ecke oben rechts ist Inhaltsfläche, unten links Wiedergabeleiste: in den Farben dieses Skins
        image = pix.toImage()
        palette = yp.build_palette(skin_id)
        assert image.pixelColor(image.width() - 3, 3).name() == palette["bg"]
        assert image.pixelColor(3, image.height() - 3).name() == palette["bg_bar"]
    assert len(set(rendered.values())) == len(yp.SKINS), "jede Miniatur sieht anders aus"
    # Das Zeichnen fremder Skins lässt den aktiven Skin und dessen Zwischenspeicher unberührt
    assert yp.THEME.skin_id == yp.DEFAULT_SKIN and yp.THEME.generation == generation
    assert yp.THEME.previewing is False and yp.THEME.palette == yp.build_palette(yp.DEFAULT_SKIN)
    assert yp.ArtFactory._cache == art_cache

    # Zwischengespeichert - und unabhängig vom gerade aktiven Skin
    first = next(iter(yp.SKINS))
    cached = yp.SkinPreview.pixmap(first, 240, 150)
    assert yp.SkinPreview.pixmap(first, 240, 150) is cached
    yp.THEME.set(other_skin(yp))
    assert yp.SkinPreview.pixmap(first, 240, 150) is cached
    assert image_bytes(yp.SkinPreview.render(first, 240, 150)) == rendered[first]


def test_preview_reflects_shape_options_and_reregistration(yp, qapp, monkeypatch):
    colors = dict(yp.SKINS[yp.DEFAULT_SKIN]["colors"])
    yp.register_skin("t_form", "Form", "Test", colors=colors, radius=14, border_width=1)
    soft = yp.SkinPreview.pixmap("t_form", 300, 188)
    yp.register_skin("t_form", "Form", "Test", colors=colors, radius=0, border_width=2, round_controls=False)
    hard = yp.SkinPreview.pixmap("t_form", 300, 188)
    assert hard is not soft, "ein neu angemeldeter Skin gleichen Namens wird neu gezeichnet"
    assert image_bytes(hard) != image_bytes(soft)
    # Ein Fehler beim Zeichnen darf den aktiven Skin nicht verstellen
    def broken(cls, painter, unit):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(yp.SkinPreview, "_paint", classmethod(broken))
    before = (yp.THEME.skin_id, yp.THEME.generation, dict(yp.THEME.palette))
    # ... und die Oberfläche nicht zum Absturz bringen: es bleibt eine schlichte Fläche
    plain = yp.SkinPreview.render("t_form", 200, 125)
    assert not plain.isNull() and len(set(image_bytes(plain))) <= 4
    assert (yp.THEME.skin_id, yp.THEME.generation, yp.THEME.palette) == before and yp.THEME.previewing is False


def test_only_visible_cards_are_rendered_and_the_page_stays_fast(yp, qapp, window, monkeypatch):
    import time

    monkeypatch.setattr(window.thumb_pool, "start", lambda task, *a: None, raising=False)
    yp.SkinPreview.clear_cache()
    window.resize(960, 640)
    window.show()
    pump(qapp)
    assert not any(card.preview.is_rendered() for card in window.skin_cards.values()), "erst beim Anzeigen zeichnen"
    started = time.perf_counter()
    window.switch_view(yp.PAGE_DESIGN)
    pump(qapp)
    window.grab()
    opened = time.perf_counter() - started
    rendered = [s for s, card in window.skin_cards.items() if card.preview.is_rendered()]
    assert 2 <= len(rendered) < len(yp.SKINS)
    assert opened < 2.0

    # Ein Wechsel zeichnet keine Miniatur neu
    calls = []
    real_render = yp.SkinPreview.render
    monkeypatch.setattr(yp.SkinPreview, "render", classmethod(lambda cls, *a: calls.append(a) or real_render(*a)))
    started = time.perf_counter()
    for skin_id in list(yp.SKINS)[:4]:
        window.set_skin(skin_id, persist=False)
        pump(qapp, 5)
        window.grab()
    assert calls == []
    assert (time.perf_counter() - started) / 4 < 1.0


# -----------------------------------------------------------------------------
# Live-Wechsel: nichts vom vorigen Skin bleibt zurück
# -----------------------------------------------------------------------------
AUDIT_PAGES = ("PAGE_HOME", "PAGE_SEARCH", "PAGE_PLAYLISTS", "PAGE_QUEUE", "PAGE_HISTORY", "PAGE_DISCORD_LOGIN", "PAGE_DESIGN")
PIXEL_TOLERANCE = 8


def build_audit_window(yp, qapp, skin_id=None, logged_in=True):
    """Fenster mit gefüllten Seiten. Mit skin_id startet es direkt in diesem Skin (wie nach einem Neustart)."""
    if skin_id is None:
        yp.SETTINGS_FILE.unlink(missing_ok=True)
    else:
        yp.SETTINGS_FILE.write_text(json.dumps({"skin": skin_id}), encoding="utf-8")
    win = yp.YPlayerWindow()
    win.thumb_pool.start = lambda *a, **k: None
    win.resize(960, 640)
    win.show()
    pump(qapp)
    tracks = [make_track(i) for i in range(9)]
    if logged_in:
        win.yt_instance = object()
        win.google_account_info = {"accountName": "Alex Beispiel", "channelHandle": "@alex"}
        win.discord_user = {"id": "1", "username": "alexb", "global_name": "Alex B."}
        win.update_google_status_ui()
        win.update_discord_account_ui()
        win.queue = list(tracks[:6])
        win.current_index = 2
        win.current_title_lbl.setText(tracks[2]["title"])
        win.current_artist_lbl.setText(tracks[2]["uploader"])
        win.current_thumb.set_seed(tracks[2]["id"])
        win.lbl_stream_status.setText("SPIELT")
        win._set_play_icon(True)
        win.favorites = [tracks[0], tracks[2]]
        win.history = tracks[:4]
        win.is_shuffle = True
        win.repeat_mode = "one"
        win._sync_playback_icons()
        win.update_badge_counts()
        win.content_stack.setCurrentIndex(yp.PAGE_SEARCH)
        pump(qapp, 5)
        win.search_results = tracks
        win.populate_list(win.list_search, tracks)
        win.content_stack.setCurrentIndex(yp.PAGE_PLAYLISTS)
        pump(qapp, 5)
        win.on_playlists_loaded([{"playlistId": f"PL{i}", "title": f"Liste {i}", "count": 3 + i} for i in range(3)])
    # Jede Seite einmal aufbauen; danach wird nur noch umgeschaltet (bereits gebaute Zeilen bleiben)
    for page in AUDIT_PAGES:
        win.switch_view(getattr(yp, page))
        pump(qapp, 6)
    if logged_in:
        win.list_search.setCurrentRow(3)
    return win


def grab_pages(yp, qapp, win):
    shots = {}
    for page in AUDIT_PAGES:
        index = getattr(yp, page)
        win.content_stack.setCurrentIndex(index)     # ohne switch_view: nichts wird neu aufgebaut
        win.update_nav_active(index)
        pump(qapp, 10)
        shots[page] = win.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    return shots


def differing_pixels(a, b):
    """Anzahl der Farbwerte, die sich um mehr als die Toleranz unterscheiden."""
    if a.size() != b.size():
        return -1
    raw = []
    for image in (a, b):
        ptr = image.constBits()
        ptr.setsize(image.sizeInBytes())
        raw.append(bytes(ptr))
    if raw[0] == raw[1]:
        return 0
    return sum(1 for x, y in zip(*raw, strict=True) if x != y and abs(x - y) > PIXEL_TOLERANCE)


def audit_skins(yp):
    """Repräsentative Auswahl aus der Registry: Standard, hell, kantig/2 px, eigene Schrift,
    eigener Motiv-Zeichner, flache Seitenleiste - und der zuletzt angemeldete Skin."""
    skins = yp.SKINS
    picks = [yp.DEFAULT_SKIN]
    wanted = (
        lambda s: not yp.skin_is_dark(s),
        lambda s: skins[s]["border_width"] >= 2 or skins[s]["radius"] < 6,
        lambda s: skins[s]["font_families"],
        lambda s: callable(skins[s]["art"]),
        lambda s: skins[s]["sidebar"] == "plain",
        lambda s: skins[s]["hero"] == "surface",
        lambda s: s == list(skins)[-1],
    )
    for want in wanted:
        match = next((s for s in skins if s not in picks and want(s)), None)
        if match is not None:
            picks.append(match)
    return picks


@pytest.fixture
def frozen_clock(yp, monkeypatch):
    """Begrüßung und Datum der Startseite hängen von der Uhrzeit ab."""
    class Fixed(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 5, 4, 20, 15)

    shim = types.SimpleNamespace(**{name: getattr(datetime, name) for name in dir(datetime) if not name.startswith("__")})
    shim.datetime = Fixed
    monkeypatch.setattr(yp, "datetime", shim)


@pytest.mark.parametrize("logged_in", [True, False], ids=["gefuellt", "leer"])
def test_live_switch_looks_exactly_like_a_fresh_start(yp, qapp, frozen_clock, logged_in):
    """Ein Fenster wechselt nacheinander durch die Skins; jede Seite muss danach genauso aussehen wie in
    einem Fenster, das direkt in diesem Skin gestartet wurde (Pixelvergleich mit kleiner Toleranz)."""
    picks = audit_skins(yp)
    assert len(picks) >= 4
    sequence = picks[1:] + picks[:2]        # endet mit Rückwegen (z.B. von eigener Schrift zum Standard)
    live = build_audit_window(yp, qapp, None, logged_in)
    try:
        live_shots = []
        for skin_id in sequence:
            live.select_skin(skin_id)
            pump(qapp)
            assert yp.THEME.skin_id == skin_id
            live_shots.append(grab_pages(yp, qapp, live))
    finally:
        close_window(live)
    pump(qapp, 5)

    problems = []
    for skin_id, shots in zip(sequence, live_shots, strict=True):
        yp.THEME.set(yp.DEFAULT_SKIN)
        fresh = build_audit_window(yp, qapp, skin_id, logged_in)
        try:
            assert yp.THEME.skin_id == skin_id
            fresh_shots = grab_pages(yp, qapp, fresh)
        finally:
            close_window(fresh)
        pump(qapp, 5)
        for page in AUDIT_PAGES:
            count = differing_pixels(shots[page], fresh_shots[page])
            if count:
                problems.append((skin_id, page, count))
    assert problems == []


def test_empty_state_text_ignores_a_stale_viewport_font(yp, qapp, monkeypatch):
    """Fund aus CI (Qt 6.5): nach dem Wechsel weg von einem Skin mit eigener Schrift behielt der Viewport
    der Listen die alte Schrift, und QPainter ergänzte daraus die Schriftfamilie des Leerzustands."""
    families = []

    class RecordingPainter(yp.QPainter):
        def drawText(self, *args):
            families.append(self.font().family())
            return super().drawText(*args)

    monkeypatch.setattr(yp, "QPainter", RecordingPainter)
    lw = yp.TrackListWidget()
    try:
        lw.set_empty_state("note", "Noch nichts hier", "Ein Hinweis")
        lw.resize(480, 320)
        lw.viewport().setFont(QFont("JetBrains Mono"))
        lw.grab()
        assert families
        assert set(families) == {lw.font().family()}
    finally:
        lw.deleteLater()


def test_pixel_comparison_detects_leftovers(yp, qapp, frozen_clock):
    """Gegenprobe: der Vergleich schlägt an, wenn nach dem Wechsel etwas liegen bleibt."""
    target = other_skin(yp, dark=False)
    live = build_audit_window(yp, qapp, None)
    try:
        # Wechsel "von Hand" ohne den Durchlauf für Symbole und Grafiken
        yp.THEME.set(target)
        live.setStyleSheet(yp.build_stylesheet())
        pump(qapp)
        stale = grab_pages(yp, qapp, live)
    finally:
        close_window(live)
    yp.THEME.set(yp.DEFAULT_SKIN)
    fresh = build_audit_window(yp, qapp, target)
    try:
        shots = grab_pages(yp, qapp, fresh)
    finally:
        close_window(fresh)
    assert any(differing_pixels(stale[page], shots[page]) for page in AUDIT_PAGES)
    assert differing_pixels(shots["PAGE_HOME"], shots["PAGE_HOME"]) == 0


def test_placeholder_colour_is_the_same_at_startup_and_after_a_switch(yp, qapp, window):
    """Fund des Audits: beim Programmstart verwarf das Stylesheet die Platzhalterfarbe des Suchfelds wieder."""
    def placeholder():
        return window.search_input.palette().color(QPalette.ColorRole.PlaceholderText).name()

    window.show()
    pump(qapp)
    assert placeholder() == yp.THEME.color("text_muted")
    target = other_skin(yp, dark=False)
    window.set_skin(target, persist=False)
    pump(qapp)
    assert placeholder() == yp.build_palette(target)["text_muted"]


def test_live_switch_recolours_every_generated_piece(yp, qapp, shown):
    """Symbole und Grafiken, die nicht aus dem Stylesheet kommen, werden beim Wechsel alle erneuert."""
    window = shown
    window.history = [make_track(i) for i in range(3)]
    window.switch_view(yp.PAGE_HOME)
    pump(qapp)
    row = window.list_home_recent.itemWidget(window.list_home_recent.item(0))

    def keys():
        found = {
            "nav_design": window.btn_nav_design.icon().cacheKey(),
            "nav_home": window.btn_nav_home.icon().cacheKey(),
            "play": window.btn_play_pause.icon().cacheKey(),
            "mute": window.btn_mute.icon().cacheKey(),
            "row_play": row.play_btn.icon().cacheKey(),
            "row_fav": row.fav_btn.icon().cacheKey(),
            "search": window._search_icon_action.icon().cacheKey(),
            "discord_avatar": window.discord_avatar_lbl.pixmap().cacheKey(),
            "logo": yp.ArtFactory.logo(30).cacheKey(),
            "hero": yp.ArtFactory.hero(400, 120).cacheKey(),
            "tile": yp.ArtFactory.mix_tile(0, 200, 100).cacheKey(),
            "cover": yp.ArtFactory.cover("vid00000001", 40, 40, 4).cacheKey(),
            "empty_cover": yp.ArtFactory.empty_cover(64, 64, 6).cacheKey(),
            "sidebar": yp.ArtFactory.sidebar(248, 150).cacheKey(),
        }
        return found

    before = keys()
    target = other_skin(yp, dark=False)
    window.select_skin(target)
    pump(qapp)
    after = keys()
    assert [name for name in before if before[name] == after[name]] == []


def test_skin_font_reaches_cards_and_previews(yp, qapp, shown):
    colors = dict(yp.SKINS[yp.DEFAULT_SKIN]["colors"])
    yp.register_skin("t_mono", "Mono", "Test", colors=colors, font_families=["DejaVu Sans Mono"])
    window = shown
    window.switch_view(yp.PAGE_DESIGN)
    card = window.skin_cards["t_mono"]
    default_family = QFontInfo(card.name_lbl.font()).family()
    window.select_skin("t_mono")
    pump(qapp)
    mono = QFontInfo(yp.app_font(families=["DejaVu Sans Mono"])).family()
    if mono == default_family:
        pytest.skip("keine zweite Schrift installiert")
    for widget in (card.name_lbl, card.desc_lbl, card.mode_badge, window.lbl_design_name, window.lbl_design_desc,
                   window.design_filter_buttons["all"], window.btn_nav_design):
        widget.ensurePolished()
        assert QFontInfo(widget.font()).family() == mono, widget.objectName()
    window.select_skin(yp.DEFAULT_SKIN)
    pump(qapp)
    for widget in (card.name_lbl, card.desc_lbl, card.mode_badge, window.lbl_design_name, window.btn_nav_design):
        widget.ensurePolished()
        assert QFontInfo(widget.font()).family() == default_family, widget.objectName()


def test_clamp_label_wraps_and_elides(yp, qapp):
    label = yp.ClampLabel("eins zwei drei vier fünf sechs sieben acht neun zehn elf zwölf", lines=2)
    assert label.textFormat() == Qt.TextFormat.PlainText
    line = label.fontMetrics().lineSpacing()
    assert label.heightForWidth(2000) == line          # passt in eine Zeile
    assert label.heightForWidth(120) == 2 * line        # nie mehr als die erlaubten Zeilen
    label.resize(120, 2 * line)
    label.grab()                                        # zeichnet ohne Fehler
    label.setText("")
    label.grab()
    label.setText("<b>kein HTML</b>")
    assert label.text() == "<b>kein HTML</b>"
