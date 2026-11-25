"""Tests for scripts/archive_missing_label.py (offline; no live Gmail)."""

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from gmail_toolkit import gmail_api
from gmail_toolkit.index_db import build_index
from tests.conftest import FakeService

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "archive_missing_label.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("archive_missing_label", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[__module__],
    # so the module must be registered before exec_module runs.
    sys.modules["archive_missing_label"] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()


def _metadata_resource(message_id: str | None) -> dict:
    headers = []
    if message_id is not None:
        headers.append({"name": "Message-ID", "value": message_id})
    return {"id": "x", "payload": {"headers": headers}}


def _plant_report(exports_dir: Path, message_id: str) -> Path:
    directory = exports_dir / "Brand" / "sender"
    directory.mkdir(parents=True, exist_ok=True)
    stem = message_id.strip("<>").replace("@", "_")
    report = directory / f"2021-07-07_0145_{stem}.md"
    report.write_text(
        f"---\nMessageID: {message_id}\nSubject: test\n---\nbody\n",
        encoding="utf-8",
    )
    return report


def _build_index(exports_dir: Path) -> Path:
    build_index(exports_dir)
    return exports_dir / "index.db"


def _label_service(label_pages, messages, labels=None):
    return FakeService(
        labels=labels if labels is not None else [{"id": "Label_1", "name": "Coupons"}],
        pages_by_label_ids={("Label_1",): label_pages},
        messages=messages,
    )


# --- label resolution ---


def test_resolve_label_exact() -> None:
    service = _label_service({}, {})
    assert script.resolve_label(service, "Coupons") == ("Label_1", "Coupons")


@pytest.mark.parametrize(
    ("typed", "live"),
    [
        ("coupons", "Coupons"),
        ("COUPONS", "Coupons"),
        ("Vendetta-Online", "Vendetta Online"),
        ("vendetta online", "Vendetta Online"),
        ("  Coupons  ", "Coupons"),
    ],
)
def test_resolve_label_normalized(typed: str, live: str) -> None:
    service = _label_service({}, {}, labels=[{"id": "Label_9", "name": live}])
    assert script.resolve_label(service, typed) == ("Label_9", live)


def test_resolve_label_not_found() -> None:
    service = _label_service({}, {})
    with pytest.raises(ValueError, match="no label named 'Missing'"):
        script.resolve_label(service, "Missing")


def test_resolve_label_ambiguous() -> None:
    service = _label_service(
        {},
        {},
        labels=[
            {"id": "Label_1", "name": "Vendetta Online"},
            {"id": "Label_2", "name": "Vendetta-Online"},
        ],
    )
    with pytest.raises(ValueError, match="multiple labels match"):
        script.resolve_label(service, "vendetta online")


@pytest.mark.parametrize("raw", ["", "   "])
def test_resolve_label_rejects_empty(raw: str) -> None:
    service = _label_service({}, {})
    with pytest.raises(ValueError, match="label must not be empty"):
        script.resolve_label(service, raw)


# --- confirm() ---


def test_confirm_yes_flag_skips_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(_prompt: str) -> str:
        raise AssertionError("input must not be called with --yes")

    monkeypatch.setattr("builtins.input", _fail)
    assert script.confirm("Go?", assume_yes=True) is True


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("y", True), ("Y", True), ("yes", True), ("n", False), ("", False)],
)
def test_confirm_answers(
    monkeypatch: pytest.MonkeyPatch, answer: str, expected: bool
) -> None:
    monkeypatch.setattr("builtins.input", lambda _prompt: answer)
    assert script.confirm("Go?") is expected


def test_confirm_eof_is_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", _raise)
    assert script.confirm("Go?") is False


# --- header extraction ---


def test_extract_live_messages() -> None:
    responses = [
        _metadata_resource("<a@x>"),
        _metadata_resource(None),
        {},
    ]
    messages = script.extract_live_messages(["g1", "g2", "g3"], responses)
    assert messages[0] == script.LiveMessage(gmail_id="g1", message_id="<a@x>")
    # No Message-ID header: empty id, counted missing by the review.
    assert messages[1] == script.LiveMessage(gmail_id="g2", message_id="")
    assert messages[2] == script.LiveMessage(gmail_id="g3", message_id="")


# --- index lookup (real index.db built in a tmp dir) ---


def test_load_archived_message_ids(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    _plant_report(exports_dir, "<msg-1@example.com>")
    _plant_report(exports_dir, "<msg-2@example.com>")
    db_path = _build_index(exports_dir)
    assert script.load_archived_message_ids(db_path) == {
        "<msg-1@example.com>",
        "<msg-2@example.com>",
    }


def test_load_archived_message_ids_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="No index found"):
        script.load_archived_message_ids(tmp_path / "exports" / "index.db")


