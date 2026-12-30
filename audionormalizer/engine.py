"""Kern-Engine der Normalisierung.

Die Gain-Berechnung und Modus-Entscheidung sind reine Funktionen (ohne I/O),
damit sie exakt gegen die bisherige Semantik unit-getestet werden können. Die
eigentliche Datei-Verarbeitung schreibt **atomar** (Temp-Datei + ``os.replace``)
– das verhindert In-Place-Korruption (Ziel == Quelle) und halbfertige Dateien
bei Abbruch/Fehler.

Philosophie (unverändert ggü. v1): **lineare Verstärkung, keine Kompression** –
die Dynamik bleibt zu 100 % erhalten. Ein True-Peak-Limit dient nur als
Clipping-Schutz, indem der Gain gedeckelt wird (nicht durch einen Limiter).
"""
from __future__ import annotations

import os
import re
import threading
import uuid
from typing import List, Optional

from .ffmpeg_locator import FFmpegTools
from .models import (
    LOSSLESS_EXTS, AudioInfo, FileResult, Measurement, Mode, NormalizeParams,
)
from .probe import expected_duration, probe, written_duration
from .procutil import CancelledError, run_cancellable
from . import backups, mp4_length
from . import measure as _measure


# --------------------------------------------------------------------------- #
# Reine Berechnungs-Logik (kein I/O – voll testbar)
# --------------------------------------------------------------------------- #
def decide_actual_mode(params: NormalizeParams, measured_lufs: Optional[float]) -> str:
    """Bestimmt das tatsächlich angewandte Verfahren ("Peak"/"Loudness").

    Semantik exakt wie v1:
    - Loudness-Modus  -> immer "Loudness"
    - Peak-Modus      -> immer "Peak"
    - Hybrid-Modus    -> Abweichung von der Referenz >= max. Abweichung
                         => "Loudness" (Ausreißer angleichen),
                         sonst         => "Peak" (Dynamik im Album bewahren).
      Fehlt die Messung, wird auf "Loudness" zurückgefallen.
    """
    if params.mode is Mode.LOUDNESS:
        return "Loudness"
    if params.mode is Mode.PEAK:
        return "Peak"
    # Hybrid:
    if measured_lufs is None or params.ref_lufs is None:
        return "Loudness"
    deviation = abs(measured_lufs - params.ref_lufs)
    return "Loudness" if deviation >= params.target_dev else "Peak"


def compute_loudness_gain(params: NormalizeParams, m: Measurement) -> float:
    """Linearer Gain für Loudness-Normalisierung, gedeckelt durch True-Peak-Limit.

    ``gain = ziel_lufs - gemessene_lufs`` und ``max_gain = tp_limit - true_peak``;
    angewandt wird das Minimum (nie Übersteuerung, nie Kompression).
    """
    if m.lufs is None:
        raise ValueError("Loudness-Gain benötigt eine LUFS-Messung.")
    actual_target_lufs = params.ref_lufs if params.mode is Mode.HYBRID else params.target_lufs
    if actual_target_lufs is None:
        actual_target_lufs = params.target_lufs
    tp_limit = min(params.target_tp, params.target_peak) if params.mode is Mode.HYBRID else params.target_tp

    gain = actual_target_lufs - m.lufs
    if m.true_peak is not None:
        max_allowed_gain = tp_limit - m.true_peak
        gain = min(gain, max_allowed_gain)
    return gain


def compute_peak_gain(params: NormalizeParams, sample_peak: float) -> float:
    """Linearer Gain für Peak-Normalisierung (Sample-Peak auf Ziel-Peak)."""
    return params.target_peak - sample_peak


# Container, die ein eingebettetes Cover als Bild-Stream (attached_pic) tragen.
_COVER_IMAGE_EXTS = (".mp3", ".flac", ".m4a", ".aac", ".mp4")


def build_map_args(output_ext: str) -> List[str]:
    """Explizites Stream-Mapping.

    Ohne explizites Mapping wählt FFmpeg automatisch Audio + Cover-Bild – das
    crasht aber bei Opus/M4A und macht aus dem Cover bei OGG ein Theora-Video.
    Daher: Cover-Bild nur in Container kopieren, die es als attached_pic halten;
    sonst ausschließlich Audio mappen (Cover wird verworfen, kein Crash).

    ``0:v?`` ist optional – Dateien ohne Cover (z.B. reine WAV) funktionieren so
    unverändert.
    """
    ext = output_ext.lower()
    if ext in _COVER_IMAGE_EXTS:
        # -c:v copy übernimmt die attached_pic-Disposition vom Input; ein
        # explizites -disposition würde bei Dateien OHNE Cover crashen.
        return ["-map", "0:a", "-map", "0:v?", "-c:v", "copy"]
    return ["-map", "0:a"]


