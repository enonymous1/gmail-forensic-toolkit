"""Split a large .mbox into chunk files at message boundaries.

The import is single-threaded and CPU-bound (HTML-to-Markdown
conversion, parsing, sanitizing), so threads do not help — but
separate processes do. Splitting is the prerequisite: each chunk is
itself a valid .mbox (it starts with a ``From `` line and ends before
the next chunk's first one), so a chunk imports with the ordinary
``import_mbox`` path, unchanged, in its own process.

Boundaries are lines starting with ``From `` (the mbox separator), so
no message is ever split. The split is a single sequential read in
8 MB blocks with C-speed searching, so a 26 GB file splits in a
couple of minutes on an SSD. A manifest (source path, size, mtime,
parts) records what was split, so a resumed run reuses the chunks
instead of re-splitting — and re-splits when the source changed.
"""

from __future__ import annotations

import json
from pathlib import Path

BLOCK = 8 * 1024 * 1024
SEPARATOR = b"\nFrom "
MANIFEST_NAME = "manifest.json"


def find_boundaries(path: Path) -> list[int]:
    """Byte offsets of every message start (the ``From `` line)."""
    offsets: list[int] = []
    with path.open("rb") as f:
        # A well-formed .mbox starts with a "From " line: the first
        # message starts at offset 0.
        if f.read(5) == b"From ":
            offsets.append(0)
        f.seek(0)
        pos = 0
        carry = b""
        while True:
            block = f.read(BLOCK)
            if not block:
                break
            data = carry + block
            start = 0
            while True:
                idx = data.find(SEPARATOR, start)
                if idx == -1:
                    break
                offsets.append(pos - len(carry) + idx + 1)
                start = idx + 1
            # Keep only a *partial* separator at the end of the block:
            # a full separator was already counted, and carrying it
            # would count it twice in the next block.
            carry = b""
            for k in range(len(SEPARATOR) - 1, 0, -1):
                if data.endswith(SEPARATOR[:k]):
                    carry = data[-k:]
                    break
            pos += len(block)
    return offsets


def split_mbox(path: Path, parts: int, chunks_dir: Path) -> list[Path]:
    """Split *path* into *parts* chunk files under *chunks_dir*.

    Chunks are evenly spaced by message count, snapped to the nearest
    separator at or after the target offset. Returns the chunk paths
    in order. ``parts`` is clamped to the message count, so no chunk
    is empty.
    """
    size = path.stat().st_size
    offsets = find_boundaries(path)
    if not offsets:
        raise ValueError(f"No 'From ' separators found in {path} — not an .mbox?")
    parts = max(1, min(parts, len(offsets)))
    chunks_dir.mkdir(parents=True, exist_ok=True)
    targets = [offsets[int(i * len(offsets) / parts)] for i in range(parts)]
    targets.append(size)
    out_paths: list[Path] = []
    with path.open("rb") as src:
        for i in range(parts):
            start, end = targets[i], targets[i + 1]
            out = chunks_dir / f"part{i + 1}.mbox"
            with out.open("wb") as dst:
                src.seek(start)
                remaining = end - start
                while remaining > 0:
                    chunk = src.read(min(BLOCK, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    remaining -= len(chunk)
            out_paths.append(out)
    write_manifest(
        chunks_dir,
        {
            "source": str(path),
            "size": size,
            "mtime": path.stat().st_mtime,
            "parts": parts,
            "messages": len(offsets),
            "chunks": [p.name for p in out_paths],
        },
    )
    return out_paths


def write_manifest(chunks_dir: Path, manifest: dict) -> None:
    (chunks_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )


def read_manifest(chunks_dir: Path) -> dict | None:
    """The manifest, or None when the chunks dir has none / is stale."""
    manifest_path = chunks_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(manifest, dict):
        return None
    return manifest


def manifest_matches(manifest: dict | None, path: Path, parts: int) -> bool:
    """True when the chunks on disk are the split of *path* into *parts*."""
    if manifest is None:
        return False
    stat = path.stat()
    return (
        manifest.get("source") == str(path)
        and manifest.get("size") == stat.st_size
        and manifest.get("mtime") == stat.st_mtime
        and manifest.get("parts") == parts
    )


def existing_chunks(chunks_dir: Path, manifest: dict) -> list[Path]:
    """The chunk paths a matching manifest names, if they all exist."""
    paths = [chunks_dir / name for name in manifest.get("chunks", [])]
    return paths if paths and all(p.is_file() for p in paths) else []
