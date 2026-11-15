"""Labels rederive-brands tests: plan-first Brand rewrites in reports."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import gmail_toolkit.labels_rederive_brands as rederive
from gmail_toolkit.cli.main import app

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI colour codes from CLI output."""
    return _ANSI_RE.sub("", text)


def _report(folder: Path, brand: str | None, name: str) -> Path:
    """One fake report under *folder*/<sender>/, with or without frontmatter."""
    sender_dir = folder / "someone_at_example_com"
    sender_dir.mkdir(parents=True, exist_ok=True)
    if brand is None:
        body = "No frontmatter here.\n"
    else:
        body = (
            "---\n"
            f"Brand: {brand}\n"
            "Subject: Fictional order\n"
            "Labels: ['Inbox']\n"
            "---\n"
            "\n"
            "Body text with a Brand: Homedepot mention that must stay.\n"
        )
    path = sender_dir / name
    path.write_text(body, encoding="utf-8")
    return path


def _exports_dir(tmp_path: Path) -> Path:
    """Fake exports dir: drifted, matching, Individual, and odd files."""
    exports = tmp_path / "exports"
    homedepot = exports / "Home Depot"
    homedepot.mkdir(parents=True)
    _report(homedepot, "Homedepot", "2026-01-01_0000_One.md")
    _report(homedepot, "Homedepot", "2026-01-02_0000_Two.md")
    _report(homedepot, "Home Depot", "2026-01-03_0000_Three.md")
    _report(homedepot, None, "2026-01-04_0000_Four.md")
    # A .eml sibling and a .md inside a .attachments dir are not reports.
    (homedepot / "someone_at_example_com" / "note.eml").write_text(
        "Brand: Homedepot\n", encoding="utf-8"
    )
    attach = homedepot / "someone_at_example_com" / "2026-01-01_0000_One.attachments"
    attach.mkdir(parents=True)
    (attach / "note.md").write_text("Brand: Homedepot\n", encoding="utf-8")
    individual = exports / "Individual"
    individual.mkdir(parents=True)
    _report(individual, "Individual", "2026-01-01_0000_One.md")
    acme = exports / "Acme"
    acme.mkdir(parents=True)
    _report(acme, "Acme", "2026-01-01_0000_One.md")
    (exports / "index.db").write_text("not a directory", encoding="utf-8")
    return exports


def test_build_plan_groups_by_folder(tmp_path: Path) -> None:
    plan = rederive.build_rederive_plan(_exports_dir(tmp_path))
    assert [
        (op.folder, op.old_brand, op.new_brand, op.reports) for op in plan.folders
    ] == [
        ("Home Depot", "Homedepot", "Home Depot", 2),
    ]
    assert plan.report_count == 2
    assert plan.matching == 3  # Home Depot already right + Individual + Acme
    assert plan.skipped == 1  # the report with no frontmatter
    assert len(plan.files[("Home Depot", "Homedepot")]) == 2


