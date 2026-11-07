"""Parallel import: split a large .mbox, import the chunks in separate
processes, merge the reports.

The import is single-threaded and CPU-bound (HTML-to-Markdown
conversion, parsing, sanitizing), so threads do not help — but
separate processes do. Each chunk is a valid .mbox, so a worker is
just the ordinary ``import_mbox`` path, unchanged, in its own
process: same dedupe, checkpoints, journals, and reports. The driver
only splits, fans out, and merges. The gain is less than the worker
count — the split and the merge are sequential, and the workers share
the disk — but it is still the largest available speedup: measured
1.8x on 4 cores for an HTML-heavy import on this box (1m58s vs
3m33s single-threaded), with byte-identical output.

Layout (all beside the files they belong to, so they sit on the same
drive as the source — a 26 GB import needs the room):
- chunks: ``<source-stem>.parallel-chunks/partN.mbox`` + a manifest.
  Reused on a resumed run when the manifest matches the source;
  re-split (and the chunk exports wiped) when the source changed.
  Deleted on success; left behind on failure, so a retry with
  ``--resume`` picks up each chunk from its checkpoint.
- chunk exports: ``<exports>.parallel/partN/``. Merged into the
  target on success (checkpoint files are skipped — they are keyed
  by chunk path and meaningless in the target), then deleted.
- per-chunk journals: ``<log-stem>.partN.jsonl`` next to the user's
  ``--log``; concatenated into it in chunk order on success, plus one
  combined summary record, then deleted.

The combined counts are the per-chunk sums. Cross-chunk duplicates
are imported once per chunk they appear in (they are not deduped
across chunks), so ``imported`` can slightly exceed the unique
reports — the summary also prints the merged unique report count,
which is the ground truth. In a Takeout, a message and its copy are
usually adjacent, so they land in the same chunk and dedupe normally.
"""

from __future__ import annotations

import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from . import mbox_split

_COUNT_KEYS = (
    "total",
    "imported",
    "duplicates",
    "errors",
    "resumed",
    "attachments",
    "attachment_bytes",
    "eml_files",
    "eml_bytes",
)


def chunks_dir_for(mbox_path: Path) -> Path:
    return mbox_path.with_name(f"{mbox_path.stem}.parallel-chunks")


def chunk_exports_dir_for(exports_dir: Path) -> Path:
    return exports_dir.with_name(f"{exports_dir.name}.parallel")


def _import_chunk(job: dict) -> dict[str, int]:
    """One chunk, in a worker process: the ordinary import, quiet.

    The import is imported lazily: this module is loaded by the CLI,
    and the CLI module imports this one, so a top-level import would
    be circular. The worker also needs the report's SourceFile to name
    the original .mbox, not the chunk.
    """
    from .cli.mbox import import_mbox

    return import_mbox(
        Path(job["chunk"]),
        Path(job["exports_dir"]),
        Path(job["brands_path"]) if job["brands_path"] else None,
        None,
        False,
        True,
        Path(job["log_path"]) if job["log_path"] else None,
        job["extract_attachments"],
        job["save_eml"],
        source_label=job["source_label"],
        progress=None,
        resume=job["resume"],
        # A chunk is a loose file, so it gets a checkpoint exactly as
        # the CLI gives one for a loose .mbox: without it, --resume
        # in parallel mode would have nothing to read.
        checkpoint_key=str(Path(job["chunk"]).resolve()),
    )


