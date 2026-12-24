"""Sicherung der Originale im Überschreiben-Modus.

Ob ein Original schon gesichert ist, entscheidet der **Inhalt**, nicht der
Dateiname: Zwei Alben haben oft gleichnamige Tracks (``01 Intro.wav``), und eine
abgebrochene Kopie trägt denselben Namen wie eine vollständige.

Eine Quelle braucht keine neue Sicherung, wenn
- im Backup-Ordner eine Datei mit gleichem Inhalt liegt oder
- die Quelle das Ergebnis eines früheren Laufs ist, dessen Original dort liegt.
  Das steht in einer kleinen Liste je Backup-Ordner (``MANIFEST_NAME``).

In allen anderen Fällen wird zusätzlich gesichert, notfalls unter einem neuen
Namen (``01 Intro (2).wav``). Vorhandene Sicherungen werden nie verändert.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import uuid
from typing import Dict, Iterator

MANIFEST_NAME = ".audionormalizer-backups.json"

# Die Dateien eines Laufs werden parallel verarbeitet: Namenswahl und Liste
# dürfen sich dabei nicht in die Quere kommen.
_lock = threading.Lock()


def file_digest(path: str) -> str:
    """SHA-256 des Dateiinhalts."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _candidates(backup_path: str) -> Iterator[str]:
    """``song.wav``, ``song (2).wav``, ``song (3).wav``, …"""
    yield backup_path
    stem, ext = os.path.splitext(backup_path)
    number = 2
    while True:
        yield f"{stem} ({number}){ext}"
        number += 1


def _load_manifest(directory: str) -> Dict[str, str]:
    """Prüfsumme eines Ergebnisses -> Dateiname der Sicherung seines Originals.

    Eine fehlende oder unlesbare Liste zählt als leer. Dann wird höchstens
    einmal zu viel gesichert.
    """
    try:
        with open(os.path.join(directory, MANIFEST_NAME), encoding="utf-8") as fh:
            results = json.load(fh)["results"]
        return {str(k): str(v) for k, v in results.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _temp_path(directory: str) -> str:
    """Versteckter Name, den die Dateisammlung nicht als Eingabe aufnimmt."""
    return os.path.join(directory, f".{uuid.uuid4().hex}.tmp")


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _flush_to_disk(path: str) -> None:
    with open(path, "rb+") as fh:
        os.fsync(fh.fileno())


def secure_original(source: str, backup_path: str) -> str:
    """Stellt sicher, dass ``source`` gesichert ist; liefert den Pfad der Sicherung.

    Kopiert wird in eine Temp-Datei. Den endgültigen Namen bekommt sie erst,
    wenn der Inhalt vollständig und geprüft auf der Platte liegt.
    """
    directory = os.path.dirname(os.path.abspath(backup_path))
    os.makedirs(directory, exist_ok=True)
    digest = file_digest(source)

    with _lock:
        known = _load_manifest(directory).get(digest)
    if known and os.path.isfile(os.path.join(directory, known)):
        return os.path.join(directory, known)

    tmp = _temp_path(directory)
    try:
        for candidate in _candidates(backup_path):
            if not os.path.exists(candidate):
                if not os.path.exists(tmp):
                    shutil.copyfile(source, tmp)
                    _flush_to_disk(tmp)
                    if file_digest(tmp) != digest:
                        raise OSError(f"Sicherung von {os.path.basename(source)} ist fehlerhaft")
                    # Zuletzt: Ein Schreibschutz der Quelle gilt danach auch hier.
                    shutil.copystat(source, tmp)
                with _lock:
                    # Ein paralleler Lauf kann den Namen inzwischen belegt haben.
                    if not os.path.exists(candidate):
                        os.rename(tmp, candidate)
                        return candidate
            if (os.path.isfile(candidate)
                    and os.path.getsize(candidate) == os.path.getsize(source)
                    and file_digest(candidate) == digest):
                return candidate
    finally:
        _remove_quietly(tmp)
    raise AssertionError("unerreichbar")  # _candidates endet nie


def remember_result(result_path: str, secured_path: str) -> None:
    """Merkt sich, dass das Original zu ``result_path`` unter ``secured_path`` liegt.

    Aufzurufen, bevor das Ergebnis das Original ersetzt. Beim nächsten Lauf ist
    dieses Ergebnis die Quelle und wird nicht als neues Original gesichert.
    """
    directory, name = os.path.split(os.path.abspath(secured_path))
    digest = file_digest(result_path)
    with _lock:
        results = _load_manifest(directory)
        results[digest] = name
        tmp = _temp_path(directory)
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "results": results}, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(directory, MANIFEST_NAME))
        finally:
            _remove_quietly(tmp)
