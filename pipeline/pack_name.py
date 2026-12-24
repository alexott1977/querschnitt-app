"""Gibt den Dateinamen des Wetterpakets aus, der zu <ordner>/manifest.json gehört."""
import json
import os
import re
import sys

try:
    with open(os.path.join(sys.argv[1], "manifest.json"), encoding="utf-8") as f:
        name = str(json.load(f).get("pack") or "")
except (OSError, ValueError):
    name = ""
print(name if re.fullmatch(r"pack-[0-9TZ]+\.bin\.gz", name) else "pack.bin.gz")
