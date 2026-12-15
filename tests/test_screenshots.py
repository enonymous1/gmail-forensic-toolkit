"""Guard: README screenshots exist, match the manifest, and stay wired.

The manifest records how each shot was captured (page, theme,
viewport, DPR); this test keeps the files, the manifest, and the
README references from drifting apart — a renamed or re-shot image
that no longer matches its recorded viewport fails here instead of
silently shipping a stale gallery.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

ROOT = Path(__file__).parent.parent
SHOTS = ROOT / "screenshots"


def _png_size(path: Path) -> tuple[int, int]:
    """(width, height) from a PNG's IHDR chunk."""
    header = path.read_bytes()[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a PNG"
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def test_screenshot_manifest_matches_files_and_readme() -> None:
    manifest = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))
    entries = manifest["screenshots"]
    assert entries, "manifest lists no screenshots"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for entry in entries:
        path = SHOTS / entry["file"]
        assert path.is_file(), f"manifest shot missing on disk: {entry['file']}"
        expected = (
            entry["viewport"]["width"] * entry["device_scale_factor"],
            entry["viewport"]["height"] * entry["device_scale_factor"],
        )
        assert _png_size(path) == expected, (
            f"{entry['file']} is {_png_size(path)}, manifest says {expected}"
        )
        assert f"screenshots/{entry['file']}" in readme, (
            f"README does not reference screenshots/{entry['file']}"
        )
    on_disk = {p.name for p in SHOTS.glob("*.png")}
    listed = {entry["file"] for entry in entries}
    assert on_disk == listed, f"screenshots/ and manifest disagree: {on_disk ^ listed}"
