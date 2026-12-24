"""Spieldauer des Tons einer MP4/M4A-Datei, direkt aus ihrem Verzeichnis.

FFmpeg nennt die Dauer nur zwischen den Tags der Datei, und die können beliebige
Zeilen nachahmen. Das Verzeichnis (``moov``) lässt sich so nicht fälschen. Es
zählt jeden Tonblock, auch solche, die in der Datei fehlen.
"""
from __future__ import annotations

import os
import struct
from itertools import islice
from typing import BinaryIO, Dict, Iterator, List, Optional, Tuple

# Grenzen gegen kaputte Dateien; echte liegen weit darunter.
_MAX_BOXES = 10_000
_MAX_TABLE_BYTES = 1024 * 1024

_BROKEN = (KeyError, IndexError, ValueError, ZeroDivisionError, struct.error)

_Box = Tuple[bytes, int, int]  # Name, Anfang und Ende des Inhalts


def _boxes(fh: BinaryIO, start: int, end: int) -> Iterator[_Box]:
    while start + 8 <= end:
        fh.seek(start)
        size, name = struct.unpack(">I4s", fh.read(8))
        head = 8
        if size == 1:  # 64-bit-Größe
            size, head = struct.unpack(">Q", fh.read(8))[0], 16
        elif size == 0:  # reicht bis zum Ende
            size = end - start
        if size < head:
            return
        yield name, start + head, min(start + size, end)
        start += size


def _children(fh: BinaryIO, box: _Box) -> Dict[bytes, _Box]:
    """Unterboxen nach Namen, bei mehreren die erste."""
    found: Dict[bytes, _Box] = {}
    for child in islice(_boxes(fh, box[1], box[2]), _MAX_BOXES):
        found.setdefault(child[0], child)
    return found


def _read(fh: BinaryIO, box: _Box) -> bytes:
    if box[2] - box[1] > _MAX_TABLE_BYTES:
        raise ValueError("Tabelle zu groß")
    fh.seek(box[1])
    return fh.read(box[2] - box[1])


def _timescale(payload: bytes) -> int:
    """Einheiten je Sekunde aus ``mvhd`` oder ``mdhd`` (gleicher Aufbau)."""
    return struct.unpack_from(">I", payload, 20 if payload[0] == 1 else 12)[0]


def _table(payload: bytes, entry: str) -> List[tuple]:
    count = struct.unpack_from(">I", payload, 4)[0]
    size = struct.calcsize(entry)
    return list(struct.iter_unpack(entry, payload[8:8 + min(count, len(payload) // size) * size]))


def _kind(fh: BinaryIO, track: Dict[bytes, _Box]) -> bytes:
    """Art der Spur: ``soun`` für Ton, ``vide`` für Bild."""
    return _read(fh, _children(fh, track[b"mdia"])[b"hdlr"])[8:12]


def _track_seconds(fh: BinaryIO, track: Dict[bytes, _Box], movie_scale: int) -> float:
    media = _children(fh, track[b"mdia"])
    scale = _timescale(_read(fh, media[b"mdhd"]))
    samples = _children(fh, _children(fh, media[b"minf"])[b"stbl"])
    # Anzahl mal Länge je Tonblock. Das Feld für die Gesamtdauer kann falsch sein.
    seconds = sum(n * delta for n, delta in _table(_read(fh, samples[b"stts"]), ">II")) / scale
    if b"edts" not in track:
        return seconds
    # Die Schnittliste blendet Encoder-Vorlauf und weggeschnittene Teile aus.
    raw = _read(fh, _children(fh, track[b"edts"])[b"elst"])
    edits = [(length, begin) for length, begin, _rate in _table(raw, ">Qqi" if raw[0] == 1 else ">Iii")
             if begin >= 0]  # -1 = Pause, kein Ton
    if not edits:
        return seconds
    # Länge 0 heißt "bis zum Ende".
    return sum(min(length / movie_scale if length else seconds, max(0.0, seconds - begin / scale))
               for length, begin in edits)


def _read_directory(fh: BinaryIO, moov: _Box) -> Tuple[List[float], bool]:
    parts = _children(fh, moov)
    tracks = [_children(fh, box) for box in islice(_boxes(fh, moov[1], moov[2]), _MAX_BOXES)
              if box[0] == b"trak"]
    kinds = [_kind(fh, track) for track in tracks]
    seconds: List[float] = []
    if b"mvex" not in parts:  # sonst folgen weitere Blöcke hinter dem Verzeichnis
        scale = _timescale(_read(fh, parts[b"mvhd"]))
        seconds = [_track_seconds(fh, track, scale)
                   for track, kind in zip(tracks, kinds) if kind == b"soun"]
    return seconds if all(seconds) else [], b"vide" in kinds


def read_tracks(file_path: str) -> Optional[Tuple[List[float], bool]]:
    """Dauer jeder Tonspur in Sekunden und ob es eine Bildspur gibt.

    ``None``, wenn die Datei kein Verzeichnis hat, also kein MP4 ist. Die Liste
    ist leer, wenn es nicht alle Tonblöcke nennt (sie stehen über die Datei
    verteilt) oder beschädigt ist.
    """
    try:
        with open(file_path, "rb") as fh:
            moov = _children(fh, (b"", 0, fh.seek(0, os.SEEK_END))).get(b"moov")
            if moov is None:
                return None
            try:
                return _read_directory(fh, moov)
            except _BROKEN:
                return [], False
    except (OSError, *_BROKEN):
        return None


def audio_seconds(file_path: str) -> List[float]:
    """Dauer jeder Tonspur in Sekunden; leer, wenn die Datei sie nicht nennt."""
    found = read_tracks(file_path)
    return found[0] if found else []
