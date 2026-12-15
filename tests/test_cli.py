"""End-to-end CLI tests against the fake Gmail service (no live Gmail)."""

from __future__ import annotations

import csv
import json

from typer.testing import CliRunner

from gmail_toolkit import gmail_api
from gmail_toolkit.cli import archive_sender as archive_module
from gmail_toolkit.cli import batch_archive, get_digest, organize_sender, scrape_senders
from gmail_toolkit.cli.main import app
from tests.conftest import FakeService, make_payload

runner = CliRunner()


def _patch_service(monkeypatch, module, service):
    monkeypatch.setattr(module, "get_gmail_service", lambda: service)


def test_cli_help_and_version():
    assert runner.invoke(app, ["--help"]).exit_code == 0
    assert runner.invoke(app, ["scrape", "--help"]).exit_code == 0
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "gmail-toolkit 2.71.3" in result.output


def test_log_file_records_api_calls(monkeypatch, tmp_path):
    """--log-file writes every Gmail API call to a reviewable file."""
    from gmail_toolkit.cli import filters as filters_module

    monkeypatch.setattr(
        filters_module,
        "get_gmail_service",
        lambda: FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}]),
    )
    log_path = tmp_path / "api.log"
    output = tmp_path / "filters.json"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "--log-file",
                str(log_path),
                "filters",
                "list",
                "--output",
                str(output),
            ],
        )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "settings.filters.list" in content
    assert "succeeded" in content


def test_log_file_keeps_library_noise_out(monkeypatch, tmp_path):
    """--log-file without --verbose keeps urllib3 DEBUG out of both outputs.

    Regression test for the 2.46.0 live run, where the log-file setup
    dropped the root logger to DEBUG and the terminal filled with
    urllib3 connection lines. The file carries toolkit records only.
    """
    import logging

    from gmail_toolkit.cli import filters as filters_module

    service = FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}])
    filters_obj = service.settings_api._filters
    orig_list = filters_obj.list

    def noisy_list(**kwargs):
        logging.getLogger("urllib3.connectionpool").debug(
            "Starting new HTTPS connection (1): oauth2.googleapis.com:443"
        )
        return orig_list(**kwargs)

    filters_obj.list = noisy_list
    monkeypatch.setattr(filters_module, "get_gmail_service", lambda: service)
    log_path = tmp_path / "api.log"
    output = tmp_path / "filters.json"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "--log-file",
                str(log_path),
                "filters",
                "list",
                "--output",
                str(output),
            ],
        )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "settings.filters.list" in content
    assert "urllib3" not in content
    assert "Starting new HTTPS connection" not in content
    assert "Starting new HTTPS connection" not in result.output


def test_log_file_has_run_header(monkeypatch, tmp_path):
    """--log-file runs start with a header line naming the run."""
    from gmail_toolkit.cli import filters as filters_module

    monkeypatch.setattr(
        filters_module,
        "get_gmail_service",
        lambda: FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}]),
    )
    log_path = tmp_path / "api.log"
    output = tmp_path / "filters.json"
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "--log-file",
                str(log_path),
                "filters",
                "list",
                "--output",
                str(output),
            ],
        )
    assert result.exit_code == 0, result.output
    content = log_path.read_text(encoding="utf-8")
    assert "Run started" in content
    assert "version 2.71.3" in content


def test_command_words():
    """The command path is the leading non-option tokens, globals skipped."""
    from gmail_toolkit.cli.main import _command_words

    cases = [
        (["labels", "cleanup"], ["labels", "cleanup"]),
        (["--log-file", "api.log", "labels", "cleanup"], ["labels", "cleanup"]),
        (["--log-file=api.log", "filters", "list"], ["filters", "list"]),
        (["--verbose", "archive", "recent", "--limit", "1"], ["archive", "recent"]),
        (["serve"], ["serve"]),
        (["--version"], []),
        ([], []),
        (["labels", "cleanup", "--dry-run"], ["labels", "cleanup"]),
        (["messages", "extract-deals"], ["messages", "extract-deals"]),
    ]
    for argv, expected in cases:
        assert _command_words(argv) == expected, argv
    assert _command_words(["--help"]) == []


