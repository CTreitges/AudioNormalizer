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
from typing import Dict, Iterator, Optional

MANIFEST_NAME = ".audionormalizer-backups.json"

# Die Dateien eines Laufs werden parallel verarbeitet; Änderungen an der Liste
# dürfen sich dabei nicht überholen.
_manifest_lock = threading.Lock()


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


def _load_manifest(directory: str) -> Dict[str, Dict[str, str]]:
    """Prüfsumme eines Ergebnisses -> Name (``backup``) und Prüfsumme
    (``original``) der Sicherung seines Originals.

    Eine fehlende oder unlesbare Liste zählt als leer. Dann wird höchstens
    einmal zu viel gesichert.
    """
    try:
        with open(os.path.join(directory, MANIFEST_NAME), encoding="utf-8") as fh:
            results = json.load(fh)["results"]
        return {str(result): {"backup": str(entry["backup"]), "original": str(entry["original"])}
                for result, entry in results.items()}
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


def _holds(path: str, digest: str, source: str) -> bool:
    """Liegt unter ``path`` eine eigenständige Datei mit diesem Inhalt?

    Zeigt der Pfad auf die Quelle selbst (Backup-Ordner == Quellordner, auch
    über Verknüpfungen oder Netzlaufwerke), gäbe es gar keine Sicherung.
    """
    if not os.path.isfile(path):
        return False
    if os.path.samefile(path, source):
        raise OSError(f"Backup-Ordner und Quelle sind derselbe Ort: {os.path.basename(source)} "
                      "wurde nicht verändert. Bitte einen anderen Backup-Ordner wählen.")
    return file_digest(path) == digest


def _secured_earlier(source: str, directory: str, digest: str) -> Optional[str]:
    """Sicherung des Originals, falls ``source`` ein früheres Ergebnis ist."""
    entry = _load_manifest(directory).get(digest)
    if entry is None:
        return None
    path = os.path.join(directory, entry["backup"])
    return path if _holds(path, entry["original"], source) else None


def _claim(name: str) -> bool:
    """Belegt einen freien Namen, auch gegenüber anderen laufenden Programmen.

    Bricht das Programm danach ab, bleibt eine leere Datei zurück. Sie schadet
    nicht, weil nur der Inhalt zählt.
    """
    try:
        with open(name, "xb"):
            return True
    except FileExistsError:
        return False


def secure_original(source: str, backup_path: str) -> str:
    """Stellt sicher, dass ``source`` gesichert ist; liefert den Pfad der Sicherung.

    Kopiert wird in eine Temp-Datei. Den endgültigen Namen bekommt sie erst,
    wenn der Inhalt vollständig und geprüft auf der Platte liegt.
    """
    directory = os.path.dirname(os.path.abspath(backup_path))
    os.makedirs(directory, exist_ok=True)
    digest = file_digest(source)

    earlier = _secured_earlier(source, directory, digest)
    if earlier:
        return earlier

    tmp = _temp_path(directory)
    try:
        for candidate in _candidates(backup_path):
            if _holds(candidate, digest, source):
                return candidate
            if os.path.lexists(candidate):
                continue
            if not os.path.exists(tmp):
                shutil.copyfile(source, tmp)
                _flush_to_disk(tmp)
                if file_digest(tmp) != digest:
                    raise OSError(f"Sicherung von {os.path.basename(source)} ist fehlerhaft")
                # Zuletzt: Ein Schreibschutz der Quelle gilt danach auch hier.
                shutil.copystat(source, tmp)
            if _claim(candidate):
                try:
                    os.replace(tmp, candidate)
                except BaseException:
                    _remove_quietly(candidate)
                    raise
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
    entry = {"backup": name, "original": file_digest(secured_path)}
    digest = file_digest(result_path)
    tmp = _temp_path(directory)
    with _manifest_lock:
        results = _load_manifest(directory)
        results[digest] = entry
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "results": results}, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(directory, MANIFEST_NAME))
        except OSError:
            # Etwa weil ein zweites Programm die Liste gerade schreibt. Das
            # Original ist gesichert; der nächste Lauf sichert einmal zu viel.
            pass
        finally:
            _remove_quietly(tmp)
