"""GUI-Tests gegen die echte Qt-Klasse (offscreen, ohne Benutzerinteraktion).

Testet die Verdrahtung, die in der Vergangenheit still gefehlt hat: dass die
Ordner-Auswahl die Herkunft mitfuehrt und dass jedes fertige File in der Liste
eine Rueckmeldung bekommt.
"""
import ntpath
import os
from collections import Counter

import pytest

# Kein Fenster oeffnen - laeuft so auch in der CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Das Untermodul pruefen, nicht nur das Paket: "import PyQt6" gelingt auch auf
# einem nackten Runner, erst QtWidgets braucht die Qt-Systembibliotheken
# (libEGL/libGL). Ein Fehlschlag auf Modulebene waere ein Collection-Error und
# damit ein roter Build statt eines sauberen Skips.
pytest.importorskip("PyQt6.QtWidgets")
from PyQt6.QtCore import QPoint, QRect, QSettings, QTimer    # noqa: E402
from PyQt6.QtGui import QColor, QPalette            # noqa: E402
from PyQt6.QtWidgets import QApplication, QLabel    # noqa: E402

from audionormalizer.batch import BatchResult       # noqa: E402
from audionormalizer.gui.app import NormalizerApp   # noqa: E402
from audionormalizer.models import FileResult       # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    try:
        app = QApplication.instance() or QApplication([])
    except Exception as exc:                        # keine nutzbare Qt-Plattform
        pytest.skip(f"Qt-Plattform nicht verfuegbar: {exc}")
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    # FFmpeg-Suche im Test nicht ausfuehren (langsam, umgebungsabhaengig).
    monkeypatch.setattr("audionormalizer.gui.app.ffmpeg_locator.locate",
                        lambda *_a, **_k: None)
    # Eigene Einstellungsdatei: schon das Oeffnen einer Meldung nimmt dem
    # FFmpeg-Feld den Fokus und speichert dessen Inhalt - sonst in den echten
    # Einstellungen des Entwicklers.
    monkeypatch.setattr("audionormalizer.gui.app.QSettings", lambda *_a: QSettings(
        str(tmp_path / "settings.ini"), QSettings.Format.IniFormat))
    win = NormalizerApp()
    # Ohne show() melden alle Kind-Widgets isVisible()==False und die
    # Geometrie ist unbestimmt - Layout-Regressionen waeren nicht pruefbar.
    win.show()
    qapp.processEvents()
    yield win
    win.close()


def _make_tree(tmp_path):
    album = tmp_path / "Album A" / "Disc 2"
    album.mkdir(parents=True)
    (tmp_path / "Album A" / "a.mp3").write_bytes(b"x")
    (album / "b.mp3").write_bytes(b"x")
    return tmp_path


def test_add_paths_keeps_folder_provenance(window, tmp_path):
    """Ordner-Auswahl merkt sich die Basis, sonst kollabiert die Zielstruktur."""
    root = _make_tree(tmp_path)
    window.add_paths([str(root)])
    assert len(window.all_files) == 2
    assert set(window.file_bases.values()) == {str(root)}


def test_folder_then_its_subfolder_adds_no_second_row(window, tmp_path):
    """Zweite Auswahl in anderer Schreibweise: eine Zeile, erste Herkunft bleibt."""
    root = _make_tree(tmp_path)
    window.add_paths([str(root)])
    window.add_paths([os.path.join(str(root), ".", "Album A")])
    assert window.file_list.count() == len(window.all_files) == 2
    assert set(window.file_bases.values()) == {str(root)}


@pytest.mark.parametrize("second", ["C:/Musik/Album\\a.mp3", "c:\\musik\\album\\A.MP3"])
def test_windows_spellings_of_one_file_give_one_row(window, monkeypatch, second):
    monkeypatch.setattr("audionormalizer.batch.os.path", ntpath)
    window.add_files(["C:/Musik\\Album\\a.mp3"])
    window.add_files([second])
    assert window.file_list.count() == len(window.all_files) == 1


def test_list_shows_path_relative_to_selected_folder(window, tmp_path):
    root = _make_tree(tmp_path)
    window.add_paths([str(root)])
    shown = sorted(window.file_list.item(i).text()
                   for i in range(window.file_list.count()))
    assert shown == [os.path.join("Album A", "Disc 2", "b.mp3"),
                     os.path.join("Album A", "a.mp3")]


def test_add_paths_reports_empty_folder(window, tmp_path, monkeypatch):
    """Ordner ohne Audio darf nicht kommentarlos nichts tun."""
    shown = {}
    monkeypatch.setattr("audionormalizer.gui.app.QMessageBox.information",
                        lambda *a, **k: shown.setdefault("called", True))
    (tmp_path / "notizen.txt").write_bytes(b"x")
    window.add_paths([str(tmp_path)])
    assert shown.get("called")
    assert window.all_files == []


