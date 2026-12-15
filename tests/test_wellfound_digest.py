"""Tests for scripts/wellfound_digest.py (offline; no live Gmail)."""

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "wellfound_digest.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("wellfound_digest", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[__module__],
    # so the module must be registered before exec_module runs.
    sys.modules["wellfound_digest"] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()


# --- query building ---


@pytest.mark.parametrize(
    ("sender", "since", "expected"),
    [
        ("team@hi.wellfound.com", None, "from:team@hi.wellfound.com"),
        (
            "team@hi.wellfound.com",
            date(2026, 11, 20),
            "from:team@hi.wellfound.com after:2026/11/20",
        ),
        ("  team@hi.wellfound.com  ", None, "from:team@hi.wellfound.com"),
    ],
)
def test_build_query(sender: str, since: date | None, expected: str) -> None:
    assert script.build_query(sender, since) == expected


def test_build_query_empty_sender() -> None:
    with pytest.raises(ValueError, match="sender must not be empty"):
        script.build_query("   ")


def test_resolve_since_days_and_since_conflict() -> None:
    with pytest.raises(ValueError, match="only one of --days and --since"):
        script.resolve_since(2, "2026-11-20")


def test_resolve_since_bad_date() -> None:
    with pytest.raises(ValueError, match="--since must be YYYY-MM-DD"):
        script.resolve_since(None, "20-11-2026")


def test_resolve_since_zero_days() -> None:
    with pytest.raises(ValueError, match="--days must be a positive integer"):
        script.resolve_since(0, None)


# --- URL sanitizing ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
        ),
        (
            "https://www.wellfound.com/jobs/3626403-software-engineer-full-stack",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
        ),
        (
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack"
            "?utm_source=digest&utm_medium=email&utm_campaign=daily",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
        ),
        (
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack"
            "?utm_source=digest&ref=abc",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack?ref=abc",
        ),
        (
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack#top",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
        ),
        (
            "https://click.wellfound.com/track?url="
            "https%3A%2F%2Fwellfound.com%2Fjobs%2F3626403-software-engineer-full-stack",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack",
        ),
        (
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack"
            "?utm_source=digest&amp;ref=abc",
            "https://wellfound.com/jobs/3626403-software-engineer-full-stack?ref=abc",
        ),
    ],
)
def test_sanitize_job_url(raw: str, expected: str) -> None:
    assert script.sanitize_job_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://wellfound.com/jobs",  # no job id
        "https://wellfound.com/companies/honey-homes",  # company page
        "https://example.com/jobs/3626403-software-engineer-full-stack",
        "https://wellfound.com/unsubscribe?token=abc",
        "https://tracking.example.com/pixel.gif",
        "",
        "not a url",
    ],
)
def test_sanitize_job_url_rejects_non_jobs(raw: str) -> None:
    assert script.sanitize_job_url(raw) is None


def test_sanitize_job_url_redirect_to_other_host_not_unwrapped() -> None:
    assert (
        script.sanitize_job_url(
            "https://click.example.com/track?url=https://example.com/jobs/1-x"
        )
        is None
    )


# --- link harvesting ---

HTML_DIGEST = (
    "<html><body>\n"
    "<p>New jobs for you:</p>\n"
    '<p><a href="https://wellfound.com/jobs/3626403-software-engineer-full-stack'
    '?utm_source=digest">Software Engineer, Full Stack</a> at Honey Homes</p>\n'
    '<p><a href="https://wellfound.com/jobs/4734883-python-developer">'
    "Python Developer</a></p>\n"
    '<p><a href="https://wellfound.com/jobs/3626403-software-engineer-full-stack">'
    "Software Engineer, Full Stack</a></p>\n"
    '<p><a href="https://wellfound.com/jobs/5109105-sr-python-developer-agent-runtime-mcp">'
    "View job</a></p>\n"
    '<p><a href="https://wellfound.com/unsubscribe?token=abc">Unsubscribe</a></p>\n'
    "</body></html>"
)

TEXT_DIGEST = (
    "New jobs for you:\n"
    "Software Engineer, Full Stack\n"
    "https://wellfound.com/jobs/3626403-software-engineer-full-stack?utm_medium=email\n"
    "Python Developer\n"
    "https://wellfound.com/jobs/4734883-python-developer\n"
)


