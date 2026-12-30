"""ALAC in M4A mit echtem FFmpeg: Codec, Bittiefe, Länge, Tags und Cover bleiben."""
import re
import shutil
import subprocess

import pytest

from audionormalizer import engine
from audionormalizer.ffmpeg_locator import FFmpegTools
from audionormalizer.models import Mode, NormalizeParams
from audionormalizer.probe import probe


@pytest.fixture(params=["ohne ffprobe", "mit ffprobe"])
def tools(request):
    imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
    ffprobe = shutil.which("ffprobe") if request.param == "mit ffprobe" else None
    if request.param == "mit ffprobe" and not ffprobe:
        pytest.skip("ffprobe fehlt")
    return FFmpegTools(ffmpeg=imageio_ffmpeg.get_ffmpeg_exe(), ffprobe=ffprobe)


def _ffmpeg(tools, *args):
    return subprocess.run([tools.ffmpeg, "-hide_banner", "-nostdin", *args],
                          check=True, capture_output=True).stdout


def _alac_with_cover(tools, folder, sample_fmt):
    tone, cover, src = folder / "ton.wav", folder / "cover.png", folder / "quelle.m4a"
    _ffmpeg(tools, "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
            "-ac", "2", "-c:a", "pcm_s24le", str(tone))
    _ffmpeg(tools, "-f", "lavfi", "-i", "color=red:size=64x64", "-frames:v", "1", str(cover))
    _ffmpeg(tools, "-i", str(tone), "-i", str(cover), "-map", "0:a", "-map", "1:v",
            "-c:a", "alac", "-sample_fmt", sample_fmt, "-c:v", "copy",
            "-disposition:v:0", "attached_pic", "-metadata", "title=Mein Titel",
            "-metadata", "artist=Künstlerin", "-metadata", "album=Album", str(src))
    return src


def _tags(tools, path):
    text = _ffmpeg(tools, "-i", str(path), "-f", "ffmetadata", "-").decode("utf-8")
    return dict(re.findall(r"^(title|artist|album)=(.*?)\r?$", text, re.MULTILINE))


def _cover(tools, path):
    return _ffmpeg(tools, "-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "image2pipe", "-")


@pytest.mark.parametrize("sample_fmt, bits", [("s16p", 16), ("s32p", 24)])
def test_alac_survives_normalization(tools, tmp_path, sample_fmt, bits):
    src = _alac_with_cover(tools, tmp_path, sample_fmt)
    out = tmp_path / "ergebnis.m4a"
    before = probe(str(src), tools)
    assert (before.codec_name, before.bits_per_sample) == ("alac", bits)

    result = engine.normalize_file(str(src), str(out), NormalizeParams(mode=Mode.PEAK), tools)

    assert result.success
    after = probe(str(out), tools)
    assert (after.codec_name, after.bits_per_sample) == ("alac", bits)
    assert (after.sample_rate, after.channels) == (before.sample_rate, before.channels)
    assert after.duration == pytest.approx(before.duration, abs=0.01)
    assert _tags(tools, out) == _tags(tools, src) == {
        "title": "Mein Titel", "artist": "Künstlerin", "album": "Album"}
    assert _cover(tools, out) == _cover(tools, src) != b""