def test_file_done_marks_row_success(window, tmp_path):
    root = _make_tree(tmp_path)
    window.add_paths([str(root)])
    target = window.all_files[0]
    window._on_file_done(FileResult(input_path=target, output_path="out",
                                    mode_used="Loudness", applied_gain_db=-3.25,
                                    success=True))
    text = window.file_list.item(window.list_rows[target]).text()
    assert text.startswith("✓")
    assert "Loudness" in text and "-3.25 dB" in text


def test_file_done_marks_row_failure(window, tmp_path):
    root = _make_tree(tmp_path)
    window.add_paths([str(root)])
    target = window.all_files[0]
    window._on_file_done(FileResult(input_path=target, success=False, error="kaputt"))
    assert window.file_list.item(window.list_rows[target]).text().startswith("✗")


def test_collision_check_blocks_run(window, tmp_path, monkeypatch):
    """Zwei Quellen auf einem Ziel muss den Start verhindern."""
    seen = {}
    monkeypatch.setattr("audionormalizer.gui.app.QMessageBox.critical",
                        lambda *a, **k: seen.setdefault("called", True))
    assert window._check_collisions({"a.wav": "o/x.mp3", "b.flac": "o/x.mp3"},
                                    "Zielpfad") is False
    assert seen.get("called")
    assert window._check_collisions({"a.wav": "o/a.mp3"}, "Zielpfad") is True


@pytest.mark.parametrize("index,name", [(0, "Peak"), (1, "Loudness"), (2, "Hybrid")])
def test_no_hardcoded_minimum_height_below_layout_need(qapp, window, index, name):
    """Regression: eine fest verdrahtete Mindesthoehe (720 px) lag unter dem
    echten Bedarf des Layouts. Das Fenster liess sich dadurch kleiner ziehen,
    als sein Inhalt braucht - Eingabefelder wurden auf 0 px gequetscht und die
    Drop-Zone legte sich ueber die Ueberschreiben-Checkbox.

    Geprueft wird die Invariante, nicht die gerenderte Geometrie: eine gesetzte
    Mindesthoehe darf den Layout-Bedarf nie unterschreiten. Ueberlaesst man Qt
    die Mindesthoehe, sind beide Werte per Definition gleich. Ein Test ueber
    echte Pixelhoehen waere hier wertlos - die haengen an den Schriftmetriken
    der Plattform (offscreen ohne Fonts rechnet deutlich kompakter).
    """
    window.combo_mode.setCurrentIndex(index)
    qapp.processEvents()
    assert window.minimumHeight() <= window.minimumSizeHint().height(), (
        f"{name}: feste Mindesthoehe {window.minimumHeight()} px liegt unter dem "
        f"Layout-Bedarf {window.minimumSizeHint().height()} px")


@pytest.mark.parametrize("index,name", [(0, "Peak"), (1, "Loudness"), (2, "Hybrid")])
def test_parameter_fields_visible_in_every_mode(qapp, window, index, name):
    """Jeder Modus zeigt seine Felder - und zwar mit Hoehe."""
    window.combo_mode.setCurrentIndex(index)
    qapp.processEvents()
    visible = [w for w in (window.edit_peak, window.edit_lufs, window.edit_tp,
                           window.edit_dev, window.edit_ref) if w.isVisible()]
    assert visible, f"{name}: kein Parameterfeld sichtbar"
    for w in visible:
        assert w.height() > 0, f"{name}: Eingabefeld auf 0 px gequetscht"


def test_clear_files_resets_all_state(window, tmp_path):
    window.add_paths([str(_make_tree(tmp_path))])
    window.clear_files()
    assert window.all_files == [] and window.file_bases == {} and window.list_rows == {}
    assert window.file_list.count() == 0


# --------------------------------------------------------------------------- #
# Lesbarkeit der Meldungsfenster im hellen und dunklen System-Theme
# --------------------------------------------------------------------------- #
_MIN_CONTRAST = 4.5                                 # WCAG AA, normaler Text
_SYSTEM_THEMES = {                                  # (Hintergrund, Text)
    "hell": ("#f0f0f0", "#000000"),
    "dunkel": ("#202020", "#ffffff"),
}


def _start_without_ffmpeg(window):
    window.add_files(["a.wav"])
    window._on_normalize_clicked()


def _start_hybrid_with_one_file(window):
    window.tools = object()                         # sonst meldet er FFmpeg
    window.combo_mode.setCurrentIndex(2)            # Hybrid
    window.add_files(["a.wav"])
    window._on_normalize_clicked()


# Textanfang -> Ausloeser ueber den echten App-Pfad. Nicht der Fenstertitel:
# den verwirft Qt bei Meldungen auf macOS.
_MESSAGES = {
    "Fertig!": lambda w: w._on_done(BatchResult(success_count=3)),
    "Datei defekt": lambda w: w._on_worker_error("Datei defekt"),
    "1 Zielpfad(e)": lambda w: w._check_collisions(
        {"a.wav": "o/x.mp3", "b.flac": "o/x.mp3"}, "Zielpfad"),
    "In der Auswahl": lambda w: w.add_paths([]),
    "FFmpeg wurde nicht gefunden": _start_without_ffmpeg,
    "Der Hybrid-Modus": _start_hybrid_with_one_file,
}