def _merge_exports(chunk_exports: Path, target: Path, parts: int) -> int:
    """Copy every chunk's reports into *target*; return unique reports.

    Checkpoint files are skipped (keyed by chunk path, meaningless in
    the target). A cross-chunk duplicate writes the same path with the
    same content, so the merge is safe — and the unique count is the
    set of report paths, not the copy count.
    """
    report_paths: set[str] = set()
    for i in range(1, parts + 1):
        part_dir = chunk_exports / f"part{i}"
        if not part_dir.is_dir():
            continue
        for path in sorted(part_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(part_dir)
            if rel.name.startswith("import-checkpoint-"):
                continue
            if rel.suffix == ".md":
                report_paths.add(rel.as_posix())
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
    return len(report_paths)


def _merge_journals(
    log_path: Path, parts: int, source: str, counts: dict[str, int]
) -> None:
    """Concatenate the per-chunk journals into *log_path*, in order,
    then append one combined summary record. Part files are deleted."""
    with log_path.open("a", encoding="utf-8") as out:
        for i in range(1, parts + 1):
            part = log_path.with_name(f"{log_path.stem}.part{i}{log_path.suffix}")
            if part.is_file():
                out.write(part.read_text(encoding="utf-8"))
                part.unlink()
        out.write(
            json.dumps(
                {
                    "event": "summary",
                    "source": source,
                    "dry_run": False,
                    **counts,
                }
            )
            + "\n"
        )


def import_parallel(
    mbox_path: Path,
    exports_dir: Path = Path("exports"),
    *,
    parts: int,
    brands_path: Path | None = None,
    quiet: bool = False,
    log_path: Path | None = None,
    extract_attachments: bool = False,
    save_eml: bool = False,
    source_label: str | None = None,
    resume: bool = False,
) -> dict[str, int]:
    """Split *mbox_path* into *parts* chunks, import them in parallel
    processes, merge the reports into *exports_dir*. Returns the
    combined counts plus ``merged`` (unique reports in the target).

    A worker failure aborts the merge and leaves the chunks and chunk
    exports in place, so a retry with ``--resume`` picks up where it
    left off. When no worker pool can be created (a restricted
    environment), the chunks import sequentially in-process instead.
    """
    source = source_label or str(mbox_path)
    chunks_dir = chunks_dir_for(mbox_path)
    chunk_exports = chunk_exports_dir_for(exports_dir)
    manifest = mbox_split.read_manifest(chunks_dir)
    if mbox_split.manifest_matches(manifest, mbox_path, parts) and manifest:
        chunks = mbox_split.existing_chunks(chunks_dir, manifest)
    else:
        chunks = []
    if not chunks:
        if chunk_exports.is_dir():
            shutil.rmtree(chunk_exports)
        if not quiet:
            print(
                f"Splitting {mbox_path} into {parts} chunks...",
                file=sys.stderr,
            )
        chunks = mbox_split.split_mbox(mbox_path, parts, chunks_dir)
        parts = len(chunks)
    else:
        parts = len(chunks)
        if not quiet:
            print(
                f"Reusing {parts} chunks from {chunks_dir}...",
                file=sys.stderr,
            )
    jobs = [
        {
            "chunk": str(chunk),
            "exports_dir": str(chunk_exports / f"part{i + 1}"),
            "brands_path": str(brands_path) if brands_path else None,
            "log_path": (
                str(log_path.with_name(f"{log_path.stem}.part{i + 1}{log_path.suffix}"))
                if log_path
                else None
            ),
            "extract_attachments": extract_attachments,
            "save_eml": save_eml,
            "source_label": source,
            "resume": resume,
        }
        for i, chunk in enumerate(chunks)
    ]
    results: list[dict[str, int]]
    try:
        pool = ProcessPoolExecutor(max_workers=parts)
    except (OSError, RuntimeError):
        # No worker pool can be created (a restricted environment):
        # the chunks still import, one at a time, in-process.
        if not quiet:
            print(
                "Parallel workers unavailable; importing chunks sequentially instead.",
                file=sys.stderr,
            )
        results = []
        for i, job in enumerate(jobs):
            result = _import_chunk(job)
            results.append(result)
            if not quiet:
                print(
                    f"Chunk {i + 1}/{parts} done: "
                    f"{result['imported']} imported, "
                    f"{result['duplicates']} duplicate(s), "
                    f"{result['errors']} error(s).",
                    file=sys.stderr,
                )
    else:
        with pool:
            futures = {pool.submit(_import_chunk, job): i for i, job in enumerate(jobs)}
            results = [{} for _ in jobs]
            for future in as_completed(futures):
                i = futures[future]
                # A worker error propagates here: the merge is aborted
                # and the chunks are left for a retry with --resume.
                results[i] = future.result()
                if not quiet:
                    print(
                        f"Chunk {i + 1}/{parts} done: "
                        f"{results[i]['imported']} imported, "
                        f"{results[i]['duplicates']} duplicate(s), "
                        f"{results[i]['errors']} error(s).",
                        file=sys.stderr,
                    )
    counts: dict[str, int] = {
        key: sum(result.get(key, 0) for result in results) for key in _COUNT_KEYS
    }
    merged = _merge_exports(chunk_exports, exports_dir, parts)
    counts["merged"] = merged
    if log_path is not None:
        _merge_journals(log_path, parts, source, counts)
    shutil.rmtree(chunk_exports, ignore_errors=True)
    shutil.rmtree(chunks_dir, ignore_errors=True)
    return counts