def test_harvest_job_links_html() -> None:
    jobs = script.harvest_job_links(HTML_DIGEST, None)
    assert [(job["job_id"], job["title"]) for job in jobs] == [
        ("3626403", "Software Engineer, Full Stack"),
        ("4734883", "Python Developer"),
        ("5109105", None),  # "View job" is a generic label, not a title
    ]
    assert jobs[0]["url"] == (
        "https://wellfound.com/jobs/3626403-software-engineer-full-stack"
    )


def test_harvest_job_links_text() -> None:
    jobs = script.harvest_job_links(None, TEXT_DIGEST)
    assert [(job["job_id"], job["title"]) for job in jobs] == [
        ("3626403", None),
        ("4734883", None),
    ]


def test_harvest_job_links_empty() -> None:
    assert (
        script.harvest_job_links(
            "<html><body>No jobs today.</body></html>", "No jobs today."
        )
        == []
    )


# --- .eml extraction ---


def _eml_bytes(
    subject: str, message_id: str, date: str, html_body: str, text_body: str
) -> bytes:
    text = (
        f"Date: {date}\n"
        f"Subject: {subject}\n"
        f"Message-ID: {message_id}\n"
        'From: "Wellfound" <team@hi.wellfound.com>\n'
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/alternative; boundary="BOUNDARY"\n'
        "\n"
        "--BOUNDARY\n"
        'Content-Type: text/plain; charset="utf-8"\n'
        "\n"
        f"{text_body}\n"
        "--BOUNDARY\n"
        'Content-Type: text/html; charset="utf-8"\n'
        "\n"
        f"{html_body}\n"
        "--BOUNDARY--\n"
    )
    return text.encode("utf-8")


def test_extract_jobs_from_eml(tmp_path: Path) -> None:
    eml = tmp_path / "digest.eml"
    eml.write_bytes(
        _eml_bytes(
            "Your daily jobs from Wellfound",
            "<digest-1@wellfound.com>",
            "Tue, 25 Nov 2026 08:00:00 +0000",
            HTML_DIGEST,
            TEXT_DIGEST,
        )
    )
    digest = script.extract_jobs_from_eml(eml)
    assert digest.message_id == "<digest-1@wellfound.com>"
    assert digest.subject == "Your daily jobs from Wellfound"
    assert digest.date == "2026-11-25"
    assert [job["job_id"] for job in digest.jobs] == ["3626403", "4734883", "5109105"]


def test_extract_jobs_from_eml_no_jobs(tmp_path: Path) -> None:
    eml = tmp_path / "empty.eml"
    eml.write_bytes(
        _eml_bytes(
            "No new jobs today",
            "<digest-2@wellfound.com>",
            "Tue, 25 Nov 2026 08:00:00 +0000",
            "<html><body>No new jobs today.</body></html>",
            "No new jobs today.",
        )
    )
    digest = script.extract_jobs_from_eml(eml)
    assert digest.jobs == []


def test_extract_digest_jobs_dedupes_across_messages(tmp_path: Path) -> None:
    sender_dir = tmp_path / "Wellfound" / "team_at_hi_wellfound_com"
    sender_dir.mkdir(parents=True)
    (sender_dir / "a.eml").write_bytes(
        _eml_bytes(
            "Digest A",
            "<digest-a@wellfound.com>",
            "Tue, 25 Nov 2026 08:00:00 +0000",
            HTML_DIGEST,
            TEXT_DIGEST,
        )
    )
    (sender_dir / "b.eml").write_bytes(
        _eml_bytes(
            "Digest B",
            "<digest-b@wellfound.com>",
            "Wed, 26 Nov 2026 08:00:00 +0000",
            HTML_DIGEST,
            TEXT_DIGEST,
        )
    )
    (sender_dir / "c.eml").write_bytes(
        _eml_bytes(
            "Digest C",
            "<digest-c@wellfound.com>",
            "Thu, 27 Nov 2026 08:00:00 +0000",
            "<html><body>Nothing new.</body></html>",
            "Nothing new.",
        )
    )
    jobs, unparsed, unreadable = script.extract_digest_jobs(sender_dir)
    # Same three job links in both digests: one record each, first source wins.
    assert [job["job_id"] for job in jobs] == ["3626403", "4734883", "5109105"]
    assert jobs[0]["source_message_id"] == "<digest-a@wellfound.com>"
    assert jobs[0]["company"] is None  # never guessed in v1
    assert [message.subject for message in unparsed] == ["Digest C"]
    assert unreadable == []