@pytest.fixture(params=_SYSTEM_THEMES)
def system_theme(qapp, request):
    """Setzt die Farben, die das System im hellen/dunklen Modus vorgibt."""
    background, text = (QColor(c) for c in _SYSTEM_THEMES[request.param])
    previous = qapp.palette()
    palette = QPalette()
    for role in ("Window", "Base", "Button"):
        palette.setColor(QPalette.ColorRole[role], background)
    for role in ("WindowText", "Text", "ButtonText"):
        palette.setColor(QPalette.ColorRole[role], text)
    qapp.setPalette(palette)
    yield request.param
    qapp.setPalette(previous)


def _capture_message(trigger):
    """Fotografiert den Text der Meldung, die ``trigger`` oeffnet.

    Die Meldung blockiert in exec(). Deshalb greift ein Timer das modale Fenster
    ab und schliesst es wieder. Rueckgabe: Liste aus (Text, Bild des Textes).
    """
    shots = []

    def shoot():
        box = QApplication.activeModalWidget()
        if box is None:
            return
        try:
            label = box.findChild(QLabel, "qt_msgbox_label")
            if label is not None:
                area = QRect(label.mapTo(box, QPoint(0, 0)), label.size())
                shots.append((label.text(), box.grab(area).toImage()))
        finally:
            box.done(0)

    timer = QTimer()
    timer.timeout.connect(shoot)
    timer.start(10)
    try:
        trigger()
    finally:                                        # sonst stoert er Folgetests
        timer.stop()
    return shots


def _contrast(a, b):
    """Kontrastverhaeltnis zweier Farben nach WCAG 2."""
    def luminance(color):
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                   for c in (color.redF(), color.greenF(), color.blueF()))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    low, high = sorted((luminance(a), luminance(b)))
    return (high + 0.05) / (low + 0.05)


def _text_contrast(image):
    """Kontrast der Schrift zum Grund: haeufigste Farbe gegen die fernste."""
    pixels = Counter(image.pixel(x, y) for y in range(image.height())
                     for x in range(image.width()))
    background = QColor(pixels.most_common(1)[0][0])
    return max(_contrast(QColor(p), background) for p in pixels)


@pytest.mark.parametrize("message", _MESSAGES)
def test_message_text_readable_in_system_theme(system_theme, window, message):
    """Regression: im Windows-Dunkelmodus stand die Fertig-Meldung dunkelgrau
    auf dunklem Grund. Das Stylesheet des Fensters faerbt auch die Schrift
    seiner Meldungen, deren Hintergrund kam aber aus dem System-Theme."""
    window._error_dialogs = 0                       # setzt sonst der Laufstart

    shots = _capture_message(lambda: _MESSAGES[message](window))

    assert len(shots) == 1 and shots[0][0].startswith(message), shots
    ratio = _text_contrast(shots[0][1])
    assert ratio >= _MIN_CONTRAST, (
        f"{message} ({system_theme}): Kontrast {ratio:.2f}:1")


# --------------------------------------------------------------------------- #
# Hinweis auf vorhandene Zieldateien
# --------------------------------------------------------------------------- #
class _FakeWorker:
    """Statt des Threads: merkt sich nur, womit der Lauf gestartet wurde."""

    started = []

    def __init__(self, files, mapping, params, tools, backup_mapping=None):
        self.mapping = mapping
        for signal in ("phase", "progress", "file_done", "error", "done"):
            setattr(self, signal, self)

    def connect(self, _slot):
        pass

    def isRunning(self):
        return False

    def start(self):
        self.started.append(self.mapping)


@pytest.mark.parametrize("existing", [["a.mp3"], []], ids=["vorhanden", "leer"])
def test_existing_targets_are_reported_and_the_run_starts(window, tmp_path, monkeypatch, existing):
    """Der Ordnermodus ersetzte vorhandene Dateien im Zielordner ohne ein Wort."""
    source = _make_tree(tmp_path / "Musik")
    target = tmp_path / "Ziel"
    (target / "Album A").mkdir(parents=True)
    for name in existing:
        (target / "Album A" / name).write_bytes(b"alt")
    monkeypatch.setattr("audionormalizer.gui.app.QFileDialog.getExistingDirectory",
                        lambda *_a, **_k: str(target))
    monkeypatch.setattr("audionormalizer.gui.app.NormalizeWorker", _FakeWorker)
    monkeypatch.setattr(_FakeWorker, "started", [])
    window.tools = object()
    window.add_paths([str(source)])

    shots = _capture_message(window._on_normalize_clicked)

    assert [text.split(" im ")[0] for text, _ in shots] == ["1 Datei(en) gibt es"] * len(existing)
    assert [sorted(m.values()) for m in _FakeWorker.started] == [
        [str(target / "Album A" / "Disc 2" / "b.mp3"), str(target / "Album A" / "a.mp3")]]
