"""Ermittelt Quell-Stream-Parameter (Codec, SR, Kanäle, Bittiefe).

Primärpfad ist das Parsen von ``ffmpeg -i`` – das funktioniert mit JEDER
FFmpeg-Binary, auch wenn ffprobe (z.B. im gebündelten Build) fehlt. Ist
ffprobe vorhanden, wird sein präziseres JSON bevorzugt.
"""
from __future__ import annotations

import json
import os
import re
import struct
from typing import List, Optional

from . import mp4_length
from .ffmpeg_locator import FFmpegTools
from .models import AudioInfo
from .procutil import run

# Kanal-Layout-Namen -> Kanalzahl.
_LAYOUT_CHANNELS = {
    "mono": 1, "stereo": 2, "2.1": 3, "3.0": 3, "quad": 4, "4.0": 4,
    "5.0": 5, "5.1": 6, "6.1": 7, "7.1": 8, "downmix": 2,
}

_RE_HZ = re.compile(r"(\d+)\s*Hz")
_RE_KBPS = re.compile(r"(\d+)\s*kb/s")
_RE_BITS = re.compile(r"\((\d+)\s*bit\)")
_RE_NCHAN = re.compile(r"(\d+)\s*channels?")
# FFmpeg rückt die echte Zeile um genau zwei Zeichen ein, Tags weiter.
_RE_DURATION = re.compile(r"^  Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", re.MULTILINE)
# Nicht jede Zeile mit "Audio:": Das kann auch im Titel stehen.
_RE_AUDIO_LINE = re.compile(r"\s*Stream #\d+:\d+.*?: Audio:")
# Sample-Format-Tokens, die FFmpeg in der Stream-Zeile listet.
_SAMPLE_FMTS = ("u8", "s16", "s32", "s64", "flt", "dbl",
                "u8p", "s16p", "s32p", "s64p", "fltp", "dblp")


def _bits_from_sample_fmt(sfmt: str) -> int:
    sfmt = sfmt.lower()
    if "u8" in sfmt:
        return 8
    if "s16" in sfmt:
        return 16
    if "s32" in sfmt:
        return 32
    if "s64" in sfmt or "dbl" in sfmt:
        return 64
    if "flt" in sfmt:
        return 32
    return 0


def _durations(stderr: str) -> List[float]:
    """Alle Längenangaben. Ein Tag mit Zeilenumbruch kann weitere vortäuschen."""
    return [int(h) * 3600 + int(m) * 60 + float(s) for h, m, s in _RE_DURATION.findall(stderr)]


def written_duration(file_path: str, tools: FFmpegTools) -> float:
    """Länge einer geschriebenen Datei. Im Zweifel die kürzeste Angabe: Tags der
    Quelle stehen auch im Ergebnis und dürfen es nicht vollständig aussehen lassen.
    """
    log = run([tools.ffmpeg, "-hide_banner", "-nostdin", "-i", file_path]).stderr or ""
    return min(_durations(log), default=0.0)


def parse_ffmpeg_stream_info(stderr: str) -> AudioInfo:
    """Parst die erste Audio-Stream-Zeile aus ``ffmpeg -i``-stderr."""
    codec = ""
    channels = 0
    sample_rate = 0
    bits = 0
    sample_fmt = ""
    bit_rate = 0

    # Bei der Quelle zählt die längste Angabe, damit ein Tag eine abgeschnittene
    # Datei nicht als vollständig ausgibt.
    duration = max(_durations(stderr), default=0.0)

    for line in stderr.splitlines():
        if not _RE_AUDIO_LINE.match(line):
            continue
        after = line.split("Audio:", 1)[1].strip()
        # Codec ist das erste Token bis Leerzeichen, Komma oder Klammer.
        codec = re.split(r"[\s,(]", after, maxsplit=1)[0]

        hz = _RE_HZ.search(line)
        if hz:
            sample_rate = int(hz.group(1))

        # Kanäle: erst benannte Layouts, dann "N channels".
        for name, ch in _LAYOUT_CHANNELS.items():
            if re.search(rf"\b{re.escape(name)}\b", line):
                channels = ch
                break
        if not channels:
            nch = _RE_NCHAN.search(line)
            if nch:
                channels = int(nch.group(1))

        # Sample-Format: nach Codec/SR/Layout getrennt durch Kommata.
        for part in (p.strip() for p in after.split(",")):
            token = part.split()[0] if part.split() else ""
            if token in _SAMPLE_FMTS:
                sample_fmt = token
                break

        bm = _RE_BITS.search(line)
        if bm:
            bits = int(bm.group(1))
        elif sample_fmt:
            bits = _bits_from_sample_fmt(sample_fmt)

        kb = _RE_KBPS.search(line)
        if kb:
            bit_rate = int(kb.group(1)) * 1000
        break

    return AudioInfo(
        codec_name=codec, channels=channels, sample_rate=sample_rate,
        bits_per_sample=bits, sample_fmt=sample_fmt, bit_rate=bit_rate,
        duration=duration,
    )


