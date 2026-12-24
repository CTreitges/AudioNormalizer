"""Überschreiben-Modus: Kein Original darf ohne vollständige Sicherung verschwinden.

FFmpeg ist ersetzt: Das "Ergebnis" ist die Quelle mit angehängtem Marker.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys

import pytest

from audionormalizer import backups, batch, engine
from audionormalizer.models import AudioInfo, Mode, NormalizeParams

TOOLS = engine.FFmpegTools(ffmpeg="ffmpeg")


@pytest.fixture(autouse=True)
def fake_ffmpeg(monkeypatch):
    def convert(cmd, cancel):
        with open(cmd[cmd.index("-i") + 1], "rb") as src, open(cmd[-1], "wb") as dst:
            dst.write(src.read() + b"+gain")
        return ""

    monkeypatch.setattr(engine, "probe", lambda *a, **k: AudioInfo())
    monkeypatch.setattr(engine._measure, "measure_sample_peak", lambda *a, **k: -6.0)
    monkeypatch.setattr(engine, "_run_ffmpeg", convert)


def _overwrite(folder, backup_dir, workers=None):
    selection = batch.collect_selection([str(folder)])
    files = batch.exclude_under(selection.files, str(backup_dir))
    backups = batch.build_output_mapping(files, str(backup_dir), selection.bases)
    params = NormalizeParams(mode=Mode.PEAK, max_workers=workers)
    return batch.run_batch(files, {f: f for f in files}, params, TOOLS, backup_mapping=backups)


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _secured(backup_dir):
    """Inhalte aller Sicherungen (ohne die versteckte Liste)."""
    return sorted(p.read_bytes() for p in backup_dir.rglob("*") if p.is_file() and not p.name.startswith("."))


def test_same_name_from_another_album_is_backed_up_too(tmp_path):
    bak = tmp_path / "bak"
    a = _write(tmp_path / "A" / "01 Intro.wav", b"ORIGINAL A")
    b = _write(tmp_path / "B" / "01 Intro.wav", b"ORIGINAL B")
    _overwrite(a.parent, bak)
    result = _overwrite(b.parent, bak)
    assert result.success_count == 1
    assert b.read_bytes() == b"ORIGINAL B+gain"
    assert _secured(bak) == [b"ORIGINAL A", b"ORIGINAL B"]
    assert (bak / "01 Intro (2).wav").read_bytes() == b"ORIGINAL B"


def test_second_run_keeps_the_original_and_adds_no_copy(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    for _ in range(3):
        _overwrite(song.parent, bak)
    assert song.read_bytes() == b"ORIGINAL+gain+gain+gain"
    assert _secured(bak) == [b"ORIGINAL"]


def test_new_file_under_an_old_path_is_backed_up(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _overwrite(song.parent, bak)
    song.write_bytes(b"NEUE FASSUNG")
    _overwrite(song.parent, bak)
    assert _secured(bak) == [b"NEUE FASSUNG", b"ORIGINAL"]


def test_partial_backup_does_not_count(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    # Rest eines abgebrochenen Laufs, sogar schon in voller Größe.
    _write(bak / "song.wav", b"ORIG\0\0\0\0")
    _overwrite(song.parent, bak)
    assert b"ORIGINAL" in _secured(bak)


def test_interrupted_copy_leaves_no_file_with_the_final_name(tmp_path, monkeypatch):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    real_copy = shutil.copyfile

    def broken_copy(src, dst, **kwargs):
        with open(dst, "wb") as fh:
            fh.write(b"ORIG")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", broken_copy)
    result = _overwrite(song.parent, bak)
    assert result.error_count == 1
    assert song.read_bytes() == b"ORIGINAL"
    assert _secured(bak) == []

    monkeypatch.setattr(shutil, "copyfile", real_copy)
    _overwrite(song.parent, bak)
    assert _secured(bak) == [b"ORIGINAL"]


def test_silently_damaged_copy_stops_before_overwriting(tmp_path, monkeypatch):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")

    def damaged_copy(src, dst, **kwargs):
        with open(dst, "wb") as fh:
            fh.write(b"ORIGINAX")

    monkeypatch.setattr(shutil, "copyfile", damaged_copy)
    result = _overwrite(song.parent, bak)
    assert result.error_count == 1
    assert song.read_bytes() == b"ORIGINAL"
    assert _secured(bak) == []


def test_backup_keeps_timestamps_and_accepts_read_only_sources(tmp_path):
    song = _write(tmp_path / "song.wav", b"ORIGINAL")
    os.utime(song, (1_000_000_000, 1_000_000_000))
    song.chmod(0o444)
    try:
        secured = backups.secure_original(str(song), str(tmp_path / "bak" / "song.wav"))
        assert os.path.getmtime(secured.path) == 1_000_000_000
        assert _secured(tmp_path / "bak") == [b"ORIGINAL"]
        os.chmod(secured.path, 0o644)
    finally:
        song.chmod(0o644)


def test_missing_backup_is_recreated(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _overwrite(song.parent, bak)
    (bak / "song.wav").unlink()
    _overwrite(song.parent, bak)
    assert _secured(bak) == [b"ORIGINAL+gain"]


def test_unreadable_list_only_costs_an_extra_copy(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _overwrite(song.parent, bak)
    for hidden in bak.glob(".*"):
        hidden.write_text("[kaputt", encoding="utf-8")
    result = _overwrite(song.parent, bak)
    assert result.error_count == 0
    assert _secured(bak) == [b"ORIGINAL", b"ORIGINAL+gain"]


def test_parallel_run_secures_every_file(tmp_path):
    bak = tmp_path / "bak"
    for album in "AB":
        for i in range(12):
            _write(tmp_path / album / f"{i:02}.wav", f"{album}{i}".encode())
        # "00 (2).wav" ist zugleich der Ausweichname für das "00.wav" aus B.
        _write(tmp_path / album / "00 (2).wav", f"{album}-zwei".encode())
        result = _overwrite(tmp_path / album, bak, workers=8)
        assert result.success_count == 13
    expected = [f"{a}{i}".encode() for a in "AB" for i in range(12)] + [b"A-zwei", b"B-zwei"]
    assert _secured(bak) == sorted(expected)
    assert not [n for n in os.listdir(bak) if n.endswith(".tmp")]


def test_source_folder_as_backup_folder_changes_nothing(tmp_path):
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    params = NormalizeParams(mode=Mode.PEAK)
    with pytest.raises(OSError, match="derselbe Ort"):
        engine.normalize_file(str(song), str(song), params, TOOLS, backup_path=str(song))
    assert song.read_bytes() == b"ORIGINAL"


def _link_folder(link, target):
    """Zweiter Weg zum selben Ordner (Windows: Junction, braucht keine Rechte)."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_backup_folder_that_links_to_the_source_changes_nothing(tmp_path):
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _link_folder(tmp_path / "bak", song.parent)
    with pytest.raises(OSError, match="derselbe Ort"):
        backups.secure_original(str(song), str(tmp_path / "bak" / "song.wav"))
    assert _overwrite(song.parent, tmp_path / "bak").success_count == 0
    assert song.read_bytes() == b"ORIGINAL"


