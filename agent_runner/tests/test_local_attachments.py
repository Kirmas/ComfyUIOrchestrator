import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_attachments
import runner


class LocalAttachments(unittest.IsolatedAsyncioTestCase):
    def test_markdown_links_skip_code_and_line_references(self):
        message = (
            '[report](</tmp/with spaces.memreport>) [code](/tmp/code.py:42) '
            '[web](https://example.com) `[inline](/tmp/inline.txt)`\n'
            '```md\n[fenced](/tmp/fenced.txt)\n```\n'
            '[log](/tmp/runtime.log)'
        )
        self.assertEqual(
            list(local_attachments.linked_files(message)),
            [Path("/tmp/with spaces.memreport"), Path("/tmp/runtime.log")],
        )

    async def test_existing_report_becomes_one_media_event_even_with_duplicate_link(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "report.memreport"
            path.write_bytes(b"Unreal MemReport")
            event = {"type": "media", "asset_id": "example"}
            chat = SimpleNamespace(
                turn_state={"last_assistant_text": f"[report]({path}) [duplicate]({path})"},
                meta={"api_url": "http://localhost", "api_token": "test-token"},
                emit=AsyncMock(),
            )
            with patch.object(local_attachments, "upload_file", return_value=event) as upload:
                await runner.attach_local_deliverables(chat)
            upload.assert_called_once_with("http://localhost", "test-token", path, b"Unreal MemReport")
            chat.emit.assert_awaited_once_with(event)

    def test_symlink_and_hidden_paths_are_rejected(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            parent = Path(directory)
            (parent / "test.txt").write_text("test")
            (parent / "alias.txt").symlink_to(parent / "test.txt")
            with self.assertRaises(OSError):
                local_attachments.read_deliverable(parent / "alias.txt")
            self.assertFalse(local_attachments.allowed_file(parent / ".secret.txt", parent))
