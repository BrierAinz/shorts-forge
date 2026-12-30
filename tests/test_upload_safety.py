from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import URLError

import pytest

from youtube_uploader import (
    REQUIRED_SCOPE,
    Credentials,
    SubmissionUnknownError,
    UploadAPIError,
    UploadAttemptLedger,
    UploadAuthError,
    YouTubeUploader,
    write_credentials,
)


def credentials_json(*, token_uri: str = "https://oauth2.googleapis.com/token") -> str:
    return json.dumps(
        {
            "access_token": "fake-access",
            "refresh_token": "fake-refresh",
            "client_id": "fake-client",
            "client_secret": "fake-secret",
            "token_uri": token_uri,
            "expiry": 9999999999.0,
            "scopes": [REQUIRED_SCOPE],
        }
    )


def ready_entry(tmp_path: Path) -> dict:
    video = tmp_path / "short.mp4"
    video.write_bytes(b"FAKE-MP4" * 32)
    return {
        "slug": "safe-short",
        "status": "ok",
        "titulo": "Safe short",
        "duracion_s": 30.0,
        "video": str(video),
    }


def test_accept_then_disconnect_becomes_durable_unknown_and_blocks_restart(
    tmp_path: Path,
) -> None:
    credentials = tmp_path / "credentials.json"
    ledger_path = tmp_path / "attempts.json"
    credentials.write_text(credentials_json(), encoding="utf-8")
    entry = ready_entry(tmp_path)
    calls = 0

    def accepted_then_disconnected(url, body, headers):
        nonlocal calls
        calls += 1
        raise URLError("connection lost after server accepted bytes")

    uploader = YouTubeUploader(
        credentials_path=credentials,
        dry_run=False,
        upload_transport=accepted_then_disconnected,
        attempt_ledger_path=ledger_path,
    )
    with pytest.raises(UploadAPIError):
        uploader.upload(entry)

    ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
    attempt = next(iter(ledger_data["attempts"].values()))
    assert attempt["state"] == "submission_unknown"
    attempt_id = attempt["attempt_id"]

    restarted = YouTubeUploader(
        credentials_path=credentials,
        dry_run=False,
        upload_transport=accepted_then_disconnected,
        attempt_ledger_path=ledger_path,
    )
    with pytest.raises(SubmissionUnknownError, match="reconcile before retry"):
        restarted.upload(entry)
    assert calls == 1
    assert UploadAttemptLedger(ledger_path).get(attempt_id)["state"] == "submission_unknown"


def test_success_is_confirmed_with_attempt_and_video_identity(tmp_path: Path) -> None:
    credentials = tmp_path / "credentials.json"
    ledger_path = tmp_path / "attempts.json"
    credentials.write_text(credentials_json(), encoding="utf-8")
    result = YouTubeUploader(
        credentials_path=credentials,
        dry_run=False,
        upload_transport=lambda url, body, headers: {"id": "video-123"},
        attempt_ledger_path=ledger_path,
    ).upload(ready_entry(tmp_path))
    attempt = UploadAttemptLedger(ledger_path).get(result.extra["attempt_id"])
    assert result.video_id == "video-123"
    assert attempt["state"] == "confirmed"
    assert attempt["video_id"] == "video-123"


def test_concurrent_prepare_allows_exactly_one_owner(tmp_path: Path) -> None:
    ledger_path = tmp_path / "attempts.json"
    barrier = threading.Barrier(2)

    def prepare(_: int) -> str:
        barrier.wait()
        try:
            return UploadAttemptLedger(ledger_path).prepare(
                {
                    "attempt_id": "same-attempt",
                    "slug": "same",
                    "video_sha256": "a" * 64,
                    "metadata_sha256": "b" * 64,
                    "privacy": "private",
                    "video_path": "same.mp4",
                }
            )
        except SubmissionUnknownError:
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prepare, range(2)))
    assert sorted(results) == ["blocked", "same-attempt"]
    assert UploadAttemptLedger(ledger_path).get("same-attempt")["state"] == "prepared"


def test_ledger_rejects_state_replay(tmp_path: Path) -> None:
    ledger = UploadAttemptLedger(tmp_path / "attempts.json")
    attempt_id = ledger.prepare(
        {
            "attempt_id": "state-machine",
            "slug": "state",
            "video_sha256": "a" * 64,
            "metadata_sha256": "b" * 64,
            "privacy": "private",
            "video_path": "state.mp4",
        }
    )
    ledger.transition(attempt_id, "started")
    ledger.transition(attempt_id, "confirmed", video_id="video")
    with pytest.raises(SubmissionUnknownError, match="confirmed -> started"):
        ledger.transition(attempt_id, "started")


@pytest.mark.parametrize(
    "token_uri",
    [
        "http://oauth2.googleapis.com/token",
        "https://oauth2.googleapis.com.evil.test/token",
        "https://127.0.0.1/token",
        "https://oauth2.googleapis.com/other",
        "https://user:pass@oauth2.googleapis.com/token",
    ],
)
def test_untrusted_token_uri_fails_before_transport(tmp_path: Path, token_uri: str) -> None:
    credentials = tmp_path / "credentials.json"
    credentials.write_text(credentials_json(token_uri=token_uri), encoding="utf-8")
    called = False

    def transport(*args):
        nonlocal called
        called = True
        raise AssertionError("transport must not run")

    uploader = YouTubeUploader(
        credentials_path=credentials,
        dry_run=False,
        upload_transport=transport,
        attempt_ledger_path=tmp_path / "attempts.json",
    )
    with pytest.raises(UploadAuthError, match="trusted Google OAuth"):
        uploader.upload(ready_entry(tmp_path))
    assert called is False


def test_preview_instance_cannot_escalate_per_call(tmp_path: Path) -> None:
    called = False

    def transport(*args):
        nonlocal called
        called = True
        raise AssertionError("transport must not run")

    uploader = YouTubeUploader(dry_run=True, upload_transport=transport)
    with pytest.raises(UploadAuthError, match="cannot escalate"):
        uploader.upload(ready_entry(tmp_path), dry_run=False)
    assert called is False


def test_credential_replace_failure_preserves_old_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "credentials.json"
    old = credentials_json()
    path.write_text(old, encoding="utf-8")
    creds = Credentials(
        access_token="new",
        refresh_token="refresh",
        client_id="client",
        client_secret="secret",
        token_uri="https://oauth2.googleapis.com/token",
        expiry=9999999999.0,
        scopes=(REQUIRED_SCOPE,),
    )

    def fail_replace(self, target):
        raise OSError("injected replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        write_credentials(path, creds)
    assert path.read_text(encoding="utf-8") == old
    assert not list(tmp_path.glob(".credentials.json.*.tmp"))