def test_backups_reached_through_a_link_are_not_processed(tmp_path):
    music = tmp_path / "Musik"
    old = _write(music / "bak" / "alt.wav", b"SICHERUNG")
    _write(music / "song.wav", b"ORIGINAL")
    _link_folder(tmp_path / "link", music / "bak")
    result = _overwrite(music, tmp_path / "link")
    assert result.success_count == 1
    assert old.read_bytes() == b"SICHERUNG"


def test_files_behind_a_link_inside_the_folder_are_not_processed(tmp_path):
    song = _write(tmp_path / "woanders" / "song.wav", b"ORIGINAL")
    (tmp_path / "bak").mkdir()
    _link_folder(tmp_path / "bak" / "link", song.parent)
    assert batch.exclude_under([str(tmp_path / "bak" / "link" / "song.wav")], str(tmp_path / "bak")) == []


def test_drive_root_as_backup_folder_excludes_its_files():
    root = os.path.abspath(os.sep)
    assert batch.exclude_under([os.path.join(root, "Album", "song.wav")], root) == []


@pytest.mark.parametrize("damaged", [b"ORIG", b"ANDERES!"])
def test_damaged_backup_from_an_earlier_run_does_not_count(tmp_path, damaged):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _overwrite(song.parent, bak)
    (bak / "song.wav").write_bytes(damaged)
    _overwrite(song.parent, bak)
    # Das echte Original ist weg, aber der letzte vorhandene Stand bleibt erhalten.
    assert _secured(bak) == sorted([damaged, b"ORIGINAL+gain"])


