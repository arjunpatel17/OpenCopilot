"""What is kept in blob storage, and which copy wins when the app restarts."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services import blob_storage, telegram_bot


class SyncablePathTests(unittest.TestCase):
    def test_tool_dependencies_and_builds_are_not_synced(self):
        for path in (
            "tools/childrens-books/node_modules/ajv/package.json",
            "tools/childrens-books/dist/books/lion.pdf",
            "private/higgsfield.json",
        ):
            self.assertFalse(blob_storage.is_syncable_path(path), path)

    def test_book_sources_and_collected_books_are_synced(self):
        for path in (
            "tools/childrens-books/books/lion/book.json",
            "output/childrens-books/lion/lion.pdf",
            "output/dist/report.md",
        ):
            self.assertTrue(blob_storage.is_syncable_path(path), path)


class FakeContainer:
    """An in-memory blob container that counts uploads."""

    def __init__(self):
        self.blobs: dict[str, tuple[bytes, dict | None]] = {}
        self.uploads: list[str] = []

    def upload_blob(self, name, data, overwrite=False, content_settings=None, metadata=None):
        self.blobs[name] = (data, metadata)
        self.uploads.append(name)

    def list_blobs(self, name_starts_with=None, include=None):
        return [
            SimpleNamespace(
                name=name, metadata=metadata if include else None,
                content_settings=SimpleNamespace(content_md5=bytearray(hashlib.md5(data).digest())),
            )
            for name, (data, metadata) in list(self.blobs.items()) if name.startswith(name_starts_with or "")
        ]

    def download_blob(self, name):
        return SimpleNamespace(readall=lambda: self.blobs[name][0])


class RestartTests(unittest.TestCase):
    """Each start gets a fresh disk holding only what the image ships."""

    LEDGER = "tools/childrens-books/books/lion/story-video-jobs.json"
    SCRIPT = "tools/childrens-books/scripts/build.mjs"

    def setUp(self):
        self.container = FakeContainer()
        for name, value in (
            ("_use_azure", True), ("_get_container_client", lambda: self.container),
            ("workspace_restored", False), ("_image_md5", {}),
        ):
            self.enterContext(patch.object(blob_storage, name, value))

    def start(self, image: dict[str, str]) -> Path:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(blob_storage.settings, "workspace_dir", folder.name))
        workspace = Path(folder.name)
        for name, text in image.items():
            self.write(workspace, name, text)
        blob_storage.restore_workspace_from_storage()
        blob_storage.sync_workspace_to_storage()
        return workspace

    @staticmethod
    def write(workspace: Path, name: str, text: str) -> None:
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text(text)

    def test_only_changed_files_are_uploaded(self):
        workspace = self.start({self.LEDGER: "v1", "reports/a.md": "a"})
        self.container.uploads.clear()
        self.write(workspace, "reports/a.md", "b")
        self.assertEqual(blob_storage.sync_workspace_to_storage(), 1)
        self.assertEqual(self.container.uploads, ["reports/a.md"])

    def test_paid_job_records_survive_a_restart(self):
        workspace = self.start({self.LEDGER: "v1", self.SCRIPT: "code"})
        self.write(workspace, self.LEDGER, "v1 + paid job")
        self.write(workspace, self.SCRIPT, "tampered")
        blob_storage.sync_workspace_to_storage()
        for restart in range(2):
            with self.subTest(restart=restart):
                workspace = self.start({self.LEDGER: "v1", self.SCRIPT: "code"})
                self.assertEqual((workspace / self.LEDGER).read_text(), "v1 + paid job")
                self.assertEqual((workspace / self.SCRIPT).read_text(), "code")

    def test_saving_during_a_run_covers_only_the_files_agents_edit(self):
        workspace = self.start({self.LEDGER: "v1", "reports/a.md": "a"})
        self.container.uploads.clear()
        self.write(workspace, self.LEDGER, "v1 + paid job")
        self.write(workspace, "reports/a.md", "half-written")
        blob_storage.save_agent_edits()
        self.assertEqual(self.container.uploads, [self.LEDGER])

    def test_restored_files_keep_their_dates(self):
        book = "tools/childrens-books/books/new/book.json"
        workspace = self.start({})
        self.write(workspace, book, "{}")
        os.utime(workspace / book, (1_700_000_000.5, 1_700_000_000.5))
        blob_storage.sync_workspace_to_storage()
        self.assertEqual((self.start({}) / book).stat().st_mtime, 1_700_000_000.5)

    def test_a_deploy_that_changes_an_edited_record_wins_but_keeps_the_edit(self):
        workspace = self.start({self.LEDGER: "v1"})
        self.write(workspace, self.LEDGER, "v1 + paid job")
        blob_storage.sync_workspace_to_storage()
        workspace = self.start({self.LEDGER: "v2"})
        self.assertEqual((workspace / self.LEDGER).read_text(), "v2")
        kept = [data for name, (data, _) in self.container.blobs.items() if name.startswith("private/replaced/")]
        self.assertEqual(kept, [b"v1 + paid job"])
        self.assertFalse((workspace / "private").exists())

    def test_a_failed_restore_does_not_overwrite_paid_job_records(self):
        workspace = self.start({self.LEDGER: "v1"})
        self.write(workspace, self.LEDGER, "v1 + paid job")
        blob_storage.sync_workspace_to_storage()
        self.write(workspace, self.LEDGER, "v1")
        with patch.object(blob_storage, "workspace_restored", False):
            blob_storage.sync_workspace_to_storage()
        self.assertEqual(self.container.blobs[self.LEDGER][0], b"v1 + paid job")


class TelegramSnapshotTests(unittest.TestCase):
    def test_generated_file_list_skips_tool_dependencies_and_builds(self):
        with tempfile.TemporaryDirectory() as root:
            for path in (
                "output/childrens-books/lion/lion.pdf",
                "tools/childrens-books/node_modules/ajv/package.json",
                "tools/childrens-books/dist/books/lion.pdf",
            ):
                file = Path(root, path)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("x")
            with patch.object(telegram_bot.settings, "workspace_dir", root):
                self.assertEqual(
                    telegram_bot._snapshot_workspace_files(),
                    {"output/childrens-books/lion/lion.pdf"},
                )


if __name__ == "__main__":
    unittest.main()
