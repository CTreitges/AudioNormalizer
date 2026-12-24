"""Abgeschnittene Quellen: FFmpeg meldet sie als Erfolg, die App darf das nicht."""
import os
import shutil
import struct
import subprocess

import pytest

from audionormalizer import engine, probe
from audionormalizer.models import AudioInfo, Mode, NormalizeParams
from audionormalizer.probe import expected_duration, parse_ffmpeg_stream_info


def _wav(path, seconds, declared_seconds=None, rate=8000):
    """Mono-WAV (16 bit); der Kopf nennt ggf. eine andere Länge als vorhanden."""
    declared = (declared_seconds if declared_seconds is not None else seconds) * rate * 2
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    header = b"RIFF" + struct.pack("<I", 36 + declared) + b"WAVEfmt " + struct.pack("<I", 16) + fmt
    path.write_bytes(header + b"data" + struct.pack("<I", declared) + b"\1\0" * (seconds * rate))
    return path


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Normalisiert ``source`` mit ersetztem FFmpeg, das bis ``written`` schreibt."""
    def _run(source, info, written, ffmpeg_info=""):
        def convert(cmd, cancel):
            shutil.copy(source, cmd[-1])
            return f"size=1KiB time=00:00:01.00 speed=1x\rsize=9KiB time={written} speed=1x\n"

        monkeypatch.setattr(engine, "probe", lambda *a, **k: info)
        monkeypatch.setattr(engine._measure, "measure_sample_peak", lambda *a, **k: -6.0)
        monkeypatch.setattr(engine, "_run_ffmpeg", convert)
        monkeypatch.setattr("audionormalizer.probe.run",
                            lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ffmpeg_info))
        return engine.normalize_file(str(source), str(tmp_path / f"out{source.suffix}"),
                                     NormalizeParams(mode=Mode.PEAK), engine.FFmpegTools(ffmpeg="ffmpeg"))
    return _run


def test_short_result_is_an_error_and_leaves_no_output(run, tmp_path):
    src = tmp_path / "a.flac"
    src.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="unvollständig"):
        run(src, AudioInfo(duration=30.0), "00:00:14.90")
    assert os.listdir(tmp_path) == ["a.flac"]


def test_overwrite_mode_keeps_a_truncated_original(run, tmp_path, monkeypatch):
    src = _wav(tmp_path / "a.wav", 5, declared_seconds=30)
    before = src.read_bytes()
    with pytest.raises(RuntimeError, match="unvollständig"):
        run(src, AudioInfo(duration=5.0), "00:00:05.00")
    assert src.read_bytes() == before


def test_complete_sources_pass(run, tmp_path):
    src = tmp_path / "a.flac"
    src.write_bytes(b"x")
    assert run(src, AudioInfo(duration=3600.04), "01:00:00.02").success
    assert run(_wav(tmp_path / "a.wav", 5), AudioInfo(duration=5.0), "00:00:05.00").success


@pytest.mark.parametrize("ext, rate, missing, ok", [
    ("flac", 44100, 0.04, True), ("flac", 44100, 0.07, False), ("flac", 8000, 0.07, False),
    ("mp3", 44100, 0.23, True), ("mp3", 44100, 0.25, False),
    ("m4a", 96000, 0.12, True), ("m4a", 96000, 0.15, False),
    ("m4a", 8000, 0.44, True), ("m4a", 8000, 0.47, False),
    ("mp3", 0, 0.23, True), ("mp3", 0, 0.25, False)])
def test_tolerance_is_a_few_codec_blocks(run, tmp_path, ext, rate, missing, ok):
    src = tmp_path / f"a.{ext}"
    src.write_bytes(b"x")
    info = AudioInfo(duration=5.0 + missing, sample_rate=rate)
    if ok:
        assert run(src, info, "00:00:05.00").success
    else:
        with pytest.raises(RuntimeError, match="unvollständig"):
            run(src, info, "00:00:05.00")


@pytest.fixture
def check(monkeypatch):
    """Prüft mit nachgebauter FFmpeg-Ausgabe über die geschriebene Datei."""
    def _check(declared, tracks, progress, result_log):
        monkeypatch.setattr(engine.mp4_length, "audio_seconds", {"src.m4a": tracks}.get)
        monkeypatch.setattr(engine, "expected_duration", lambda *a: declared)
        monkeypatch.setattr("audionormalizer.probe.run",
                            lambda cmd: subprocess.CompletedProcess(cmd, 1, "", result_log))
        engine._check_complete("src.m4a", AudioInfo(), engine.FFmpegTools(ffmpeg="ffmpeg"), progress, "out.ogg")
    return _check


def test_unknown_progress_falls_back_to_the_written_file(check):
    check(2.0, [], "time=N/A", "  Duration: 00:00:02.00, start: 0")
    for log in ("  Duration: 00:00:02.00, start: 0", ""):
        with pytest.raises(RuntimeError, match="unvollständig"):
            check(60.0, [], "time=N/A", log)


def test_nothing_is_measured_when_the_source_names_no_length(check, monkeypatch):
    monkeypatch.setattr(engine, "written_duration", lambda *a: pytest.fail("unnötiger Aufruf"))
    check(None, [], "", "")


def test_several_tracks_are_judged_by_the_written_file(check):
    """Ältere FFmpeg-Versionen melden nur, wie weit die kürzeste Spur reicht."""
    check(7.0, [2.0, 7.0], "time=00:00:02.00", "  Duration: 00:00:07.00, start: 0")
    fake = "    x\n  Duration: 09:00:00.00, start: x\n"
    with pytest.raises(RuntimeError, match="lesbar nur 3.00 s"):
        check(7.0, [2.0, 7.0], "time=00:00:03.00", fake + "  Duration: 00:00:03.00, start: 0")


def test_estimated_or_unknown_durations_are_not_compared(run, tmp_path):
    """MP3 ohne Kopfdaten: FFmpeg schätzt die Dauer aus der Bitrate."""
    src = tmp_path / "a.mp3"
    src.write_bytes(b"x")
    warning = "[mp3 @ 0000] Estimating duration from bitrate, this may be inaccurate"
    assert run(src, AudioInfo(duration=60.0), "00:00:40.00", warning).success
    assert run(src, AudioInfo(duration=0.0), "00:00:40.00").success


@pytest.mark.parametrize("declared", [0, 0x7FFFF000, 0x80000000, 0xFFFFFFFF])
def test_streamed_wav_without_a_length_passes(run, tmp_path, declared):
    src = _wav(tmp_path / "a.wav", 5)
    raw = bytearray(src.read_bytes())
    raw[40:44] = struct.pack("<I", declared)
    src.write_bytes(bytes(raw))
    assert run(src, AudioInfo(duration=5.0), "00:00:05.00").success


def test_wrong_byte_rate_or_compressed_wav_passes(run, tmp_path):
    src = _wav(tmp_path / "a.wav", 5)
    raw = bytearray(src.read_bytes())
    raw[28:32] = struct.pack("<I", 100)  # Byterate im Kopf falsch
    src.write_bytes(bytes(raw))
    assert run(src, AudioInfo(duration=5.0), "00:00:05.00").success
    raw[20:22] = struct.pack("<H", 0x55)  # MP3 im WAV-Behälter
    src.write_bytes(bytes(raw))
    assert run(src, AudioInfo(duration=5.0), "00:00:05.00").success


def test_longer_video_is_not_mistaken_for_missing_audio(run, tmp_path):
    src = tmp_path / "a.m4a"
    src.write_bytes(b"x")
    video = "  Stream #0:0(und): Audio: aac\n  Stream #0:1[0x2](und): Video: h264, yuv420p"
    cover = "  Stream #0:0: Audio: aac\n  Stream #0:1: Video: mjpeg, 600x600 (attached pic)"
    tags = "    title           : Video: Estimating duration from bitrate\n  Stream #0:0: Audio: aac"
    assert run(src, AudioInfo(duration=60.0), "00:00:40.00", video).success
    for log in (cover, tags):
        with pytest.raises(RuntimeError, match="unvollständig"):
            run(src, AudioInfo(duration=60.0), "00:00:40.00", log)


def test_a_tag_cannot_shorten_the_duration():
    log = ("Input #0, flac, from 'a.flac':\n  Metadata:\n    Duration: 00:00:01.00, start: x\n"
           "    x\n  Duration: 00:00:02.00, start: x\n  Duration: 00:00:05.00, start: 0.000000\n")
    assert parse_ffmpeg_stream_info(log).duration == 5.0
    longer = log.replace("    Duration: 00:00:01.00", "    Duration: 09:00:00.00")
    assert parse_ffmpeg_stream_info(longer).duration == 5.0


ID3 = b"ID3\4\0\0\0\0\1\0" + bytes([0xFF]) * 128  # 128 Bytes Inhalt
MINUTE = struct.pack(">I", 2297)  # Blöcke zu 1152 Samples bei 44,1 kHz


def _mp3(second=0xFB, third=0x90, fourth=0, gap=32, mark=b"Xing\0\0\0\x0f" + MINUTE):
    return bytes([0xFF, second, third, fourth]) + bytes(gap) + mark + bytes(100)


@pytest.mark.parametrize("ext, head", [
    ("flac", b"fLaC"), ("mp3", _mp3()), ("mp3", _mp3(mark=b"VBRI" + bytes(10) + MINUTE)),
    ("mp3", ID3 + ID3 + bytes(20) + _mp3(mark=b"Info\0\0\0\1" + MINUTE))])
@pytest.mark.parametrize("line", [
    "[mp3 @ 0] Estimating duration from bitrate, this may be inaccurate",
    "    Stream #0:9(und): Video: h264, yuv420p"])
def test_text_from_ffmpeg_cannot_switch_the_check_off(run, tmp_path, ext, head, line):
    """Auch vor "Input #0" kann Fremdes stehen, etwa die Art eines Covers."""
    src = tmp_path / f"a.{ext}"
    src.write_bytes(head)
    log = f"{line}\nInput #0, {ext}, from 'a':\n  Metadata:\n{line}\n  Stream #0:0: Audio: {ext}"
    with pytest.raises(RuntimeError, match="unvollständig"):
        run(src, AudioInfo(duration=60.0), "00:00:40.00", log)


@pytest.mark.parametrize("data, seconds", [
    (_mp3(), 2297 * 1152 / 44100),
    (_mp3(fourth=0xC0, gap=17), 2297 * 1152 / 44100),                 # mono
    (_mp3(0xF3, 0x94, gap=17), 2297 * 576 / 24000),                   # MPEG 2
    (_mp3(0xE3, 0x98, 0xC0, gap=9), 2297 * 576 / 8000),               # MPEG 2.5
    (_mp3(mark=b"Xing\0\0\0\x0e" + MINUTE), None),                    # Zahl fehlt
    (_mp3(mark=b"Xing\0\0\0\x0f" + bytes(4)), None),                  # Zahl ist 0
    (_mp3(mark=b""), None), (_mp3(0xEB), None), (_mp3(0xFD), None), (_mp3(third=0x9C), None),
    (_mp3(mark=b"") + _mp3(), None),                                  # erst im zweiten Block
    (ID3, None), (b"ID3", None), (b"", None), (_mp3()[:50], None)])
def test_mp3_header_names_the_length(tmp_path, data, seconds):
    path = tmp_path / "a.mp3"
    path.write_bytes(data)
    assert probe._mp3_header_duration(str(path)) == seconds


def test_audio_in_a_title_is_not_the_stream():
    log = ("  Metadata:\n    title           : Audio: x, 8000 Hz, mono\n  Duration: 00:00:05.00\n"
           "  Stream #0:0[0x1](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s")
    info = parse_ffmpeg_stream_info(log)
    assert (info.codec_name, info.sample_rate, info.channels) == ("aac", 44100, 2)


def test_duration_in_a_tag_is_ignored():
    log = ("Input #0, mp3, from 'a.mp3':\n  Metadata:\n    comment         : Duration: 1:02:33\n"
           "                    : Duration: 2:00:00\n  Duration: 00:00:05.00, start: 0.000000, bitrate: 128 kb/s\n")
    assert parse_ffmpeg_stream_info(log).duration == 5.0


@pytest.mark.parametrize("wrong_align", [None, 1])
@pytest.mark.parametrize("bits, sample_bytes", [(8, 1), (12, 2), (18, 3), (20, 3), (24, 3), (32, 4)])
def test_every_bit_depth_uses_whole_bytes(tmp_path, bits, sample_bytes, wrong_align):
    rate, seconds = 8000, 5
    size = rate * seconds * sample_bytes
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * sample_bytes, wrong_align or sample_bytes, bits)
    path = tmp_path / "a.wav"
    path.write_bytes(b"RIFF" + struct.pack("<I", 36 + size) + b"WAVEfmt " + struct.pack("<I", 16) + fmt
                     + b"data" + struct.pack("<I", size))
    tools = engine.FFmpegTools(ffmpeg="ffmpeg")
    assert expected_duration(str(path), AudioInfo(), tools, 0.0) == seconds


@pytest.mark.parametrize("tag", [6, 7])
def test_wav_with_a_law_or_mu_law_has_a_known_length(tmp_path, tag):
    fmt = struct.pack("<HHIIHHH", tag, 1, 8000, 8000, 1, 8, 0)
    path = tmp_path / "a.wav"
    path.write_bytes(b"RIFF\0\0\0\0WAVEfmt " + struct.pack("<I", 18) + fmt
                     + b"data" + struct.pack("<I", 24000))
    assert probe.expected_duration(str(path), AudioInfo(), None, 0.0) == 3.0


@pytest.mark.parametrize("size, expected", [(6 * 2 ** 30, 6 * 2 ** 30 / 16000), (0, None)])
def test_rf64_uses_the_long_size(tmp_path, size, expected):
    fmt = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    path = tmp_path / "a.wav"
    path.write_bytes(b"RF64\xff\xff\xff\xffWAVEds64" + struct.pack("<IQQQI", 28, size + 72, size, 0, 0)
                     + b"fmt " + struct.pack("<I", 16) + fmt + b"data\xff\xff\xff\xff")
    assert probe.expected_duration(str(path), AudioInfo(), None, 0.0) == expected


# --------------------------- mit echtem FFmpeg --------------------------- #
def _real_tools():
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    return engine.FFmpegTools(ffmpeg=ffmpeg, ffprobe=shutil.which("ffprobe"))


@pytest.fixture(params=["ffprobe", "nur ffmpeg"])
def tools(request):
    found = _real_tools()
    if request.param == "ffprobe" and not found.has_ffprobe:
        pytest.skip("ffprobe fehlt")
    return found if request.param == "ffprobe" else engine.FFmpegTools(ffmpeg=found.ffmpeg)


PEAK = NormalizeParams(mode=Mode.PEAK)
# Verzeichnis vorn, sonst wäre eine abgeschnittene M4A gar nicht erst lesbar.
M4A = ["-movflags", "+faststart+use_metadata_tags"]


def _noise(tools, path, seconds, *options, rate=44100):
    options = M4A + list(options) if path.suffix == ".m4a" else options
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    f"anoisesrc=d={seconds}:a=0.3:r={rate}", *options, str(path)], check=True)
    return path


def _assert_rejected(tools, full, part):
    """Schneidet ``full`` ab; das Überschreiben muss scheitern und nichts ändern."""
    cut = full.with_name("cut" + full.suffix)
    cut.write_bytes(full.read_bytes()[: int(full.stat().st_size * part)])
    before = cut.read_bytes()
    with pytest.raises(RuntimeError, match="unvollständig"):
        engine.normalize_file(str(cut), str(cut), PEAK, tools)
    assert cut.read_bytes() == before
    assert sorted(os.listdir(full.parent)) == sorted([cut.name, full.name])


@pytest.mark.parametrize("ext", ["wav", "flac", "mp3", "m4a"])
@pytest.mark.parametrize("seconds, part", [(8, 0.5), (8, 0.93), (0.8, 0.5)])
def test_real_ffmpeg_detects_a_truncated_file(tmp_path, tools, ext, seconds, part):
    _assert_rejected(tools, _noise(tools, tmp_path / f"full.{ext}", seconds), part)


FAKE_TAGS = {
    "kurze Dauer": "Duration: 00:00:00.10, start=x",
    "kurze Dauer, eigene Zeile": "x\n  Duration: 00:00:00.10, start=x",
    "Video": "Stream #0:9(und)=Video: h264, yuv420p",
    "Schätzwert": "x\n[mov @ 0] Estimating duration from bitrate=x",
}


@pytest.mark.parametrize("ext", ["m4a", "flac", "mp3"])
@pytest.mark.parametrize("fake", FAKE_TAGS)
def test_fake_tags_do_not_hide_a_truncated_file(tmp_path, tools, ext, fake):
    full = _noise(tools, tmp_path / f"full.{ext}", 4, "-metadata", FAKE_TAGS[fake])
    _assert_rejected(tools, full, 0.5)


def test_fake_long_duration_does_not_fail_a_healthy_m4a(tmp_path, tools):
    src = _noise(tools, tmp_path / "a.m4a", 2, "-metadata", "x\n  Duration: 09:00:00.00, start=x",
                 "-metadata", "title=Duration: 09:00:00")
    assert engine.normalize_file(str(src), str(tmp_path / "out.m4a"), PEAK, tools).success


@pytest.mark.parametrize("ext", ["wav", "flac", "mp3", "m4a", "aac", "ogg", "opus"])
def test_healthy_files_pass_even_when_very_short(tmp_path, tools, ext):
    for seconds, rate in ((0.03, 44100), (0.3, 8000), (0.7, 48000), (3, 44100)):
        src = _noise(tools, tmp_path / f"{seconds}.{ext}", seconds, rate=rate)
        assert engine.normalize_file(str(src), str(tmp_path / f"out.{ext}"), PEAK, tools).success


@pytest.mark.parametrize("ext, options", [
    ("m4a", ["-use_editlist", "0"]),   # Encoder-Vorlauf bleibt hörbar
    ("m4a", ["-c:a", "alac"]),
    ("mp3", ["-write_xing", "0"]),     # keine Angabe zur Länge
    ("mp3", ["-q:a", "3"]),
    ("wav", ["-c:a", "pcm_mulaw"]),
    ("wav", ["-rf64", "always"]),
])
def test_healthy_variants_pass(tmp_path, tools, ext, options):
    src = _noise(tools, tmp_path / f"a.{ext}", 2, *options, rate=8000)
    assert engine.normalize_file(str(src), str(tmp_path / f"out.{ext}"), PEAK, tools).success


@pytest.mark.parametrize("lengths", [(2, 7), (7, 2)])
def test_two_audio_tracks_are_checked_one_by_one(tmp_path, tools, lengths):
    (tmp_path / "src").mkdir()
    src = tmp_path / "src" / "a.m4a"
    inputs = [arg for d in lengths for arg in ("-f", "lavfi", "-i", f"anoisesrc=d={d}:a=0.3")]
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", *inputs, "-map", "0", "-map", "1",
                    *M4A, str(src)], check=True)
    assert engine.normalize_file(str(src), str(tmp_path / "out.m4a"), PEAK, tools).success
    # Hier endet nur die lange Spur zu früh, die kurze ist noch ganz da.
    _assert_rejected(tools, src, 0.8)


def test_a_lost_audio_track_is_an_error(tmp_path, tools):
    """Die zweite Spur beginnt erst hinter dem Schnitt und fehlt danach ganz."""
    (tmp_path / "src").mkdir()
    src = tmp_path / "src" / "a.m4a"
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "anoisesrc=d=8:a=0.3",
                    "-itsoffset", "6", "-f", "lavfi", "-i", "anoisesrc=d=1:a=0.3",
                    "-map", "0", "-map", "1", *M4A, str(src)], check=True)
    assert engine.normalize_file(str(src), str(tmp_path / "out.m4a"), PEAK, tools).success
    _assert_rejected(tools, src, 0.5)


@pytest.mark.parametrize("results, message", [([20.0], "2 Tonspuren, lesbar nur 1"), ([20.0, 0.5], "2.00 s")])
def test_each_track_must_be_in_the_result(monkeypatch, results, message):
    """Auch wenn die längste Spur vollständig ist."""
    lengths = {"src.m4a": [20.0, 2.0], "out.m4a": results}
    monkeypatch.setattr(engine.mp4_length, "audio_seconds", lengths.get)
    with pytest.raises(RuntimeError, match=message):
        engine._check_complete("src.m4a", AudioInfo(), None, "time=00:00:20.00", "out.m4a")


@pytest.mark.parametrize("lengths", [(2, 7), (7, 2)])
def test_two_audio_tracks_converted_to_ogg(tmp_path, tools, lengths):
    src, cut, out = (tmp_path / name for name in ("a.m4a", "cut.m4a", "out.ogg"))
    inputs = [arg for d in lengths for arg in ("-f", "lavfi", "-i", f"anoisesrc=d={d}:a=0.3")]
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", *inputs, "-map", "0", "-map", "1",
                    *M4A, str(src)], check=True)
    assert engine.normalize_file(str(src), str(out), PEAK, tools).success
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-i", str(src), "-map", "0", "-c", "copy", *M4A,
                    "-metadata", "x\n  Duration: 09:00:00.00, start=x", str(cut)], check=True)
    for full in (src, cut):  # ohne und mit einem Tag, der eine Länge vortäuscht
        cut.write_bytes(full.read_bytes()[: int(full.stat().st_size * 0.8)])
        with pytest.raises(RuntimeError, match="unvollständig"):
            engine.normalize_file(str(cut), str(out), PEAK, tools)


@pytest.mark.parametrize("behind", ["APE-Tag", "zweite MP3"])
def test_data_behind_the_audio_does_not_fail_an_mp3(tmp_path, tools, behind):
    """FFmpeg schätzt dann die Dauer aus der Dateigröße und liegt weit daneben."""
    first = _noise(tools, tmp_path / "1.mp3", 6, "-b:a", "64k").read_bytes()
    second = _noise(tools, tmp_path / "2.mp3", 6, "-b:a", "256k").read_bytes()
    ape = b"APETAGEX" + struct.pack("<IIII", 2000, 60000, 1, 0x80000000) + bytes(8)
    src = tmp_path / "a.mp3"
    src.write_bytes(first + (second if behind == "zweite MP3" else bytes(60000 - 32) + ape))
    assert engine.normalize_file(str(src), str(tmp_path / "out.mp3"), PEAK, tools).success


def test_encoder_delay_named_only_in_a_tag_passes(tmp_path, tools):
    """iTunes nennt Vorlauf und Auffüllung in ``iTunSMPB`` statt in einer Schnittliste."""
    smpb = " 00000000 00000840 000001C4 00000000000347FC" + " 00000000" * 8
    src = _noise(tools, tmp_path / "a.m4a", 5, "-use_editlist", "0", "-metadata", f"iTunSMPB={smpb}")
    assert engine.normalize_file(str(src), str(tmp_path / "out.m4a"), PEAK, tools).success


FRAGMENTS = ["-movflags", "+dash+global_sidx+empty_moov+use_metadata_tags", "-frag_duration", "1000000"]


@pytest.mark.parametrize("fake", [None, "Video"])
def test_fragmented_m4a_is_checked_too(tmp_path, tools, fake):
    tags = ["-metadata", FAKE_TAGS[fake]] if fake else []
    (tmp_path / "src").mkdir()
    src = tmp_path / "src" / "a.m4a"
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "anoisesrc=d=8:a=0.3",
                    *tags, *FRAGMENTS, str(src)], check=True)
    assert engine.normalize_file(str(src), str(tmp_path / "out.m4a"), PEAK, tools).success
    _assert_rejected(tools, src, 0.5)


def test_flac_without_a_length_passes(tmp_path, tools):
    """Aus einer Pipe geschrieben: Die Zahl der Samples im Kopf bleibt 0."""
    piped = subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            "anoisesrc=d=3:a=0.3", "-f", "flac", "-"], check=True, stdout=subprocess.PIPE)
    src = tmp_path / "a.flac"
    src.write_bytes(piped.stdout)
    assert engine.normalize_file(str(src), str(tmp_path / "out.flac"), PEAK, tools).success


def test_longer_video_in_ogg_passes(tmp_path, tools):
    src = tmp_path / "a.ogg"
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "anoisesrc=d=2:a=0.3",
                    "-f", "lavfi", "-i", "testsrc=d=5:s=64x64:r=5", "-c:v", "libtheora", str(src)], check=True)
    assert engine.normalize_file(str(src), str(tmp_path / "out.ogg"), PEAK, tools).success