def test_name_taken_by_another_program_is_not_replaced(tmp_path, monkeypatch):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    real_stat = shutil.copystat

    def other_program_is_faster(src, dst, **kwargs):
        real_stat(src, dst, **kwargs)
        if not (bak / "song.wav").exists():
            (bak / "song.wav").write_bytes(b"FREMD")

    monkeypatch.setattr(shutil, "copystat", other_program_is_faster)
    _overwrite(song.parent, bak)
    assert _secured(bak) == [b"FREMD", b"ORIGINAL"]


def test_locked_list_does_not_stop_the_run(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    (bak / backups.MANIFEST_NAME).mkdir(parents=True)  # nicht ersetzbar
    result = _overwrite(song.parent, bak)
    assert result.error_count == 0
    assert _secured(bak) == [b"ORIGINAL"]


def _during_conversion(monkeypatch, action):
    """Führt ``action`` aus, während FFmpeg die Datei umwandelt."""
    convert = engine._run_ffmpeg

    def convert_and_act(cmd, cancel):
        log = convert(cmd, cancel)
        action()
        return log

    monkeypatch.setattr(engine, "_run_ffmpeg", convert_and_act)


def test_source_saved_by_another_program_meanwhile_is_kept(tmp_path, monkeypatch):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _during_conversion(monkeypatch, lambda: song.write_bytes(b"NEU GESPEICHERT"))
    result = _overwrite(song.parent, bak)
    assert result.error_count == 1
    assert song.read_bytes() == b"NEU GESPEICHERT"
    assert os.listdir(song.parent) == ["song.wav"]


@pytest.mark.parametrize("busy_with", ["backup", "source"])
def test_source_saved_during_the_last_check_is_kept(tmp_path, monkeypatch, busy_with):
    """Beim Lesen großer Dateien bleibt anderen Programmen Zeit zum Speichern."""
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    real_digest = backups.file_digest
    checking = []

    def slow_digest(path):
        digest = real_digest(path)
        if checking and os.path.samefile(path, bak / "song.wav" if busy_with == "backup" else song):
            song.write_bytes(b"NEU GESPEICHERT")
        return digest

    monkeypatch.setattr(backups, "file_digest", slow_digest)
    real_check = backups.ensure_unchanged
    monkeypatch.setattr(backups, "ensure_unchanged", lambda *args: (checking.append(1), real_check(*args)))
    result = _overwrite(song.parent, bak)
    assert result.error_count == 1
    assert song.read_bytes() == b"NEU GESPEICHERT"


@pytest.mark.parametrize("damage", [lambda p: p.write_bytes(b"ORIG"), lambda p: p.unlink()], ids=["short", "gone"])
def test_backup_damaged_meanwhile_keeps_the_original(tmp_path, monkeypatch, damage):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _during_conversion(monkeypatch, lambda: damage(bak / "song.wav"))
    result = _overwrite(song.parent, bak)
    assert result.error_count == 1
    assert song.read_bytes() == b"ORIGINAL"


@pytest.mark.parametrize("name", ["../fremd/song.wav", "", "..", "ABSOLUT"])
def test_list_cannot_point_outside_the_backup_folder(tmp_path, name):
    bak = tmp_path / "bak"
    outside = _write(tmp_path / "fremd" / "song.wav", b"ORIGINAL")
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL+gain")
    entry = {"backup": str(outside) if name == "ABSOLUT" else name, "original": backups.file_digest(str(outside))}
    _write(bak / backups.MANIFEST_NAME,
           json.dumps({"result": backups.file_digest(str(song)), **entry}).encode())
    _overwrite(song.parent, bak)
    assert _secured(bak) == [b"ORIGINAL+gain"]
    assert os.listdir(outside.parent) == ["song.wav"]


# DIGEST steht für die gesuchte Prüfsumme: Nur solche Zeilen werden ausgewertet.
@pytest.mark.parametrize("line", [b"[" * 200_000 + b'"DIGEST"', b'{"result": "DIGEST"}', b'["DIGEST"]', b'"DIGEST"',
                                  b'{"result": "DIGEST", "backup": 1, "original": 1}', b'\xff\xfe DIGEST',
                                  b'{"result": "DIGEST", "backup": "song.w'],
                         ids=["nested", "entry", "list", "text", "types", "binary", "torn"])
def test_broken_list_does_not_stop_the_run(tmp_path, line):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    digests = [hashlib.sha256(b"ORIGINAL" + gain).hexdigest().encode() for gain in (b"", b"+gain")]
    _write(bak / backups.MANIFEST_NAME, b"\n".join(line.replace(b"DIGEST", d) for d in digests))
    for _ in range(2):
        assert _overwrite(song.parent, bak).error_count == 0
    assert _secured(bak) == [b"ORIGINAL"]


def test_file_name_without_valid_unicode(tmp_path):
    song = tmp_path / "A" / "song\udcff.wav"
    try:
        _write(song, b"ORIGINAL")
    except OSError:
        pytest.skip("Dateisystem lässt den Namen nicht zu")
    for _ in range(2):
        assert _overwrite(song.parent, tmp_path / "bak").error_count == 0
    assert _secured(tmp_path / "bak") == [b"ORIGINAL"]


def test_parallel_second_run_finds_every_entry(tmp_path):
    bak = tmp_path / "bak"
    originals = [f"ORIGINAL {i}".encode() for i in range(40)]
    for i, content in enumerate(originals):
        _write(tmp_path / "A" / f"{i:02}.wav", content)
    for _ in range(3):
        _overwrite(tmp_path / "A", bak, workers=8)
    assert _secured(bak) == sorted(originals)


def test_entries_are_appended_and_never_rewritten(tmp_path):
    """Die ganze Liste je Datei neu zu schreiben, wurde mit jeder Datei langsamer."""
    bak = tmp_path / "bak"
    before = b""
    files = set()
    for i in range(3):
        song = _write(tmp_path / str(i) / f"{i}.wav", f"ORIGINAL {i}".encode())
        _overwrite(song.parent, bak)
        after = (bak / backups.MANIFEST_NAME).read_bytes()
        assert after.startswith(before) and len(after) > len(before)
        before = after
        files.add(os.stat(bak / backups.MANIFEST_NAME).st_ino)
    assert len(files) == 1      # neu geschrieben wäre es jedes Mal eine andere Datei


_ABORTED_RUN = """
import os, sys
from audionormalizer import batch, engine
from audionormalizer.models import AudioInfo, Mode, NormalizeParams

folder, bak, moment = sys.argv[1:]

def convert(cmd, cancel):
    with open(cmd[cmd.index("-i") + 1], "rb") as src, open(cmd[-1], "wb") as dst:
        dst.write(src.read() + b"+gain")
    return ""

engine.probe = lambda *a, **k: AudioInfo()
engine._measure.measure_sample_peak = lambda *a, **k: -6.0
engine._run_ffmpeg = convert
real_replace = os.replace

def replace_and_die(src, dst):
    last = os.path.dirname(dst) == folder and os.path.basename(dst) == "2.wav"
    if last and moment == "before":
        os._exit(7)
    real_replace(src, dst)
    if last:
        os._exit(7)

os.replace = replace_and_die
files = batch.collect_selection([folder]).files
batch.run_batch(files, {f: f for f in files}, NormalizeParams(mode=Mode.PEAK, max_workers=1),
                engine.FFmpegTools(ffmpeg="ffmpeg"), backup_mapping=batch.build_output_mapping(files, bak))
"""


@pytest.mark.parametrize("moment", ["before", "after"])
def test_aborted_program_leaves_an_entry_for_every_replaced_file(tmp_path, moment):
    """Endet das Programm mitten im Lauf, gilt kein Ergebnis später als Original."""
    bak = tmp_path / "bak"
    originals = [f"ORIGINAL {i}".encode() for i in range(5)]
    songs = [_write(tmp_path / "A" / f"{i}.wav", content) for i, content in enumerate(originals)]
    run = subprocess.run([sys.executable, "-c", _ABORTED_RUN, str(tmp_path / "A"), str(bak), moment],
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), timeout=60)
    assert run.returncode == 7
    replaced = 3 if moment == "after" else 2
    assert [s.read_bytes() for s in songs] == [o + b"+gain" * (i < replaced) for i, o in enumerate(originals)]

    assert _overwrite(tmp_path / "A", bak).success_count == 5
    assert _secured(bak) == sorted(originals)


