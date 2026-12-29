#!/usr/bin/env python3
"""Create a Decky store archive using an explicit, fail-safe file allowlist.

Decky 4 uses package.json's "type": "module" to select ES-module frontend
loading. The Python backend also imports sibling modules, so copying only
main.py is not sufficient. This script checks both requirements and rejects
any root-level Python module that is missing from the allowlist.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]

# Keep this list explicit: store CI and manual packaging must not rely on a
# generic copy of only plugin.json, dist/, and main.py.
FILES = (
    "plugin.json",
    "package.json",
    "main.py",
    "plugin_state.py",
    "autostart.py",
    "status_client.py",
    "launchjson.py",
    "launchpin.py",
    "preflight.py",
    "supervisor.py",
    "state_hub.py",
    "README.md",
    "LICENSE",
    "dist/index.js",
    "dist/index.js.map",
    "assets/icon.png",
    "assets/qam-screenshot.png",
)


def main() -> None:
    output = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "out"
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))

    if package.get("type") != "module":
        raise SystemExit("package.json must contain \"type\": \"module\" for Decky 4")
    if "root" in plugin.get("flags", []):
        raise SystemExit("plugin.json must not use the root flag")

    omitted = sorted({p.name for p in ROOT.glob("*.py")} - set(FILES))
    if omitted:
        raise SystemExit(f"root Python modules missing from package allowlist: {', '.join(omitted)}")

    missing = [name for name in FILES if not (ROOT / name).is_file()]
    if missing:
        raise SystemExit(f"missing required package files: {', '.join(missing)}")

    output.mkdir(parents=True, exist_ok=True)
    version = package["version"]
    archive = output / f"decky-vaultime-{version}.zip"

    with tempfile.TemporaryDirectory(prefix="decky-vaultime-package-") as tmp:
        staging = Path(tmp) / "decky-vaultime"
        for name in FILES:
            destination = staging / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, destination)

        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    bundle.write(path, path.relative_to(tmp).as_posix())

    print(archive)
    print("Included: " + ", ".join(FILES))


if __name__ == "__main__":
    main()
