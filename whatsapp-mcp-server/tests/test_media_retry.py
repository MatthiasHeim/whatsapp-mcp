"""Tests for the media-retry fallback in download_media.

WhatsApp's CDN returns 403 for media whose original upload has aged out. The stored
message and its decryption key are still fine, so the recovery path is to ask the
sending device to re-upload (a media-retry receipt) and wait for the bridge to write
the file. These tests pin that behaviour in both directions: the fallback fires when
the download fails, and stays out of the way when it succeeds.
"""

import sqlite3
from unittest.mock import MagicMock, patch

import whatsapp


def _make_response(status_code, payload):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    response.text = str(payload)
    return response


def _seed_db(tmp_path, message_id, chat_jid, filename, file_length):
    """Minimal messages.db so _expected_media_path can resolve the store path."""
    db_path = tmp_path / "messages.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE messages (id TEXT, chat_jid TEXT, filename TEXT, file_length INTEGER)")
    conn.execute(
        "INSERT INTO messages (id, chat_jid, filename, file_length) VALUES (?, ?, ?, ?)",
        (message_id, chat_jid, filename, file_length),
    )
    conn.commit()
    conn.close()
    return db_path


class TestDownloadMediaRetry:
    """download_media falls back to a media-retry receipt on failure."""

    def test_recovers_media_after_download_failure(self, tmp_path):
        """A failed download triggers a retry, and the re-uploaded file is returned."""
        message_id, chat_jid, filename = "MSG403", "123@s.whatsapp.net", "image.jpg"
        db_path = _seed_db(tmp_path, message_id, chat_jid, filename, 4)

        # The bridge writes the re-uploaded media here.
        media_dir = tmp_path / chat_jid
        media_dir.mkdir()
        (media_dir / filename).write_bytes(b"data")

        responses = [
            _make_response(500, {"success": False, "message": "download failed with status code 403"}),
            _make_response(200, {"success": True, "message": "media retry receipt sent"}),
        ]
        with (
            patch.object(whatsapp, "MESSAGES_DB_PATH", str(db_path)),
            patch("whatsapp.requests.post", side_effect=responses) as mock_post,
        ):
            result = whatsapp.download_media(message_id, chat_jid)

        assert result == str(media_dir / filename)
        assert mock_post.call_count == 2
        assert mock_post.call_args_list[1].args[0].endswith("/mediaretry")

    def test_waits_for_complete_file(self, tmp_path):
        """A truncated file is not accepted; the poll waits for the recorded length."""
        message_id, chat_jid, filename = "MSG403", "123@s.whatsapp.net", "image.jpg"
        db_path = _seed_db(tmp_path, message_id, chat_jid, filename, 1000)

        media_dir = tmp_path / chat_jid
        media_dir.mkdir()
        (media_dir / filename).write_bytes(b"partial")

        responses = [
            _make_response(500, {"success": False, "message": "download failed with status code 403"}),
            _make_response(200, {"success": True, "message": "media retry receipt sent"}),
        ]
        with (
            patch.object(whatsapp, "MESSAGES_DB_PATH", str(db_path)),
            patch("whatsapp.requests.post", side_effect=responses),
            patch("whatsapp.time.monotonic", side_effect=[0.0, 1.0, 100.0]),
            patch("whatsapp.time.sleep"),
        ):
            result = whatsapp.download_media(message_id, chat_jid)

        assert result is None

    def test_successful_download_skips_retry(self, tmp_path):
        """The healthy path must not pay for the fallback."""
        with patch("whatsapp.requests.post") as mock_post:
            mock_post.return_value = _make_response(200, {"success": True, "path": "/store/image.jpg"})
            result = whatsapp.download_media("MSGOK", "123@s.whatsapp.net")

        assert result == "/store/image.jpg"
        assert mock_post.call_count == 1

    def test_allow_retry_false_preserves_old_behaviour(self, tmp_path):
        """Callers can opt out and get the original single-shot semantics."""
        with patch("whatsapp.requests.post") as mock_post:
            mock_post.return_value = _make_response(500, {"success": False, "message": "403"})
            result = whatsapp.download_media("MSG403", "123@s.whatsapp.net", allow_retry=False)

        assert result is None
        assert mock_post.call_count == 1

    def test_unknown_message_does_not_hang(self, tmp_path):
        """No stored filename means no retry to wait on."""
        db_path = _seed_db(tmp_path, "OTHER", "123@s.whatsapp.net", "image.jpg", 4)

        with (
            patch.object(whatsapp, "MESSAGES_DB_PATH", str(db_path)),
            patch("whatsapp.requests.post") as mock_post,
        ):
            mock_post.return_value = _make_response(500, {"success": False, "message": "no rows in result set"})
            result = whatsapp.download_media("MISSING", "123@s.whatsapp.net")

        assert result is None
        assert mock_post.call_count == 1  # never sent a retry receipt