def test_load_archived_message_ids_corrupt_file(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    db_path.write_text("not a sqlite database", encoding="utf-8")
    with pytest.raises(sqlite3.Error):
        script.load_archived_message_ids(db_path)


def test_load_archived_message_ids_missing_table(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE other (x TEXT)")
    connection.commit()
    connection.close()
    with pytest.raises(sqlite3.Error):
        script.load_archived_message_ids(db_path)


# --- review computation (real index set) ---


def test_classify_live(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    _plant_report(exports_dir, "<msg-1@example.com>")
    archived = script.load_archived_message_ids(_build_index(exports_dir))
    messages = [
        # Already in the index.
        script.LiveMessage("g1", "<msg-1@example.com>"),
        # Missing, then its duplicate within live.
        script.LiveMessage("g2", "<msg-2@example.com>"),
        script.LiveMessage("g3", "<msg-2@example.com>"),
        # No Message-ID header: missing, counted singly.
        script.LiveMessage("g4", ""),
        # A second copy of an archived Message-ID: duplicate, not imported.
        script.LiveMessage("g5", "<msg-1@example.com>"),
    ]
    review = script.classify_live(messages, archived)
    assert review.live == 5
    assert review.unique == 3
    assert review.imported == 1
    assert review.missing == 2
    assert review.duplicates == 2
    assert review.missing_gmail_ids == ["g2", "g4"]


def test_classify_live_empty_index() -> None:
    review = script.classify_live(
        [script.LiveMessage("g1", "<a@x>")],
        set(),
    )
    assert review == script.Review(
        live=1,
        unique=1,
        imported=0,
        missing=1,
        duplicates=0,
        missing_gmail_ids=["g1"],
    )


# --- quota limiter (the script must pace itself like the CLI) ---


def test_quota_limiter_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GMAIL_QUOTA_UNITS_PER_MINUTE", raising=False)
    try:
        script._install_quota_limiter()
        limiter = gmail_api._QUOTA_LIMITER
        assert limiter is not None
        assert limiter.units_per_minute == 2400
        assert limiter.burst == 250
    finally:
        gmail_api.set_quota_limiter(None)


def test_quota_limiter_budget_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GMAIL_QUOTA_UNITS_PER_MINUTE", "100")
    try:
        script._install_quota_limiter()
        limiter = gmail_api._QUOTA_LIMITER
        assert limiter is not None
        assert limiter.units_per_minute == 100
    finally:
        gmail_api.set_quota_limiter(None)


# --- main() flow with a fake service (no network) ---


def _fake_service() -> FakeService:
    return _label_service(
        {None: {"messages": [{"id": "g1"}, {"id": "g2"}, {"id": "g3"}]}},
        {
            "g1": _metadata_resource("<msg-1@example.com>"),
            "g2": _metadata_resource("<msg-2@example.com>"),
            "g3": _metadata_resource("<msg-2@example.com>"),
        },
    )


def _patch_flow(monkeypatch: pytest.MonkeyPatch, service: FakeService):
    monkeypatch.setattr(script, "get_gmail_service", lambda: service)
    monkeypatch.setattr(script, "_install_quota_limiter", lambda: None)
    calls: dict = {}

    def _archive(_service, ids, **kwargs):
        calls["ids"] = list(ids)
        calls["kwargs"] = kwargs
        return (len(ids), 0)

    monkeypatch.setattr(script, "archive_message_ids", _archive)
    return calls


def _plant_indexed_report(exports_dir: Path) -> None:
    _plant_report(exports_dir, "<msg-1@example.com>")
    _build_index(exports_dir)


def test_main_archives_only_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    calls = _patch_flow(monkeypatch, _fake_service())
    code = script.main(
        ["--label", "Coupons", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Label: Coupons (Label_1)" in out
    assert "Live messages in label 'Coupons': 3" in out
    assert "Live messages (Gmail IDs): 3" in out
    assert "Unique messages (by Message-ID): 2" in out
    assert "Already archived: 1" in out
    assert "Missing: 1" in out
    assert "Duplicates within live: 1" in out
    assert "index.db" in out and "index update" in out
    assert "Estimated archive cost: ~10 units" in out
    # Only the first occurrence of the missing Message-ID is fetched.
    assert calls["ids"] == ["g2"]
    assert calls["kwargs"]["save_eml"] is True
    assert calls["kwargs"]["label"] is False
    assert "1 archived, 0 skipped." in out


def test_main_listing_paginates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    service = _label_service(
        {
            None: {
                "messages": [{"id": "g1"}],
                "nextPageToken": "p2",
            },
            "p2": {"messages": [{"id": "g2"}]},
        },
        {
            "g1": _metadata_resource("<msg-1@example.com>"),
            "g2": _metadata_resource("<msg-2@example.com>"),
        },
    )
    calls = _patch_flow(monkeypatch, service)
    code = script.main(
        ["--label", "Coupons", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    assert "Live messages in label 'Coupons': 2" in capsys.readouterr().out
    assert calls["ids"] == ["g2"]


def test_main_nothing_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    service = _label_service(
        {None: {"messages": [{"id": "g1"}]}},
        {"g1": _metadata_resource("<msg-1@example.com>")},
    )
    calls = _patch_flow(monkeypatch, service)
    code = script.main(
        ["--label", "Coupons", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    assert "Nothing missing." in capsys.readouterr().out
    assert "ids" not in calls


def test_main_no_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _label_service({None: {"messages": []}}, {}))
    code = script.main(["--label", "Coupons", "--exports-dir", str(tmp_path), "--yes"])
    assert code == 0
    assert "No messages found." in capsys.readouterr().out


def test_main_archive_prompt_decline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    calls = _patch_flow(monkeypatch, _fake_service())
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    code = script.main(["--label", "Coupons", "--exports-dir", str(exports_dir)])
    assert code == 0
    assert "Aborted — nothing archived." in capsys.readouterr().out
    assert "ids" not in calls


def test_main_prompts_for_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    _patch_flow(monkeypatch, _fake_service())
    monkeypatch.setattr("builtins.input", lambda _prompt: "Coupons")
    code = script.main(["--exports-dir", str(exports_dir), "--yes"])
    assert code == 0
    assert "Live messages in label 'Coupons': 3" in capsys.readouterr().out


def test_main_empty_label_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _fake_service())
    code = script.main(["--label", "   ", "--exports-dir", str(tmp_path)])
    assert code == 2
    assert "Error: label must not be empty" in capsys.readouterr().err


def test_main_unknown_label_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _fake_service())
    code = script.main(["--label", "Missing", "--exports-dir", str(tmp_path)])
    assert code == 2
    assert "Error: no label named 'Missing'" in capsys.readouterr().err


def test_main_missing_index_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _fake_service())
    code = script.main(["--label", "Coupons", "--exports-dir", str(tmp_path), "--yes"])
    assert code == 1
    captured = capsys.readouterr()
    assert "no index found" in captured.err
    assert "gmail-toolkit index update" in captured.err


def test_main_corrupt_index_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    exports_dir.mkdir()
    (exports_dir / "index.db").write_text("not a sqlite database", encoding="utf-8")
    _patch_flow(monkeypatch, _fake_service())
    code = script.main(
        ["--label", "Coupons", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 1
    assert "could not be read" in capsys.readouterr().err


def test_main_no_index_check_skips_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    # No index.db at all: with --no-index-check the run still proceeds
    # and every live message counts as missing.
    calls = _patch_flow(monkeypatch, _fake_service())
    code = script.main(
        [
            "--label",
            "Coupons",
            "--exports-dir",
            str(tmp_path / "exports"),
            "--yes",
            "--no-index-check",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Index check skipped (--no-index-check)" in out
    assert "Already archived: (not checked)" in out
    assert "Missing: 3" in out
    assert calls["ids"] == ["g1", "g2", "g3"]
    assert "3 archived, 0 skipped." in out


def test_main_limit_is_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def _list(_service, label_ids=None, max_results=None):
        seen["label_ids"] = label_ids
        seen["max_results"] = max_results
        return []

    monkeypatch.setattr(script, "list_message_ids", _list)
    monkeypatch.setattr(script, "get_gmail_service", _fake_service)
    monkeypatch.setattr(script, "_install_quota_limiter", lambda: None)
    code = script.main(["--label", "Coupons", "--limit", "3"])
    assert code == 0
    assert seen == {"label_ids": ["Label_1"], "max_results": 3}


def test_main_large_count_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ids = [f"g{n}" for n in range(script.LARGE_COUNT_THRESHOLD + 1)]
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    service = _label_service(
        {None: {"messages": [{"id": i} for i in ids]}},
        {i: _metadata_resource(f"<{i}@x>") for i in ids},
    )
    _patch_flow(monkeypatch, service)
    metadata_calls: list = []
    real_metadata = script.batch_get_message_metadata

    def _guarded_metadata(*args, **kwargs):
        metadata_calls.append(True)
        return real_metadata(*args, **kwargs)

    monkeypatch.setattr(script, "batch_get_message_metadata", _guarded_metadata)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    code = script.main(["--label", "Coupons", "--exports-dir", str(exports_dir)])
    assert code == 0
    out = capsys.readouterr().out
    assert "Warning: 501 live messages" in out
    assert "Aborted — nothing archived." in out
    assert metadata_calls == []


def test_main_large_count_guard_skipped_by_yes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ids = [f"g{n}" for n in range(script.LARGE_COUNT_THRESHOLD + 1)]
    exports_dir = tmp_path / "exports"
    _plant_indexed_report(exports_dir)
    service = _label_service(
        {None: {"messages": [{"id": i} for i in ids]}},
        {i: _metadata_resource(f"<{i}@x>") for i in ids},
    )
    calls = _patch_flow(monkeypatch, service)

    def _fail(_prompt: str) -> str:
        raise AssertionError("input must not be called with --yes")

    monkeypatch.setattr("builtins.input", _fail)
    code = script.main(
        ["--label", "Coupons", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    assert "Warning:" not in capsys.readouterr().out
    assert len(calls["ids"]) == script.LARGE_COUNT_THRESHOLD + 1
