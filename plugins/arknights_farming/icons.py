"""Read bundled game material icons without network requests during rendering."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from PIL import Image


RESOURCES = Path(__file__).with_name("resources")


@lru_cache(maxsize=1)
def load_material_icons() -> dict[str, Image.Image]:
    metadata = json.loads((RESOURCES / "material-icons.json").read_text(encoding="utf-8"))
    size = metadata["cell_size"]
    with Image.open(RESOURCES / "material-icons.webp") as atlas:
        atlas.load()
        return {
            item_id: atlas.crop((x * size, y * size, (x + 1) * size, (y + 1) * size)).convert("RGBA")
            for item_id, (x, y) in metadata["materials"].items()
        }