def test_extract_digest_jobs_unreadable_counted(tmp_path: Path) -> None:
    sender_dir = tmp_path / "Wellfound" / "team_at_hi_wellfound_com"
    sender_dir.mkdir(parents=True)
    # An .eml with no text or HTML part (attachment only) cannot be
    # read for jobs, so it counts as unreadable, not unparsed.
    (sender_dir / "bad.eml").write_bytes(
        b"Date: Tue, 25 Nov 2026 08:00:00 +0000\n"
        b"Subject: attachment only\n"
        b"Message-ID: <bad@wellfound.com>\n"
        b'From: "Wellfound" <team@hi.wellfound.com>\n'
        b"MIME-Version: 1.0\n"
        b"Content-Type: application/octet-stream\n"
        b"Content-Transfer-Encoding: base64\n"
        b"\n"
        b"aGVsbG8=\n"
    )
    jobs, unparsed, unreadable = script.extract_digest_jobs(sender_dir)
    assert jobs == []
    assert unparsed == []
    assert len(unreadable) == 1


# --- classify (live-vs-local), reusing the archive_missing pattern ---


def _metadata_resource(message_id: str | None, sender: str) -> dict:
    headers = [{"name": "From", "value": sender}]
    if message_id is not None:
        headers.insert(0, {"name": "Message-ID", "value": message_id})
    return {"id": "x", "payload": {"headers": headers}}


def _plant_report(exports_dir: Path, brand: str, sender_dir_name: str) -> Path:
    directory = exports_dir / brand / sender_dir_name
    directory.mkdir(parents=True)
    report = directory / "2026-11-25_0800_test.md"
    report.write_text(
        "---\nMessageID: <digest-1@wellfound.com>\nSubject: test\n---\nbody\n",
        encoding="utf-8",
    )
    return report


def test_classify_live(tmp_path: Path) -> None:
    exports_dir = tmp_path / "exports"
    brand = script.resolve_brand("team@hi.wellfound.com")
    sender_dir = script.sender_directory_path(
        exports_dir, brand, "team@hi.wellfound.com"
    )
    _plant_report(exports_dir, brand, sender_dir.name)
    live = script.extract_live_messages(
        ["g1", "g2", "g3"],
        [
            _metadata_resource("<digest-1@wellfound.com>", "team@hi.wellfound.com"),
            _metadata_resource("<digest-9@wellfound.com>", "team@hi.wellfound.com"),
            _metadata_resource("<digest-1@wellfound.com>", "team@hi.wellfound.com"),
        ],
    )
    review = script.classify_live(live, exports_dir)
    assert (review.live, review.unique, review.imported, review.missing) == (3, 2, 1, 1)
    assert review.duplicates == 1
    assert review.missing_gmail_ids == ["g2"]


# --- extract-only main() run (offline, no Gmail) ---


def test_main_extract_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exports_dir = tmp_path / "exports"
    brand = script.resolve_brand("team@hi.wellfound.com")
    sender_dir = script.sender_directory_path(
        exports_dir, brand, "team@hi.wellfound.com"
    )
    sender_dir.mkdir(parents=True)
    (sender_dir / "digest.eml").write_bytes(
        _eml_bytes(
            "Your daily jobs from Wellfound",
            "<digest-1@wellfound.com>",
            "Tue, 25 Nov 2026 08:00:00 +0000",
            HTML_DIGEST,
            TEXT_DIGEST,
        )
    )
    out = tmp_path / "jobs.json"
    code = script.main(
        [
            "--extract",
            "--from",
            "team@hi.wellfound.com",
            "--exports-dir",
            str(exports_dir),
            "--output",
            str(out),
        ]
    )
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["meta"]["format"] == "unverified"
    assert payload["meta"]["jobs_found"] == 3
    assert [job["job_id"] for job in payload["jobs"]] == [
        "3626403",
        "4734883",
        "5109105",
    ]
    assert payload["meta"]["messages_unparsed"] == 0
    assert "Wrote 3 job(s)" in capsys.readouterr().out