def _parse_ffprobe_json(stdout: str) -> Optional[AudioInfo]:
    try:
        data = json.loads(stdout or "{}")
    except json.JSONDecodeError:
        return None
    streams = data.get("streams") or []
    if not streams:
        return None
    s = streams[0]

    def _int(x, default=0):
        try:
            return int(x)
        except (TypeError, ValueError):
            return default

    def _float(x, default=0.0):
        try:
            return float(x)
        except (TypeError, ValueError):
            return default

    sfmt = (s.get("sample_fmt") or "").lower()
    # bits_per_sample ist bei FLAC/ALAC oft 0; bits_per_raw_sample trägt dann
    # die echte Bittiefe (z.B. 24). Sample-Format ist nur die letzte Reserve.
    bits = (_int(s.get("bits_per_sample"), 0)
            or _int(s.get("bits_per_raw_sample"), 0)
            or _bits_from_sample_fmt(sfmt))
    return AudioInfo(
        codec_name=s.get("codec_name") or "",
        channels=_int(s.get("channels")),
        sample_rate=_int(s.get("sample_rate")),
        bits_per_sample=bits,
        sample_fmt=sfmt,
        bit_rate=_int(s.get("bit_rate")),
        duration=_float(s.get("duration")),
    )


def probe(file_path: str, tools: FFmpegTools) -> AudioInfo:
    """Ermittelt die Audio-Parameter einer Datei (ffprobe bevorzugt)."""
    if tools.has_ffprobe:
        try:
            res = run([
                tools.ffprobe, "-v", "error", "-select_streams", "a:0",
                "-show_entries",
                "stream=codec_name,channels,sample_rate,bits_per_sample,"
                "bits_per_raw_sample,sample_fmt,bit_rate,duration",
                "-of", "json", file_path,
            ])
            if res.returncode == 0:
                info = _parse_ffprobe_json(res.stdout)
                if info:
                    return info
        except Exception:
            pass

    # Fallback / Primärpfad ohne ffprobe: ffmpeg -i parsen.
    try:
        res = run([tools.ffmpeg, "-hide_banner", "-nostdin", "-i", file_path])
        # ffmpeg ohne Output-Datei liefert Exit != 0, aber die Stream-Infos
        # stehen trotzdem auf stderr.
        return parse_ffmpeg_stream_info(res.stderr or "")
    except Exception:
        return AudioInfo()


# FFmpeg schreibt das, wenn der Datei verlässliche Angaben zur Länge fehlen
# (z.B. MP3 ohne Xing-Kopf). Bei variabler Bitrate liegt es weit daneben.
_RE_ESTIMATED = re.compile(r"^\[[^\n]*\] Estimating duration from bitrate", re.MULTILINE)

_MP4_EXTS = (".m4a", ".aac")

# Echtes Video, kein Cover.
_RE_VIDEO = re.compile(r"^\s*Stream #[^\n]*?: Video: (?![^\n]*\(attached pic\))", re.MULTILINE)


def _is_placeholder_size(size: int) -> bool:
    """„Länge unbekannt“ bei WAV aus einer Pipe.

    Üblich sind 0, 0x7FFFF000 (SoX), 0x80000000 (arecord) und 0xFFFFFFFF (FFmpeg).
    """
    return size == 0 or size >= 0x7FFFF000


# PCM, Float, A-law, µ-law und WAVE_FORMAT_EXTENSIBLE: Größe und Länge hängen
# fest zusammen.
_WAV_FIXED_RATE_FORMATS = (0x0001, 0x0003, 0x0006, 0x0007, 0xFFFE)