def _invoke_filters_list(monkeypatch, tmp_path):
    """Invoke `filters list` with a fake service, cwd in tmp_path."""
    import sys

    from gmail_toolkit.cli import filters as filters_module

    monkeypatch.setattr(
        filters_module,
        "get_gmail_service",
        lambda: FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}]),
    )
    output = tmp_path / "filters.json"
    monkeypatch.setattr(
        sys, "argv", ["gmail-toolkit", "filters", "list", "--output", str(output)]
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        return runner.invoke(app, ["filters", "list", "--output", str(output)])


def test_auto_log_file_created_per_run(monkeypatch, tmp_path):
    """Without --log-file, a run writes its own file under logs/<command>/."""
    import re

    monkeypatch.setenv("GMAIL_AUTO_LOG", "1")
    result = _invoke_filters_list(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    logs_dir = tmp_path / "logs" / "filters" / "list"
    assert logs_dir.is_dir()
    files = list(logs_dir.iterdir())
    assert len(files) == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{6}\.log", files[0].name)
    content = files[0].read_text(encoding="utf-8")
    assert "Run started" in content
    assert "version 2.71.3" in content
    assert "settings.filters.list" in content
    # Separator-normalized: Windows prints logs\filters\list\...
    assert "Logging to logs/filters/list/" in result.output.replace("\\", "/")


def test_quota_limiter_installed_by_cli(monkeypatch, tmp_path):
    """Every run installs the 2,400/min pacer before the subcommand."""
    result = _invoke_filters_list(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    limiter = gmail_api._QUOTA_LIMITER
    assert limiter is not None
    assert limiter.units_per_minute == 2400


def test_quota_limiter_budget_from_env(monkeypatch, tmp_path):
    """GMAIL_QUOTA_UNITS_PER_MINUTE overrides the pacer budget."""
    monkeypatch.setenv("GMAIL_QUOTA_UNITS_PER_MINUTE", "100")
    result = _invoke_filters_list(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    limiter = gmail_api._QUOTA_LIMITER
    assert limiter is not None
    assert limiter.units_per_minute == 100


def test_quota_limiter_bad_env_value_warns_and_uses_default(monkeypatch, tmp_path):
    """A non-numeric budget warns and falls back to 2,400/min."""
    monkeypatch.setenv("GMAIL_QUOTA_UNITS_PER_MINUTE", "abc")
    result = _invoke_filters_list(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    assert "GMAIL_QUOTA_UNITS_PER_MINUTE='abc' is not a number" in result.output
    limiter = gmail_api._QUOTA_LIMITER
    assert limiter is not None
    assert limiter.units_per_minute == 2400


def test_auto_log_disabled_by_env(monkeypatch, tmp_path):
    """GMAIL_AUTO_LOG=0 means no automatic log file."""
    monkeypatch.setenv("GMAIL_AUTO_LOG", "0")
    result = _invoke_filters_list(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "logs").exists()
    assert "Logging to" not in result.output


def test_log_file_overrides_auto_log(monkeypatch, tmp_path):
    """--log-file wins over the automatic per-run file."""
    import sys

    from gmail_toolkit.cli import filters as filters_module

    monkeypatch.setenv("GMAIL_AUTO_LOG", "1")
    monkeypatch.setattr(
        filters_module,
        "get_gmail_service",
        lambda: FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}]),
    )
    log_path = tmp_path / "custom.log"
    output = tmp_path / "filters.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["gmail-toolkit", "--log-file", str(log_path), "filters", "list"],
    )
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app,
            [
                "--log-file",
                str(log_path),
                "filters",
                "list",
                "--output",
                str(output),
            ],
        )
    assert result.exit_code == 0, result.output
    assert log_path.is_file()
    assert not (tmp_path / "logs").exists()


def test_no_auto_log_without_subcommand(monkeypatch, tmp_path):
    """A bare invocation (usage error) leaves no log file behind."""
    import sys

    monkeypatch.setenv("GMAIL_AUTO_LOG", "1")
    monkeypatch.setattr(sys, "argv", ["gmail-toolkit"])
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, [])
    assert result.exit_code == 2, result.output
    assert not (tmp_path / "logs").exists()


def test_scrape_writes_sorted_csv(monkeypatch, tmp_path, fake_service):
    _patch_service(monkeypatch, scrape_senders, fake_service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["scrape", "discovery", "--max-results", "10"])
    assert result.exit_code == 0, result.output
    rows = list(
        csv.DictReader(
            (tmp_path / "exports" / "Contact_Directory.csv").open(
                newline="", encoding="utf-8"
            )
        )
    )
    assert rows == [{"Sender": "Fictional Sender <sender@example.com>", "Count": "1"}]


def test_archive_writes_markdown_and_sources(monkeypatch, tmp_path, fake_service):
    _patch_service(monkeypatch, archive_module, fake_service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["archive", "contact", "sender@example.com"])
    assert result.exit_code == 0, result.output
    sender_dir = tmp_path / "exports" / "Example" / "sender_at_example_com"
    reports = list(sender_dir.glob("*.md"))
    assert len(reports) == 1
    assert "Category**: Meeting" in reports[0].read_text(encoding="utf-8")
    assert list((sender_dir / "SourceFiles").glob("*.json"))