def test_half_written_entry_does_not_hide_the_others(tmp_path):
    """Bricht das Schreiben mitten im letzten Eintrag ab, fehlt nur dieser."""
    names = ("eins.wav", "zwei.wav", "drei.wav")
    paths = [str(_write(tmp_path / name, name.encode())) for name in names]
    secured = [backups.Secured(p, original_digest=backups.file_digest(p), source_digest="") for p in paths]
    results = [str(_write(tmp_path / f"{name}.out", name.encode() + b"+gain")) for name in names]
    manifest = tmp_path / backups.MANIFEST_NAME

    def found(i):
        return backups._secured_earlier(results[i], str(tmp_path), backups.file_digest(results[i])) is not None

    backups.remember_result(results[0], secured[0])
    first = manifest.read_bytes()
    backups.remember_result(results[1], secured[1])
    both = manifest.read_bytes()
    assert found(0) and found(1)
    for cut in range(len(first), len(both)):
        manifest.write_bytes(both[:cut])
        backups.remember_result(results[2], secured[2])
        assert (found(0), found(2)) == (True, True), cut


def test_entry_belongs_to_its_result_only(tmp_path):
    """Dieselbe Prüfsumme kann in einem anderen Eintrag Teil des Dateinamens sein."""
    lines = [{"result": "abc", "backup": "a.wav", "original": "1"},
             {"result": "def", "backup": "abc.wav", "original": "2"}]
    (tmp_path / backups.MANIFEST_NAME).write_text("\n".join(map(json.dumps, lines)), encoding="ascii")
    assert backups._find_entry(str(tmp_path), "abc") == ("a.wav", "1")


