import struct
import subprocess

import pytest

from audionormalizer import engine
from audionormalizer.ffmpeg_locator import FFmpegTools
from audionormalizer.measure import (
    measure_sample_peak, parse_loudnorm_json, parse_volumedetect,
)
from audionormalizer.models import Mode, NormalizeParams


LOUDNORM_STDERR = """
[Parsed_loudnorm_0 @ 0000]
{
	"input_i" : "-18.52",
	"input_tp" : "-2.10",
	"input_lra" : "7.30",
	"input_thresh" : "-28.90",
	"output_i" : "-24.00",
	"target_offset" : "0.00"
}
"""

VOLUMEDETECT_STDERR = """
[Parsed_volumedetect_0 @ 0000] n_samples: 123456
[Parsed_volumedetect_0 @ 0000] mean_volume: -21.3 dB
[Parsed_volumedetect_0 @ 0000] max_volume: -4.7 dB
[Parsed_volumedetect_0 @ 0000] histogram_0db: 1
"""


def test_parse_loudnorm_json_ok():
    m = parse_loudnorm_json(LOUDNORM_STDERR)
    assert m.lufs == pytest.approx(-18.52)
    assert m.true_peak == pytest.approx(-2.10)


def test_parse_loudnorm_json_missing_block_raises():
    with pytest.raises(ValueError):
        parse_loudnorm_json("kein json hier")


def test_parse_loudnorm_silence_sentinel_becomes_none():
    silent = '{ "input_i" : "-120.00", "input_tp" : "-120.00" }'
    with pytest.raises(ValueError):
        parse_loudnorm_json(silent)


def test_parse_loudnorm_ignores_foreign_brace_block():
    """Ein anderer ``{...}``-Block auf stderr darf die Messung nicht kapern."""
    noisy = '[matroska @ 0] { "codec" : "flac" }\n' + LOUDNORM_STDERR
    m = parse_loudnorm_json(noisy)
    assert m.lufs == pytest.approx(-18.52)


def test_parse_loudnorm_takes_last_measurement_block():
    """Bei zwei Messblöcken (z.B. mehrere Filter) zählt der letzte."""
    first = '{ "input_i" : "-30.00", "input_tp" : "-9.00" }'
    m = parse_loudnorm_json(first + "\n" + LOUDNORM_STDERR)
    assert m.lufs == pytest.approx(-18.52)


def test_parse_volumedetect_ok():
    assert parse_volumedetect(VOLUMEDETECT_STDERR) == pytest.approx(-4.7)


def test_parse_volumedetect_positive_value():
    assert parse_volumedetect("max_volume: 0.0 dB") == pytest.approx(0.0)


def test_parse_volumedetect_missing_raises():
    with pytest.raises(ValueError):
        parse_volumedetect("nichts")


# --------------------------- mit echtem FFmpeg --------------------------- #
@pytest.fixture
def tools():
    return FFmpegTools(ffmpeg=pytest.importorskip("imageio_ffmpeg").get_ffmpeg_exe())


def _tone(tools, path, peak_db, *options):
    """Sinuston mit der gewünschten Spitze (der Filter ``sine`` liefert -18,06 dB)."""
    subprocess.run([tools.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "sine=frequency=441:duration=1", "-af", f"volume={peak_db + 18.06}dB",
                    *options, str(path)], check=True)
    return str(path)


@pytest.mark.parametrize("codec", ["pcm_f32le", "pcm_f64le"])
def test_sample_peak_of_float_wav_above_zero(tools, tmp_path, codec):
    src = _tone(tools, tmp_path / "a.wav", 6, "-c:a", codec)
    assert measure_sample_peak(src, tools) == pytest.approx(6, abs=0.1)


def test_float_wav_above_zero_is_not_clipped(tools, tmp_path):
    src, out = _tone(tools, tmp_path / "a.wav", 6, "-c:a", "pcm_f32le"), str(tmp_path / "b.wav")
    params = NormalizeParams(mode=Mode.PEAK, target_peak=-3.0)
    assert engine.normalize_file(src, out, params, tools).applied_gain_db == pytest.approx(-9, abs=0.1)
    assert measure_sample_peak(out, tools) == pytest.approx(-3, abs=0.1)


def test_float_wav_with_an_infinite_sample_falls_back(tools, tmp_path):
    data = struct.pack("<800f", *[0.5, float("inf")] * 400)
    fmt = struct.pack("<HHIIHH", 3, 1, 8000, 32000, 4, 32)
    src = tmp_path / "a.wav"
    src.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<I", 16)
                    + fmt + b"data" + struct.pack("<I", len(data)) + data)
    assert measure_sample_peak(str(src), tools) == 0.0


def test_silent_float_wav_keeps_a_finite_peak(tools, tmp_path):
    src = _tone(tools, tmp_path / "a.wav", -400, "-c:a", "pcm_f32le")
    assert measure_sample_peak(src, tools) == pytest.approx(-91)


def test_sample_peak_of_loud_mp3_stays_at_zero(tools, tmp_path):
    """Sonst kämen laute MP3 bis zu 2 dB leiser heraus als bisher."""
    src = _tone(tools, tmp_path / "a.mp3", 1, "-c:a", "libmp3lame", "-b:a", "320k")
    assert measure_sample_peak(src, tools) == 0.0
