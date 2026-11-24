"""Tests for scripts/archive_missing.py (offline; no live Gmail)."""

import importlib.util
import sys
from pathlib import Path

import pytest

from gmail_toolkit import gmail_api
from tests.conftest import FakeService

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "archive_missing.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("archive_missing", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[__module__],
    # so the module must be registered before exec_module runs.
    sys.modules["archive_missing"] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()


def _metadata_resource(message_id: str | None, sender: str) -> dict:
    headers = [{"name": "From", "value": sender}]
    if message_id is not None:
        headers.insert(0, {"name": "Message-ID", "value": message_id})
    return {"id": "x", "payload": {"headers": headers}}


def _plant_report(exports_dir: Path, brand: str, sender_dir_name: str) -> Path:
    directory = exports_dir / brand / sender_dir_name
    directory.mkdir(parents=True)
    report = directory / "2021-07-07_0145_test.md"
    report.write_text(
        "---\nMessageID: <msg-1@example.com>\nSubject: test\n---\nbody\n",
        encoding="utf-8",
    )
    return report


# --- query building ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("000webhost.com", "from:000webhost.com"),
        ("  000webhost.com  ", "from:000webhost.com"),
        ("clients@000webhost.com", "from:clients@000webhost.com"),
        ("  clients@000webhost.com\n", "from:clients@000webhost.com"),
    ],
)
def test_build_query(raw: str, expected: str) -> None:
    assert script.build_query(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "\n\t "])
def test_build_query_rejects_empty(raw: str) -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        script.build_query(raw)


# --- confirm() ---


def test_confirm_yes_flag_skips_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(_prompt: str) -> str:
        raise AssertionError("input must not be called with --yes")

    monkeypatch.setattr("builtins.input", _fail)
    assert script.confirm("Go?", assume_yes=True) is True


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("y", True),
        ("Y", True),
        ("yes", True),
        ("YES", True),
        ("  y  ", True),
        ("n", False),
        ("no", False),
        ("", False),
        ("maybe", False),
    ],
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
        _metadata_resource("<a@x>", "Linas from Team Hos. <clients@000webhost.com>"),
        _metadata_resource(None, "noreply@example.com"),
        {},
    ]
    messages = script.extract_live_messages(["g1", "g2", "g3"], responses)
    assert messages[0] == script.LiveMessage(
        gmail_id="g1", message_id="<a@x>", sender="clients@000webhost.com"
    )
    # No Message-ID header: empty id, counted missing by the review.
    assert messages[1] == script.LiveMessage(
        gmail_id="g2", message_id="", sender="noreply@example.com"
    )
    # No payload at all: empty id, and the archive path's "Unknown
    # Sender" fallback parses to the bare address "Unknown" — the
    # script mirrors the archive path, so both agree on the directory.
    assert messages[2] == script.LiveMessage(
        gmail_id="g3", message_id="", sender="Unknown"
    )


# --- review computation (real _DedupeTracker over a tmp exports dir) ---