@pytest.mark.parametrize("link", [os.link, os.symlink], ids=["hard", "symbolic"])
def test_list_that_links_to_another_file_leaves_that_file_alone(tmp_path, link):
    """Anhängen träfe die Datei dahinter, im schlimmsten Fall die einzige Sicherung."""
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    only_backup = _write(bak / "song.wav", b"ORIGINAL")
    try:
        link(only_backup, bak / backups.MANIFEST_NAME)
    except OSError:
        pytest.skip("Verknüpfung nicht erlaubt")
    for _ in range(2):
        assert _overwrite(song.parent, bak).error_count == 0
    assert only_backup.read_bytes() == b"ORIGINAL"
    assert _secured(bak) == [b"ORIGINAL"]


def test_list_that_links_to_nothing_is_replaced(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    bak.mkdir()
    try:
        os.symlink(tmp_path / "fehlt", bak / backups.MANIFEST_NAME)
    except OSError:
        pytest.skip("Verknüpfung nicht erlaubt")
    for _ in range(3):
        _overwrite(song.parent, bak)
    assert _secured(bak) == [b"ORIGINAL"]
    assert not (tmp_path / "fehlt").exists()


def test_linked_list_keeps_its_entries(tmp_path):
    """Etwa wenn ein Sicherungsprogramm den Backup-Ordner mit harten Links kopiert."""
    bak = tmp_path / "bak"
    songs = [_write(tmp_path / name / f"{name}.wav", name.encode()) for name in "AB"]
    _overwrite(songs[0].parent, bak)
    copy = tmp_path / "Kopie"
    os.link(bak / backups.MANIFEST_NAME, copy)
    before = copy.read_bytes()
    _overwrite(songs[1].parent, bak)
    assert copy.read_bytes() == before
    for song in songs:
        _overwrite(song.parent, bak)
    assert _secured(bak) == [b"A", b"B"]
    assert not [n for n in os.listdir(bak) if n.endswith(".tmp")]


@pytest.mark.skipif(os.name == "nt", reason="Windows ersetzt keine schreibgeschützte Datei")
def test_read_only_list_does_not_cost_a_copy_per_run(tmp_path):
    bak = tmp_path / "bak"
    song = _write(tmp_path / "A" / "song.wav", b"ORIGINAL")
    _overwrite(song.parent, bak)
    (bak / backups.MANIFEST_NAME).chmod(0o444)
    for _ in range(3):
        _overwrite(song.parent, bak)
    assert _secured(bak) == [b"ORIGINAL"]
