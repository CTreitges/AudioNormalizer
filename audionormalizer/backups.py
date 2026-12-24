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
import stat
import threading
import uuid
from dataclasses import dataclass
from typing import Iterator, Optional, Tuple

# Je Zeile ein Eintrag: Prüfsumme eines Ergebnisses (``result``), Name
# (``backup``) und Prüfsumme (``original``) der Sicherung seines Originals.
# Es wird nur angehängt: Die ganze Liste je Datei neu zu schreiben, dauert mit
# jeder Datei länger, und am Ende des Laufs zu schreiben, verlöre bei einem
# Abbruch alle Einträge.
MANIFEST_NAME = ".audionormalizer-backups.jsonl"

# Die Dateien eines Laufs werden parallel verarbeitet; ihre Einträge dürfen sich
# nicht vermischen.
_manifest_lock = threading.Lock()


@dataclass(frozen=True)
class Secured:
    """Gesicherte Quelle; die Prüfsummen gelten für den Beginn der Verarbeitung."""

    path: str             # Sicherung des Originals
    original_digest: str  # deren Inhalt
    source_digest: str    # Inhalt der Quelle (Original oder früheres Ergebnis)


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


def _entries(directory: str, containing: str = "") -> Iterator[Tuple[str, str, str]]:
    """Gültige Einträge der Liste, wahlweise nur aus Zeilen mit ``containing``."""
    with open(os.path.join(directory, MANIFEST_NAME), encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if containing not in line:      # spart das Zerlegen fast aller Zeilen
                continue
            try:
                entry = json.loads(line)
                result, name, original = (str(entry[key]) for key in ("result", "backup", "original"))
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
            # Nur Dateien aus diesem Ordner, keine Pfade nach außen.
            if name == os.path.basename(name) not in ("", ".", ".."):
                yield result, name, original


def _find_entry(directory: str, digest: str) -> Optional[Tuple[str, str]]:
    """Name und Prüfsumme der Sicherung zum Ergebnis ``digest``.

    Eine fehlende Liste oder unlesbare Zeile zählt als "kein Eintrag". Dann wird
    höchstens einmal zu viel gesichert.
    """
    found = None
    try:
        for result, name, original in _entries(directory, digest):
            if result == digest:
                found = name, original
    except OSError:
        pass
    return found


def _add_entry(directory: str, entry: Tuple[str, str, str]) -> None:
    """Hängt einen Eintrag an die Liste an."""
    def line(entry: Tuple[str, str, str]) -> bytes:
        # Der Umbruch steht vorn: So beginnt der Eintrag auch dann eine eigene
        # Zeile, wenn der vorige nur halb geschrieben wurde. json.dumps liefert
        # nur ASCII; Dateinamen müssen kein gültiges Unicode sein.
        return ("\n" + json.dumps(dict(zip(("result", "backup", "original"), entry)))).encode("ascii")

    path = os.path.join(directory, MANIFEST_NAME)
    try:
        info = os.lstat(path)
        linked = not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
    except FileNotFoundError:
        linked = False
    if not linked:
        try:
            with open(path, "ab") as fh:
                fh.write(line(entry))
                fh.flush()
                os.fsync(fh.fileno())
            return
        except PermissionError:
            pass    # Schreibgeschützt; Ersetzen ist außer unter Windows trotzdem möglich.

    # Bei einer Verknüpfung träfe das Anhängen die Datei dahinter, womöglich
    # eine Sicherung. Deshalb bekommt der Ordner einmal eine eigene Liste.
    try:
        entries = [*_entries(directory), entry]
    except FileNotFoundError:       # Verknüpfung ins Leere
        entries = [entry]
    tmp = _temp_path(directory)
    try:
        with open(tmp, "wb") as fh:
            fh.writelines(map(line, entries))
        _flush_to_disk(tmp)
        os.replace(tmp, path)
    finally:
        _remove_quietly(tmp)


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


def _secured_earlier(source: str, directory: str, digest: str) -> Optional[Secured]:
    """Sicherung des Originals, falls ``source`` ein früheres Ergebnis ist."""
    with _manifest_lock:
        entry = _find_entry(directory, digest)
    if entry is None:
        return None
    name, original = entry
    path = os.path.join(directory, name)
    if not _holds(path, original, source):
        return None
    return Secured(path, original_digest=original, source_digest=digest)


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


def secure_original(source: str, backup_path: str) -> Secured:
    """Stellt sicher, dass ``source`` gesichert ist.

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
                return Secured(candidate, original_digest=digest, source_digest=digest)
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
                return Secured(candidate, original_digest=digest, source_digest=digest)
    finally:
        _remove_quietly(tmp)
    raise AssertionError("unerreichbar")  # _candidates endet nie


def _file_state(path: str) -> Tuple[int, int, int]:
    info = os.stat(path)
    return info.st_ino, info.st_size, info.st_mtime_ns


def ensure_unchanged(source: str, secured: Secured) -> None:
    """Letzte Prüfung, bevor das Ergebnis die Quelle ersetzt.

    Zwischen Sicherung und Ersetzen vergeht die ganze Umwandlung. In dieser Zeit
    können andere Programme die Quelle neu speichern oder die Sicherung ändern.
    """
    name = os.path.basename(source)
    if file_digest(secured.path) != secured.original_digest:
        raise OSError(f"Die Sicherung von {name} ist beschädigt. Die Datei wurde nicht verändert.")
    # Die Quelle zuletzt: Schon das Lesen einer großen Sicherung dauert. Der
    # Vergleich der Dateidaten erfasst Änderungen während des Lesens der Quelle.
    before = _file_state(source)
    if file_digest(source) != secured.source_digest or _file_state(source) != before:
        raise OSError(f"{name} wurde während der Verarbeitung geändert und bleibt, wie es ist.")


def remember_result(result_path: str, secured: Secured) -> None:
    """Merkt sich, zu welchem gesicherten Original ``result_path`` gehört.

    Aufzurufen, bevor das Ergebnis das Original ersetzt. Beim nächsten Lauf ist
    dieses Ergebnis die Quelle und wird nicht als neues Original gesichert.
    """
    directory, name = os.path.split(os.path.abspath(secured.path))
    entry = file_digest(result_path), name, secured.original_digest
    with _manifest_lock:
        try:
            _add_entry(directory, entry)
        except OSError:
            # Etwa weil die Liste gesperrt ist. Das Original ist gesichert; der
            # nächste Lauf sichert einmal zu viel.
            pass