# --------------------------------------------------------------------------- #
# Codec-/Format-Argumente (formattreue Ausgabe)
# --------------------------------------------------------------------------- #
# Rekordbox-Limits: max. 24-bit Integer, max. 96 kHz Samplerate.
_REKORDBOX_MAX_SR = 96000


def _pcm_codec(bits: int, sample_fmt: str, rekordbox: bool) -> Optional[str]:
    sfmt = (sample_fmt or "").lower()
    if rekordbox:
        # Rekordbox akzeptiert nur 16-/24-bit Integer-PCM (kein f32/u8/s32).
        if bits >= 24:
            return "pcm_s24le"
        if bits >= 16:
            return "pcm_s16le"
        if "s32" in sfmt or "flt" in sfmt or "s24" in sfmt:
            return "pcm_s24le"
        return "pcm_s16le"
    if bits >= 32:
        return "pcm_f32le" if "flt" in sfmt else "pcm_s32le"
    if bits >= 24:
        return "pcm_s24le"
    if bits >= 16:
        return "pcm_s16le"
    if bits > 0:
        return "pcm_u8"
    if "s16" in sfmt:
        return "pcm_s16le"
    if "s32" in sfmt:
        return "pcm_s32le"
    if "flt" in sfmt:
        return "pcm_f32le"
    return None


def build_codec_args(output_ext: str, info: Optional[AudioInfo], dither: bool,
                     rekordbox: bool = True) -> List[str]:
    """Baut die FFmpeg-Codec-Argumente passend zum Ziel-Container.

    Verlustfreie Ziele (wav/flac, m4a bei ALAC-Quelle) übernehmen SR/Kanäle/
    Bittiefe der Quelle.
    Verlustbehaftete Ziele übernehmen die Quell-Bitrate, sonst sinnvolle
    Defaults.

    Mit ``rekordbox=True`` (Default) werden WAV/FLAC Rekordbox-kompatibel
    erzeugt: max. 24-bit Integer, max. 96 kHz, Standard-RIFF-WAV (kein RF64).
    """
    ext = output_ext.lower()
    args: List[str] = []
    info = info or AudioInfo()
    ch = info.channels or 0
    bps = info.bits_per_sample or 0
    sfmt = info.sample_fmt or ""
    src_br = info.bit_rate or 0
    sr = info.sample_rate or 0
    out_sr = min(sr, _REKORDBOX_MAX_SR) if (rekordbox and sr) else sr

    def _common_rate_chan():
        out = []
        if out_sr:
            out += ["-ar", str(out_sr)]
        if ch:
            out += ["-ac", str(ch)]
        return out

    if ext == ".wav":
        codec = _pcm_codec(bps, sfmt, rekordbox) or "pcm_s24le"
        args += ["-c:a", codec]
        args += _common_rate_chan()
        if dither and codec == "pcm_s16le":
            args += ["-dither_method", "triangular_hp"]
        if rekordbox:
            # Standard-RIFF-WAV erzwingen (kein RF64) für Rekordbox.
            args += ["-rf64", "never"]
    elif ext == ".flac":
        args += ["-c:a", "flac"]
        args += _common_rate_chan()
        if bps >= 24 or (bps == 0 and ("s32" in sfmt or "s24" in sfmt or "flt" in sfmt)):
            args += ["-sample_fmt", "s32"]   # 24-bit-FLAC-Output
        else:
            args += ["-sample_fmt", "s16"]
            if dither:
                args += ["-dither_method", "triangular_hp"]
    elif ext == ".mp3":
        args += ["-c:a", "libmp3lame"]
        args += _common_rate_chan()
        args += (["-b:a", str(src_br)] if src_br else ["-q:a", "0"])
    elif ext == ".m4a" and info.codec_name == "alac":
        # M4A trägt AAC oder ALAC: Eine verlustfreie Quelle bleibt verlustfrei.
        args += ["-c:a", "alac"]
        args += _common_rate_chan()
        if bps > 16:
            args += ["-sample_fmt", "s32p"]  # der ALAC-Encoder schreibt daraus 24 bit
        else:
            args += ["-sample_fmt", "s16p"]
            if dither:
                args += ["-dither_method", "triangular_hp"]
    elif ext in (".m4a", ".aac"):
        args += ["-c:a", "aac"]
        args += _common_rate_chan()
        args += ["-b:a", str(src_br) if src_br else "256000"]
    elif ext == ".ogg":
        args += ["-c:a", "libvorbis"]
        args += _common_rate_chan()
        args += (["-b:a", str(src_br)] if src_br else ["-q:a", "6"])
    elif ext == ".opus":
        # libopus akzeptiert nur 48/24/16/12/8 kHz -> Quell-SR NICHT erzwingen,
        # FFmpeg resampled automatisch auf 48 kHz.
        args += ["-c:a", "libopus"]
        if ch:
            args += ["-ac", str(ch)]
        args += ["-b:a", str(src_br) if src_br else "192000"]
    return args


