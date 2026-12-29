#!/usr/bin/env python3
"""Hash-pinning for the binary named by Vaultime's ``launch.json``.

The plugin starts whatever ``launch.json`` names, so a changed binary
at the named path (a Vaultime update, or a tampered ``launch.json``)
must not silently start under autostart. The first start pins the
binary's SHA-256; later starts proceed only when the hash still
matches. On mismatch the supervisor refuses and the QAM prompts the
user to confirm the change (e.g. after updating Vaultime in Desktop
Mode), which re-pins. Hashing reads the file's bytes but never
executes it; the pin file lives in the plugin's settings dir, not
next to ``launch.json``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile

__all__ = ["LaunchPin", "PinState", "PinStore"]

# Refuse to hash absurdly large files; a Vaultime AppImage is well
# under this, and hashing is only ever a gate, not a scanner.
_MAX_HASH_BYTES = 4 * 1024 * 1024 * 1024

# How much of a hash goes into a human-facing detail.
_HASH_PREVIEW = 12


class PinState:
    UNPINNED = "unpinned"
    MATCH = "match"
    CHANGED = "changed"


class LaunchPin:
    """One pinned binary: where it was, what version claimed it, hash."""

    def __init__(self, path: str, version: str, sha256: str) -> None:
        self.path = path
        self.version = version
        self.sha256 = sha256

    def to_dict(self) -> dict:
        return {"path": self.path, "version": self.version, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, data) -> "LaunchPin | None":
        if not isinstance(data, dict):
            return None
        path, version, sha256 = data.get("path"), data.get("version"), data.get("sha256")
        if not all(isinstance(v, str) and v for v in (path, version, sha256)):
            return None
        return cls(path, version, sha256)


def _hash_file(path: str) -> str | None:
    """SHA-256 of the file at ``path`` (streamed), or None if unreadable."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size > _MAX_HASH_BYTES:
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


class PinStore:
    """Load/save one launch-binary pin in ``<settings_dir>/launch_pin.json``.

    Fail-closed: an unreadable or malformed pin file is treated as
    unpinned (first-run trust), never as a match. Writes are atomic
    (temp file + replace, 0600).
    """

    def __init__(self, settings_dir: str | None = None, logger=None) -> None:
        self._path = (
            os.path.join(settings_dir, "launch_pin.json") if settings_dir else None
        )
        self._logger = logger
        self._pin: LaunchPin | None = None
        if self._path:
            try:
                with open(self._path, "r", encoding="utf-8") as fh:
                    self._pin = LaunchPin.from_dict(json.load(fh))
            except (OSError, ValueError):
                self._pin = None

    @property
    def pin(self) -> LaunchPin | None:
        return self._pin

    def check(self, path: str, version: str) -> tuple[str, str | None]:
        """Classify ``path``/``version`` against the pin.

        Returns ``(PinState.*, current_hash_or_None)``. UNPINNED when no
        pin is stored (caller should pin and proceed); MATCH when the
        stored hash equals the current file's; CHANGED when a pin
        exists but the file is unreadable or its hash differs.
        """
        current = _hash_file(path)
        if self._pin is None:
            return PinState.UNPINNED, current
        if current is None or current != self._pin.sha256:
            return PinState.CHANGED, current
        return PinState.MATCH, current

    def pin_now(self, path: str, version: str) -> bool:
        """Record the current hash of ``path`` as the pin. False when
        the file cannot be hashed or the pin cannot be saved."""
        current = _hash_file(path)
        if current is None:
            return False
        self._pin = LaunchPin(path, version, current)
        return self._save()

    def _save(self) -> bool:
        if not self._path:
            return False
        try:
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(self._path), prefix=".launch_pin-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._pin.to_dict(), fh)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self._path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            if self._logger is not None:
                self._logger.warning("vaultime launchpin: pin save failed: %s", exc)
            return False
        return True
