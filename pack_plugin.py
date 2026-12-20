"""Build a .moext package from plugin/motrix-plugin.json and plugin/dist."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

root = Path(__file__).resolve().parent
plugin = root / "plugin"
manifest = json.loads((plugin / "motrix-plugin.json").read_text(encoding="utf-8"))
out = root / f"{manifest['id']}-{manifest['version']}.moext"
if out.exists():
    out.unlink()
with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.write(plugin / "motrix-plugin.json", "motrix-plugin.json")
    for path in sorted((plugin / "dist").rglob("*")):
        if path.is_file():
            zf.write(path, path.relative_to(plugin).as_posix())
print(out)