def test_archive_no_messages(monkeypatch, tmp_path):
    service = FakeService(pages={None: {"messages": []}})
    _patch_service(monkeypatch, archive_module, service)
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["archive", "contact", "nobody@example.com"])
    assert result.exit_code == 0
    assert "No messages found." in result.output


def test_organize_dry_run_makes_no_changes(monkeypatch, fake_service):
    _patch_service(monkeypatch, organize_sender, fake_service)
    result = runner.invoke(
        app, ["organize", "labels", "sender@example.com", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "Dry run: would move 1 message(s)" in result.output
    assert fake_service.messages_api.batch_modify_calls == []
    assert fake_service.labels_api.created == []


def test_organize_apply_uses_batch_modify(monkeypatch, fake_service):
    _patch_service(monkeypatch, organize_sender, fake_service)
    result = runner.invoke(app, ["organize", "labels", "sender@example.com"])
    assert result.exit_code == 0, result.output
    assert "Moved 1 message(s)" in result.output
    assert len(fake_service.messages_api.batch_modify_calls) == 1
    body = fake_service.messages_api.batch_modify_calls[0]["body"]
    assert body["removeLabelIds"] == ["INBOX"]
    assert body["ids"] == ["msg-1"]


def test_digest_prints_table(monkeypatch, fake_service):
    _patch_service(monkeypatch, get_digest, fake_service)
    result = runner.invoke(app, ["digest", "summarize", "--days", "1", "--limit", "5"])
    assert result.exit_code == 0, result.output
    assert "Security alert: meeting invite" in result.output


def test_restore_rebuilds_from_saved_json(tmp_path):
    payload = make_payload()
    target = tmp_path / "exports" / "Example" / "sender_at_example_com" / "SourceFiles"
    target.mkdir(parents=True)
    (target / "2026-07-21_1000_Subject.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    result = runner.invoke(app, ["restore", "rebuild", str(tmp_path / "exports")])
    assert result.exit_code == 0, result.output
    report = target.parent / "2026-07-21_1000_Subject.md"
    assert report.exists()
    assert "Category**: Meeting" in report.read_text(encoding="utf-8")


def test_restore_skips_payload_that_breaks_generation(tmp_path, monkeypatch):
    # A payload that parses but breaks Markdown generation must skip one
    # report, not abort the whole rebuild.
    import gmail_toolkit.cli.restore_metadata as restore_module

    payload = make_payload()
    target = tmp_path / "exports" / "Example" / "sender_at_example_com" / "SourceFiles"
    target.mkdir(parents=True)
    (target / "2026-07-21_1000_Subject.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )

    def _failing_generate(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(restore_module, "generate_forensic_markdown", _failing_generate)
    result = runner.invoke(app, ["restore", "rebuild", str(tmp_path / "exports")])
    assert result.exit_code == 0, result.output
    assert "Skipping" in result.output
    assert not (target.parent / "2026-07-21_1000_Subject.md").exists()


def test_restore_missing_path_exits_nonzero():
    result = runner.invoke(app, ["restore", "rebuild", "/definitely/not/here"])
    assert result.exit_code == 1


def test_batch_process_reads_csv_and_archives(monkeypatch, tmp_path, fake_service):
    _patch_service(monkeypatch, batch_archive, fake_service)
    exports = tmp_path / "exports"
    exports.mkdir()
    with (exports / "Contact_Directory.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["Sender", "Count"])
        writer.writerow(["Fictional Sender <sender@example.com>", "1"])
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["batch", "process", "--batch-size", "1"])
    assert result.exit_code == 0, result.output
    assert list((tmp_path / "exports" / "Example").rglob("*.md"))


def test_batch_process_accepts_brands_file(monkeypatch, tmp_path, fake_service):
    _patch_service(monkeypatch, batch_archive, fake_service)
    exports = tmp_path / "exports"
    exports.mkdir()
    brands = tmp_path / "brands.json"
    brands.write_text('{"example.com": "CustomBrand"}', encoding="utf-8")
    with (exports / "Contact_Directory.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(["Sender", "Count"])
        writer.writerow(["Fictional Sender <sender@example.com>", "1"])
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(
            app, ["batch", "process", "--batch-size", "1", "--brands", str(brands)]
        )
    assert result.exit_code == 0, result.output
    assert list((tmp_path / "exports" / "CustomBrand").rglob("*.md"))


def test_batch_process_missing_csv_exits_nonzero(monkeypatch, tmp_path):
    with monkeypatch.context() as patch:
        patch.chdir(tmp_path)
        result = runner.invoke(app, ["batch", "process"])
    assert result.exit_code == 1