def test_classify_live(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    _plant_report(exports_dir, "000Webhost", "clients_at_000webhost_com")
    messages = [
        # Already in the planted report.
        script.LiveMessage("g1", "<msg-1@example.com>", "clients@000webhost.com"),
        # Missing, then its duplicate within live.
        script.LiveMessage("g2", "<msg-2@example.com>", "clients@000webhost.com"),
        script.LiveMessage("g3", "<msg-2@example.com>", "clients@000webhost.com"),
        # No Message-ID header: missing, counted singly.
        script.LiveMessage("g4", "", "clients@000webhost.com"),
        # Another sender entirely: missing.
        script.LiveMessage("g5", "<msg-3@example.com>", "other@unknown-domain-xyz.com"),
    ]
    review = script.classify_live(messages, exports_dir)
    assert review.live == 5
    assert review.unique == 4
    assert review.imported == 1
    assert review.missing == 3
    assert review.duplicates == 1
    assert review.missing_gmail_ids == ["g2", "g4", "g5"]


def test_classify_live_empty_exports(tmp_path: Path) -> None:
    review = script.classify_live(
        [script.LiveMessage("g1", "<a@x>", "a@example.com")],
        tmp_path / "exports",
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
    pages = {
        "from:example.com": {
            None: {"messages": [{"id": "g1"}, {"id": "g2"}, {"id": "g3"}]}
        }
    }
    messages = {
        "g1": _metadata_resource("<msg-1@example.com>", "clients@000webhost.com"),
        "g2": _metadata_resource("<msg-2@example.com>", "clients@000webhost.com"),
        "g3": _metadata_resource("<msg-2@example.com>", "clients@000webhost.com"),
    }
    return FakeService(pages_by_query=pages, messages=messages)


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


def test_main_archives_only_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_report(exports_dir, "000Webhost", "clients_at_000webhost_com")
    calls = _patch_flow(monkeypatch, _fake_service())
    code = script.main(
        ["--from", "example.com", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Live messages matching from:example.com: 3" in out
    assert "Unique messages (by Message-ID): 2" in out
    assert "Already archived: 1" in out
    assert "Missing: 1" in out
    assert "Duplicates within live: 1" in out
    assert "Estimated archive cost: ~10 units" in out
    # Only the first occurrence of the missing Message-ID is fetched.
    assert calls["ids"] == ["g2"]
    assert calls["kwargs"]["save_eml"] is True
    assert calls["kwargs"]["label"] is False
    assert "1 archived, 0 skipped." in out


def test_main_nothing_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    exports_dir = tmp_path / "exports"
    _plant_report(exports_dir, "000Webhost", "clients_at_000webhost_com")
    service = FakeService(
        pages_by_query={"from:example.com": {None: {"messages": [{"id": "g1"}]}}},
        messages={
            "g1": _metadata_resource("<msg-1@example.com>", "clients@000webhost.com")
        },
    )
    calls = _patch_flow(monkeypatch, service)
    code = script.main(
        ["--from", "example.com", "--exports-dir", str(exports_dir), "--yes"]
    )
    assert code == 0
    assert "Nothing missing." in capsys.readouterr().out
    assert "ids" not in calls


def test_main_no_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    service = FakeService(pages_by_query={"from:example.com": {None: {"messages": []}}})
    _patch_flow(monkeypatch, service)
    code = script.main(
        ["--from", "example.com", "--exports-dir", str(tmp_path), "--yes"]
    )
    assert code == 0
    assert "No messages found." in capsys.readouterr().out


def test_main_archive_prompt_decline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    calls = _patch_flow(monkeypatch, _fake_service())
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    code = script.main(
        ["--from", "example.com", "--exports-dir", str(tmp_path / "exports")]
    )
    assert code == 0
    assert "Aborted — nothing archived." in capsys.readouterr().out
    assert "ids" not in calls


def test_main_prompts_for_sender(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _fake_service())
    monkeypatch.setattr("builtins.input", lambda _prompt: "example.com")
    code = script.main(["--exports-dir", str(tmp_path / "exports"), "--yes"])
    assert code == 0
    assert "Live messages matching from:example.com: 3" in capsys.readouterr().out


def test_main_empty_sender_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _patch_flow(monkeypatch, _fake_service())
    code = script.main(["--from", "   ", "--exports-dir", str(tmp_path)])
    assert code == 2
    assert "Error: sender must not be empty" in capsys.readouterr().err


def test_main_limit_is_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def _list(_service, query, max_results=None):
        seen["query"] = query
        seen["max_results"] = max_results
        return []

    monkeypatch.setattr(script, "list_message_ids", _list)
    monkeypatch.setattr(script, "get_gmail_service", lambda: object())
    monkeypatch.setattr(script, "_install_quota_limiter", lambda: None)
    code = script.main(["--from", "example.com", "--limit", "3"])
    assert code == 0
    assert seen == {"query": "from:example.com", "max_results": 3}


def test_main_large_count_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ids = [f"g{n}" for n in range(script.LARGE_COUNT_THRESHOLD + 1)]
    service = FakeService(
        pages_by_query={
            "from:example.com": {None: {"messages": [{"id": i} for i in ids]}}
        },
        messages={i: _metadata_resource(f"<{i}@x>", "a@example.com") for i in ids},
    )
    _patch_flow(monkeypatch, service)
    metadata_calls: list = []
    real_metadata = script.batch_get_message_metadata

    def _guarded_metadata(*args, **kwargs):
        metadata_calls.append(True)
        return real_metadata(*args, **kwargs)

    monkeypatch.setattr(script, "batch_get_message_metadata", _guarded_metadata)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    code = script.main(["--from", "example.com", "--exports-dir", str(tmp_path)])
    assert code == 0
    out = capsys.readouterr().out
    assert "Warning: 501 live messages" in out
    assert "Aborted — nothing archived." in out
    assert metadata_calls == []


def test_main_large_count_guard_skipped_by_yes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ids = [f"g{n}" for n in range(script.LARGE_COUNT_THRESHOLD + 1)]
    service = FakeService(
        pages_by_query={
            "from:example.com": {None: {"messages": [{"id": i} for i in ids]}}
        },
        messages={i: _metadata_resource(f"<{i}@x>", "a@example.com") for i in ids},
    )
    calls = _patch_flow(monkeypatch, service)

    def _fail(_prompt: str) -> str:
        raise AssertionError("input must not be called with --yes")

    monkeypatch.setattr("builtins.input", _fail)
    code = script.main(
        ["--from", "example.com", "--exports-dir", str(tmp_path), "--yes"]
    )
    assert code == 0
    assert "Warning:" not in capsys.readouterr().out
    assert len(calls["ids"]) == script.LARGE_COUNT_THRESHOLD + 1