def _pcm_byte_rate(fmt: bytes) -> int:
    """Bytes je Sekunde aus dem fmt-Chunk, 0 bei komprimiertem Inhalt.

    Das eigene Feld für die Byterate ist in manchen Dateien falsch, die
    Blockgröße selten auch. Der größere Wert ergibt die kürzere Dauer, im
    Zweifel gilt die Datei also als vollständig.
    """
    if len(fmt) < 16:
        return 0
    tag, channels, rate, _byte_rate, block_align, bits = struct.unpack("<HHIIHH", fmt[:16])
    if tag not in _WAV_FIXED_RATE_FORMATS:
        return 0
    # 20 bit belegen drei ganze Bytes.
    return rate * max(block_align, channels * ((bits + 7) // 8))


def _wav_header_duration(file_path: str) -> Optional[float]:
    """Länge laut WAV-Kopf – ``None``, wenn er keine brauchbare nennt.

    FFmpeg kürzt die Angabe bei abgeschnittenen Dateien selbst auf das
    Vorhandene; der Schaden ist nur im Kopf zu sehen.
    """
    try:
        with open(file_path, "rb") as fh:
            riff = fh.read(12)
            if riff[:4] not in (b"RIFF", b"RF64") or riff[8:] != b"WAVE":
                return None
            byte_rate = 0
            long_size = 0
            while len(chunk := fh.read(8)) == 8:
                size = int.from_bytes(chunk[4:], "little")
                if chunk[:4] == b"data":
                    if _is_placeholder_size(size):
                        size = long_size
                    return size / byte_rate if size and byte_rate else None
                start = fh.tell()
                if chunk[:4] == b"ds64" and riff[:4] == b"RF64":
                    # WAV über 4 GB: Die Größe von "data" steht hier als 64-bit-Zahl.
                    long_size = int.from_bytes(fh.read(16)[8:], "little")
                if chunk[:4] == b"fmt ":
                    byte_rate = _pcm_byte_rate(fh.read(16))
                # Chunks beginnen immer an geraden Positionen.
                fh.seek(start + size + (size & 1), os.SEEK_SET)
    except OSError:
        pass
    return None


# Abtastraten von MPEG 1; MPEG 2 hat die halben, MPEG 2.5 ein Viertel davon.
_MP3_RATES = (44100, 48000, 32000)


def _mp3_header_duration(file_path: str) -> Optional[float]:
    """Länge laut Xing-, Info- oder VBRI-Kopf im ersten Block, sonst ``None``.

    FFmpeg verwirft diese Angabe und schätzt, wenn hinter dem Ton noch viel folgt
    (großes APE-Tag, zweite MP3). Der Kopf selbst bleibt richtig.
    """
    try:
        with open(file_path, "rb") as fh:
            start = 0
            while (tag := fh.read(10))[:3] == b"ID3" and len(tag) == 10:
                # Größe in vier Bytes zu je 7 bit, dazu der Kopf und evtl. ein Fuß.
                size = sum((byte & 0x7F) << shift for byte, shift in zip(tag[6:], (21, 14, 7, 0)))
                start += 10 + size + (10 if tag[5] & 0x10 else 0)
                fh.seek(start)
            fh.seek(start)
            block = fh.read(4096).lstrip(b"\0")
    except OSError:
        return None
    # Elf gesetzte Bits, dann zwei für die Version (1 = ungültig) und zwei für Layer III.
    if len(block) < 60 or block[0] != 0xFF or block[1] & 0xE6 != 0xE2:
        return None
    version, rate_index, mono = block[1] >> 3 & 3, block[2] >> 2 & 3, block[3] >> 6 == 3
    if version == 1 or rate_index == 3:
        return None
    mpeg1 = version == 3
    rate = _MP3_RATES[rate_index] // {3: 1, 2: 2, 0: 4}[version]
    xing = 4 + ((17 if mono else 32) if mpeg1 else (9 if mono else 17))
    if block[xing:xing + 4] in (b"Xing", b"Info") and block[xing + 7] & 1:
        count = int.from_bytes(block[xing + 8:xing + 12], "big")
    elif block[36:40] == b"VBRI":
        count = int.from_bytes(block[50:54], "big")
    else:
        return None
    return count * (1152 if mpeg1 else 576) / rate or None


def expected_duration(file_path: str, info: AudioInfo, tools: FFmpegTools,
                      plausible: float) -> Optional[float]:
    """Länge in Sekunden, die die Quelle selbst angibt; ``None`` = unbekannt.

    Angaben bis ``plausible`` gelten ungeprüft. Nur darüber lohnt der
    zusätzliche FFmpeg-Aufruf, der bloße Schätzwerte aussortiert.
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".wav":
        return _wav_header_duration(file_path)
    movie = mp4_length.read_tracks(file_path) if ext in _MP4_EXTS else None
    if movie and movie[0]:
        return max(movie[0])
    if ext == ".mp3" and (seconds := _mp3_header_duration(file_path)):
        return seconds
    if info.duration <= plausible:
        return info.duration or None
    # Wo die Datei selbst Auskunft gibt, zählt nicht der Text von FFmpeg: Darin
    # stehen auch Tags, und die können jede Zeile nachahmen.
    if movie:
        return None if movie[1] else info.duration  # die Länge gilt womöglich dem Bild
    if ext == ".flac":
        return info.duration
    log = run([tools.ffmpeg, "-hide_banner", "-nostdin", "-i", file_path]).stderr or ""
    return None if _RE_VIDEO.search(log) or _RE_ESTIMATED.search(log) else info.duration
