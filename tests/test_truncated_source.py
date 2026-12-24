"""Abgeschnittene Quellen: FFmpeg meldet sie als Erfolg, die App darf das nicht."""
import os
import shutil
import struct
import subprocess

import pytest

from audionormalizer import engine
from audionormalizer.models import AudioInfo, Mode, NormalizeParams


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
    assert run(src, AudioInfo(duration=3600.4), "01:00:00.02").success
    assert run(_wav(tmp_path / "a.wav", 5), AudioInfo(duration=5.0), "00:00:05.00").success


def test_estimated_or_unknown_durations_are_not_compared(run, tmp_path):
    """MP3 ohne Kopfdaten: FFmpeg schätzt die Dauer aus der Bitrate."""
    src = tmp_path / "a.mp3"
    src.write_bytes(b"x")
    warning = "Estimating duration from bitrate, this may be inaccurate"
    assert run(src, AudioInfo(duration=60.0), "00:00:40.00", warning).success
    assert run(src, AudioInfo(duration=0.0), "00:00:40.00").success
    assert run(src, AudioInfo(duration=60.0), "N/A").success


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
    video = "Stream #0:0: Audio: aac\n  Stream #0:1: Video: h264, yuv420p"
    cover = "Stream #0:0: Audio: aac\n  Stream #0:1: Video: mjpeg, 600x600 (attached pic)"
    assert run(src, AudioInfo(duration=60.0), "00:00:40.00", video).success
    with pytest.raises(RuntimeError, match="unvollständig"):
        run(src, AudioInfo(duration=60.0), "00:00:40.00", cover)


# --------------------------- mit echtem FFmpeg --------------------------- #
def _real_tools():
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    return engine.FFmpegTools(ffmpeg=ffmpeg, ffprobe=shutil.which("ffprobe"))


@pytest.mark.parametrize("ext", ["wav", "flac", "mp3"])
@pytest.mark.parametrize("use_ffprobe", [True, False])
def test_real_ffmpeg_detects_a_truncated_file(tmp_path, ext, use_ffprobe):
    tools = _real_tools()
    if not use_ffprobe:
        tools = engine.FFmpegTools(ffmpeg=tools.ffmpeg)
    full = tmp_path / f"full.{ext}"
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "anoisesrc=d=8:a=0.3:r=44100", str(full)], check=True)
    params = NormalizeParams(mode=Mode.PEAK)
    out = tmp_path / f"out.{ext}"
    assert engine.normalize_file(str(full), str(out), params, tools).success

    half = tmp_path / f"half.{ext}"
    half.write_bytes(full.read_bytes()[: full.stat().st_size // 2])
    before = half.read_bytes()
    with pytest.raises(RuntimeError, match="unvollständig"):
        engine.normalize_file(str(half), str(half), params, tools)
    assert half.read_bytes() == before