def build_metadata_args(output_ext: str, track_num: str, rekordbox: bool = True) -> List[str]:
    """Metadaten-Argumente. Bei WAV im Rekordbox-Modus werden Quell-Metadaten
    komplett entfernt (``-map_metadata -1``), um problematische RIFF-Chunks zu
    vermeiden; ansonsten bleiben Tags + Cover erhalten (``-map_metadata 0``).
    Der Track-Indikator (0=Peak, 1=Loudness) wird immer gesetzt.
    """
    if output_ext.lower() == ".wav" and rekordbox:
        base = ["-map_metadata", "-1"]
    else:
        base = ["-map_metadata", "0"]
    return base + ["-metadata", f"track={track_num}"]


# --------------------------------------------------------------------------- #
# Datei-Verarbeitung (I/O, atomar, abbrechbar)
# --------------------------------------------------------------------------- #
def _run_ffmpeg(cmd: List[str], cancel: Optional[threading.Event]) -> str:
    """Führt FFmpeg aus, abbrechbar via ``cancel``-Event. Gibt stderr zurück."""
    rc, _out, stderr = run_cancellable(cmd, cancel)
    if rc != 0:
        raise RuntimeError(
            f"FFmpeg-Fehler (Exit {rc}):\n{(stderr or '').strip()[-2000:]}"
        )
    return stderr


# Marker der atomaren Temp-Dateien. Sie MÜSSEN die echte Endung tragen (sonst
# erkennt FFmpeg das Output-Format nicht) – dadurch sähen sie nach einem
# Absturz aber wie normale Audiodateien aus und würden beim nächsten Lauf
# erneut normalisiert. Der führende Punkt hält sie aus der Sammlung heraus
# (siehe ``batch.collect_audio_files``).
TEMP_MARKER = ".part"


def build_temp_path(output_path: str) -> str:
    """Pfad der atomaren Temp-Datei im Zielordner (versteckt + eindeutig)."""
    out_dir = os.path.dirname(output_path) or os.path.dirname(os.path.abspath(output_path))
    base = os.path.basename(output_path)
    ext = os.path.splitext(output_path)[1].lower()
    return os.path.join(out_dir, f".{base}.{uuid.uuid4().hex[:8]}{TEMP_MARKER}{ext}")


# Fehlt am Ende mehr als erlaubt, war die Quelle abgeschnitten.
#
# FFmpeg nennt Zeiten auf 0,01 s genau, und mancher WAV-Kopf zählt ein paar Bytes
# zu viel: dafür die feste Reserve.
#
# Verlustbehaftete Formate arbeiten mit ganzen Blöcken. Der Encoder stellt Stille
# voran und füllt den letzten Block auf; die Quelle zählt beides je nach Datei mit,
# FFmpeg schneidet es ab. Bei AAC sind das üblich 2112 Samples Vorlauf plus bis zu
# 1023 am Ende, bei HE-AAC mit doppelt so langen Blöcken rund das Doppelte. Vier
# HE-AAC-Blöcke zu 2048 decken das. HE-AAC gibt es erst ab etwa 22 kHz, darunter
# genügt die Obergrenze: 3135 Samples sind bei 8 kHz 0,39 s.
_MISSING_SECONDS = 0.05
_MISSING_SAMPLES_LOSSY = 4 * 2048
_MISSING_SECONDS_MAX = 0.45

_RE_TIME = re.compile(r"\btime=(?:(\d+):(\d+):(\d+(?:\.\d+)?)|N/A)")


def _written_seconds(ffmpeg_log: str) -> Optional[float]:
    """Länge des geschriebenen Ergebnisses laut letzter Fortschrittszeile."""
    times = _RE_TIME.findall(ffmpeg_log or "")
    if not times or not times[-1][0]:
        return None
    h, m, s = times[-1]
    return int(h) * 3600 + int(m) * 60 + float(s)


