"""Überschreiben-Modus: Kein Original darf ohne vollständige Sicherung verschwinden.

FFmpeg ist ersetzt: Das "Ergebnis" ist die Quelle mit angehängtem Marker.
"""
import os
import shutil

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
        assert os.path.getmtime(secured) == 1_000_000_000
        assert _secured(tmp_path / "bak") == [b"ORIGINAL"]
        os.chmod(secured, 0o644)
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
    result = _overwrite(song.parent, tmp_path / "bak")
    assert (result.success_count, result.error_count) == (0, 1)
    assert song.read_bytes() == b"ORIGINAL"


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