def test_plan_only_changes_nothing(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    before = {path: path.read_bytes() for path in exports.rglob("*.md")}
    plan = rederive.build_rederive_plan(exports)
    assert plan.report_count == 2
    result = runner.invoke(
        app, ["labels", "rederive-brands", "--exports-dir", str(exports)]
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "1 folder(s) with a Brand/folder mismatch" in output
    assert "Home Depot: 'Homedepot' -> 'Home Depot': 2 report(s)" in output
    assert "Plan only — re-run with --apply to execute it." in output
    assert "index update" in output
    assert {path: path.read_bytes() for path in exports.rglob("*.md")} == before


def test_apply_rewrites_only_the_brand_line(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    target = (
        exports / "Home Depot" / "someone_at_example_com" / "2026-01-01_0000_One.md"
    )
    original = target.read_text(encoding="utf-8")
    plan = rederive.build_rederive_plan(exports)
    result = rederive.apply_rederive_plan(plan)
    assert result.changed == 2
    assert result.failed == []
    new_text = target.read_text(encoding="utf-8")
    # Only the Brand line changed; everything else is byte-identical,
    # including the "Brand: Homedepot" mention in the body.
    assert new_text == original.replace("Brand: Homedepot\n", "Brand: Home Depot\n", 1)
    assert "Body text with a Brand: Homedepot mention that must stay." in new_text
    # A second run is a no-op: the Brand already matches the folder.
    assert rederive.build_rederive_plan(exports).folders == []


def test_cli_apply_rewrites_and_prints_index_step(
    tmp_path: Path,
) -> None:
    exports = _exports_dir(tmp_path)
    result = runner.invoke(
        app,
        ["labels", "rederive-brands", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 0, _plain(result.output)
    output = _plain(result.output)
    assert "2 report(s) rewritten, 0 skipped, 0 failed." in output
    assert "Run `gmail-toolkit index update`" in output
    # Matching reports and the Individual no-op were untouched.
    untouched = (
        exports / "Individual" / "someone_at_example_com" / "2026-01-01_0000_One.md"
    )
    assert "Brand: Individual\n" in untouched.read_text(encoding="utf-8")
    # The .eml sibling was never touched.
    eml = exports / "Home Depot" / "someone_at_example_com" / "note.eml"
    assert eml.read_text(encoding="utf-8") == "Brand: Homedepot\n"


def test_plan_csv_contents(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    plan = rederive.build_rederive_plan(exports)
    out = tmp_path / "plan.csv"
    rederive.write_rederive_plan_csv(plan, out)
    with out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [set(row) for row in rows] == [
        {"folder", "old_brand", "new_brand", "reports"}
    ] * len(rows)
    assert rows == [
        {
            "folder": "Home Depot",
            "old_brand": "Homedepot",
            "new_brand": "Home Depot",
            "reports": "2",
        },
    ]


def test_cli_plan_output_csv(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    out = tmp_path / "plan.csv"
    result = runner.invoke(
        app,
        [
            "labels",
            "rederive-brands",
            "--exports-dir",
            str(exports),
            "--plan-output",
            str(out),
        ],
    )
    assert result.exit_code == 0, _plain(result.output)
    assert f"Plan written to {out}" in _plain(result.output)
    assert out.is_file()


def test_per_file_failure_does_not_stop_the_rest(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    # A block-scalar Brand parses to the old spelling (a mismatch)
    # but has no single Brand line to rewrite, so it fails per-file.
    bad = exports / "Home Depot" / "someone_at_example_com"
    (bad / "2026-01-05_0000_Bad.md").write_text(
        "---\nBrand: |\n  Homedepot\nSubject: Fictional\n---\n\nBody\n",
        encoding="utf-8",
    )
    plan = rederive.build_rederive_plan(exports)
    assert plan.report_count == 3
    result = rederive.apply_rederive_plan(plan)
    assert result.changed == 2
    assert len(result.failed) == 1
    assert "2026-01-05_0000_Bad.md" in result.failed[0]
    # The failed file was left exactly as it was, not half-rewritten.
    assert (bad / "2026-01-05_0000_Bad.md").read_text(
        encoding="utf-8"
    ) == "---\nBrand: |\n  Homedepot\nSubject: Fictional\n---\n\nBody\n"


def test_cli_apply_with_failure_exits_nonzero(tmp_path: Path) -> None:
    exports = _exports_dir(tmp_path)
    bad = exports / "Home Depot" / "someone_at_example_com"
    (bad / "2026-01-05_0000_Bad.md").write_text(
        "---\nBrand: |\n  Homedepot\nSubject: Fictional\n---\n\nBody\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        ["labels", "rederive-brands", "--exports-dir", str(exports), "--apply"],
    )
    assert result.exit_code == 1, _plain(result.output)
    assert "2 report(s) rewritten, 0 skipped, 1 failed." in _plain(result.output)


def test_build_plan_rejects_missing_exports_dir(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no such exports directory"):
        rederive.build_rederive_plan(tmp_path / "missing")