def _allowed_missing(file_path: str, info: AudioInfo) -> float:
    """Sekunden, die auch bei einer heilen Quelle fehlen dürfen."""
    if file_path.lower().endswith(LOSSLESS_EXTS):
        return _MISSING_SECONDS
    return min(_MISSING_SECONDS + _MISSING_SAMPLES_LOSSY / (info.sample_rate or 44100),
               _MISSING_SECONDS_MAX)


def _check_complete(file_path: str, info: AudioInfo, tools: FFmpegTools,
                    ffmpeg_log: str, result_path: str) -> None:
    """Wirft, wenn das Ergebnis kürzer ist, als die Quelle angibt.

    FFmpeg selbst meldet abgeschnittene Dateien meist als Erfolg (Exit 0).
    """
    allowed = _allowed_missing(file_path, info)
    declared = mp4_length.audio_seconds(file_path)
    results = mp4_length.audio_seconds(result_path)
    if declared and results:  # M4A nach M4A: jede Tonspur für sich
        if len(results) < len(declared):
            raise RuntimeError(
                f"Quelle unvollständig: laut Dateikopf {len(declared)} Tonspuren, lesbar nur "
                f"{len(results)}. Die Datei wurde nicht verändert."
            )
        pairs = list(zip(declared, results))
    else:
        written = _written_seconds(ffmpeg_log)
        expected = expected_duration(file_path, info, tools, (written or 0.0) + allowed)
        if expected is not None and (written is None or len(declared) > 1):
            # "time=N/A", oder mehrere Spuren: Da melden ältere Versionen nur, wie
            # weit die kürzeste reicht. Dann entscheidet die geschriebene Datei.
            written = written_duration(result_path, tools)
        pairs = [(expected, written)]
    for expected, written in pairs:
        if expected is not None and expected - written > allowed:
            raise RuntimeError(
                f"Quelle unvollständig: laut Dateikopf {expected:.2f} s, lesbar nur "
                f"{written:.2f} s. Die Datei wurde nicht verändert."
            )


def normalize_file(
    file_path: str,
    output_path: str,
    params: NormalizeParams,
    tools: FFmpegTools,
    measurement: Optional[Measurement] = None,
    cancel: Optional[threading.Event] = None,
    backup_path: Optional[str] = None,
) -> FileResult:
    """Normalisiert eine Datei und schreibt das Ergebnis atomar nach ``output_path``.

    Ist ``backup_path`` gesetzt (Überschreiben-Modus), wird die Originaldatei
    vor der Verarbeitung dorthin gesichert, bei belegtem Namen unter einem
    neuen (siehe ``backups``). Da ``output_path`` dann == ``file_path``
    ist, schützt das atomare Temp+Replace die Originaldatei während des Laufs.
    """
    result = FileResult(input_path=file_path, output_path=output_path)

    if cancel is not None and cancel.is_set():
        raise CancelledError()

    # Backup VOR jeglicher Verarbeitung; ein vorhandenes wird nie überschrieben.
    secured = backups.secure_original(file_path, backup_path) if backup_path else None

    out_dir = os.path.dirname(output_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    info = probe(file_path, tools)
    ext = os.path.splitext(output_path)[1].lower()
    codec_args = build_codec_args(ext, info, params.dither, params.rekordbox)

    actual_mode = decide_actual_mode(params, measurement.lufs if measurement else None)
    result.mode_used = actual_mode
    track_num = "0" if actual_mode == "Peak" else "1"

    if actual_mode == "Peak":
        sample_peak = _measure.measure_sample_peak(file_path, tools, cancel)
        result.measurement = Measurement(sample_peak=sample_peak)
        gain = compute_peak_gain(params, sample_peak)
    else:
        m = measurement
        if m is None or m.lufs is None or m.true_peak is None:
            m = _measure.measure_loudness(file_path, tools, cancel)
        result.measurement = m
        gain = compute_loudness_gain(params, m)

    result.applied_gain_db = gain

    # Atomar schreiben: erst in Temp-Datei im Zielordner, dann umbenennen.
    tmp_path = build_temp_path(output_path)
    map_args = build_map_args(ext)
    metadata_args = build_metadata_args(ext, track_num, params.rekordbox)
    cmd = [
        tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-i", file_path,
        "-af", f"volume={gain}dB",
    ] + map_args + codec_args + metadata_args + [tmp_path]
    try:
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        log = _run_ffmpeg(cmd, cancel)
        _check_complete(file_path, info, tools, log, tmp_path)
        if secured:
            backups.remember_result(tmp_path, secured)
            backups.ensure_unchanged(file_path, secured)
        os.replace(tmp_path, output_path)
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

    result.success = True
    return result
