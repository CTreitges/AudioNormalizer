"""Dauer aus dem Verzeichnis einer M4A – mit selbst gebauten Dateien, ohne FFmpeg."""
import struct

import pytest

from audionormalizer.models import AudioInfo
from audionormalizer.mp4_length import audio_seconds, read_tracks
from audionormalizer.probe import expected_duration

RATE = 1000


def box(name, *payload):
    data = b"".join(payload)
    return struct.pack(">I4s", 8 + len(data), name) + data


def header(name, scale, duration, version=0):
    times = struct.pack(">QQIQ" if version else ">IIII", 0, 0, scale, duration)
    return box(name, bytes([version, 0, 0, 0]), times)


def track(blocks, handler=b"soun", edits=None, version=0, declared=0):
    """``blocks``: (Anzahl, Länge je Block); ``edits``: (Länge, Anfang)."""
    parts = []
    if edits is not None:
        entries = b"".join(struct.pack(">Qqi" if version else ">Iii", *e, 1 << 16) for e in edits)
        parts.append(box(b"edts", box(b"elst", bytes([version, 0, 0, 0]),
                                      struct.pack(">I", len(edits)), entries)))
    stts = box(b"stts", bytes(4), struct.pack(">I", len(blocks)),
               b"".join(struct.pack(">II", *b) for b in blocks))
    parts.append(box(b"mdia", header(b"mdhd", RATE, declared, version),
                     box(b"hdlr", bytes(8), handler, bytes(12)),
                     box(b"minf", box(b"stbl", stts))))
    return box(b"trak", *parts)


@pytest.fixture
def seconds(tmp_path):
    def _seconds(*tracks, before=b"", after=b"", ftyp=box(b"ftyp", b"M4A \0\0\0\0")):
        path = tmp_path / "a.m4a"
        path.write_bytes(ftyp + before + box(b"moov", header(b"mvhd", 100, 0), *tracks) + after)
        found = audio_seconds(str(path))
        return found[0] if len(found) == 1 else found
    return _seconds


def test_counts_the_blocks_and_ignores_the_declared_length(seconds):
    assert seconds(track([(4, 1000), (1, 500)], declared=1)) == 4.5
    assert seconds(track([(4, 1000), (1, 500)], declared=99999999)) == 4.5
    assert seconds(track([(3, 1000)], version=1)) == 3.0


@pytest.mark.parametrize("version", [0, 1])
def test_edit_list_hides_encoder_delay_and_cut_parts(seconds, version):
    def edited(*edits):
        return seconds(track([(10, 1000)], edits=edits, version=version))

    assert edited((900, 1000)) == 9.0            # 1 s Vorlauf
    assert edited((300, 2000)) == 3.0            # Ausschnitt
    assert edited((250, -1), (400, 0)) == 4.0    # Pause davor zählt nicht
    assert edited((100, 0), (200, 5000)) == 3.0  # zwei Ausschnitte
    assert edited((0, 1500)) == 8.5              # bis zum Ende
    assert edited((5000, 4000)) == 6.0           # länger als der Ton
    assert edited((250, -1)) == 10.0 and edited() == 10.0


def test_every_audio_track_counts_but_no_video(seconds):
    video, long, short = track([(60, 1000)], b"vide"), track([(9, 1000)]), track([(4, 1000)])
    assert seconds(video, long, short) == [9.0, 4.0]
    assert seconds(short, long, video) == [4.0, 9.0]
    assert seconds(video) == []
    assert seconds(long, track([])) == []  # eine Spur ohne Angabe: nichts behaupten


def test_fragmented_files_do_not_claim_a_length(seconds, tmp_path):
    """Mit ``mvex`` nennt das Verzeichnis höchstens den ersten Teil der Blöcke."""
    sound, video = track([(2, 1000)]), track([(9, 1000)], b"vide")
    assert seconds(sound, box(b"mvex")) == []
    assert read_tracks(str(tmp_path / "a.m4a")) == ([], False)
    assert seconds(sound, video, box(b"mvex")) == []
    assert read_tracks(str(tmp_path / "a.m4a")) == ([], True)


@pytest.mark.parametrize("handler, expected", [(b"soun", 60.0), (b"vide", None)])
def test_fragmented_length_counts_only_without_a_video(seconds, tmp_path, handler, expected):
    seconds(track([(2, 1000)]), track([(9, 1000)], handler), box(b"mvex"))
    assert expected_duration(str(tmp_path / "a.m4a"), AudioInfo(duration=60.0), None, 40.0) == expected


def test_unusual_box_sizes(seconds):
    sound = track([(2, 1000)])
    large = struct.pack(">I4sQ", 1, b"mdat", 16 + 5) + b"moov!"
    assert seconds(sound, before=large) == 2.0
    assert seconds(sound, after=struct.pack(">I4s", 0, b"mdat") + b"x" * 50) == 2.0
    assert seconds(sound, after=struct.pack(">I4s", 5000, b"mdat")) == 2.0  # abgeschnitten


def test_directory_may_reach_to_the_end_of_the_file(tmp_path):
    path = tmp_path / "a.m4a"
    path.write_bytes(box(b"ftyp", b"M4A ") + struct.pack(">I4s", 0, b"moov")
                     + header(b"mvhd", 100, 0) + track([(2, 1000)]))
    assert audio_seconds(str(path)) == [2.0]


def test_unusable_files_have_no_length(seconds, tmp_path):
    assert seconds(track([])) == []                                  # fragmentiert
    assert seconds(box(b"trak")) == []                               # Tabellen fehlen
    assert seconds(track([(2, 1000)]), before=struct.pack(">I4s", 3, b"free")) == []
    assert audio_seconds(str(tmp_path / "fehlt.m4a")) == []
    other = tmp_path / "b.m4a"
    for content in (b"", b"\xff\xf1\x50\x80" * 50, b"RIFF\x10\0\0\0WAVEfmt ", b"\0" * 64):  # kein MP4
        other.write_bytes(content)
        assert read_tracks(str(other)) is None


def test_a_broken_directory_is_still_an_mp4(seconds, tmp_path):
    """Dann zählt FFmpegs Länge, und kein nachgeahmtes Video schaltet sie ab."""
    assert seconds(track([(2, 1000)]), box(b"trak")) == []
    assert read_tracks(str(tmp_path / "a.m4a")) == ([], False)
    assert expected_duration(str(tmp_path / "a.m4a"), AudioInfo(duration=60.0), None, 40.0) == 60.0


def test_old_files_without_a_type_box_are_read(seconds):
    assert seconds(track([(2, 1000)]), ftyp=b"") == 2.0


def test_every_cut_and_every_broken_byte_is_survived(seconds, tmp_path):
    seconds(track([(2, 1000)], edits=[(200, 0)]))
    path = tmp_path / "a.m4a"
    raw = path.read_bytes()
    for i in range(len(raw)):
        for broken in (raw[:i], raw[:i] + b"\xff" + raw[i + 1:], raw[:i] + b"\0" + raw[i + 1:]):
            path.write_bytes(broken)
            assert all(result > 0 for result in audio_seconds(str(path)))
