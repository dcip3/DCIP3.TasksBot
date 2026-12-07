"""A preview's upload token lives as long as the preview is on the farm.

Tokens expired a fixed time after the preview was submitted. A pre-submitted
preview waits for its whole render, and a sixteen-hour render outlived the
twelve-hour token: the worker built the video and every upload was refused with
403, "Invalid, expired, or in-progress token". The watcher now renews the token
of every preview it still sees waiting or running.
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://example.local/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from app.core import preview_upload
from app.core.config import settings
from app.core.preview_upload import STATUS_DELIVERED, PreviewUploadPayload
from app.services import job_watcher

TTL = 12 * 3600
PREVIEW = "preview-1"


class TokenLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = settings.sqlite_db_path
        self._old_temp = settings.temp_dir
        settings.sqlite_db_path = str(Path(self._tmp.name) / "tokens.db")
        settings.temp_dir = str(Path(self._tmp.name) / "temp")
        Path(settings.temp_dir).mkdir(parents=True, exist_ok=True)
        self.store = preview_upload.PreviewUploadTokenStore(ttl_seconds=TTL)
        self.token = await self.store.issue(
            PreviewUploadPayload(
                telegram_user_id=7,
                job_name="Shot",
                expected_dropbox_path=None,
                expected_filename="preview.mp4",
                expected_local_path=None,
                preview_job_id=PREVIEW,
            )
        )

    async def asyncTearDown(self) -> None:
        settings.sqlite_db_path = self._old_db
        settings.temp_dir = self._old_temp
        self._tmp.cleanup()

    def _set(self, **columns) -> None:
        conn = sqlite3.connect(settings.sqlite_db_path)
        try:
            for column, value in columns.items():
                conn.execute(
                    f"UPDATE preview_upload_tokens SET {column} = ? WHERE token = ?",
                    (value, self.token),
                )
            conn.commit()
        finally:
            conn.close()

    def _expires_at(self) -> int:
        conn = sqlite3.connect(settings.sqlite_db_path)
        try:
            return int(
                conn.execute(
                    "SELECT expires_at FROM preview_upload_tokens WHERE token = ?",
                    (self.token,),
                ).fetchone()[0]
            )
        finally:
            conn.close()

    async def test_a_long_wait_is_renewed_before_it_runs_out(self) -> None:
        self._set(expires_at=int(time.time()) + 600)
        self.assertEqual(await self.store.extend_for_preview_job(PREVIEW), 1)
        self.assertGreater(self._expires_at(), int(time.time()) + TTL - 60)
        # ...so the upload at the end of the render is taken.
        self.assertIsNotNone(await self.store.claim(self.token))

    async def test_a_fresh_token_is_left_alone(self) -> None:
        self.assertEqual(await self.store.extend_for_preview_job(PREVIEW), 0)

    async def test_a_delivered_preview_is_not_kept(self) -> None:
        self._set(expires_at=int(time.time()) + 600, status=STATUS_DELIVERED)
        self.assertEqual(await self.store.extend_for_preview_job(PREVIEW), 0)

    async def test_an_expired_token_is_not_brought_back(self) -> None:
        self._set(expires_at=int(time.time()) - 1)
        self.assertEqual(await self.store.extend_for_preview_job(PREVIEW), 0)

    async def test_other_previews_are_untouched(self) -> None:
        self._set(expires_at=int(time.time()) + 600)
        self.assertEqual(await self.store.extend_for_preview_job("preview-2"), 0)


class WatcherRenewsTests(unittest.IsolatedAsyncioTestCase):
    def _user(self) -> job_watcher._WatcherUser:
        return job_watcher._WatcherUser(
            telegram_user_id=7,
            login="artist",
            password="secret",
            notifications_enabled=True,
            notification_scope="all",
            auto_scope="all",
            preview_worker=None,
            auto_preview_enabled=True,
        )

    async def _watch(self, stat: int) -> list:
        renewed: list = []

        async def _job_info(*args, **kwargs):
            return {
                "_id": PREVIEW,
                "Stat": stat,
                "Props": {
                    "Name": "Shot - Preview",
                    "ExDic": {
                        "PreviewJob": "1",
                        "PreviewSource": "render-1",
                        "PreviewTelegram": "7",
                    },
                },
            }

        async def _renew(preview_job_id):
            renewed.append(preview_job_id)

        with mock.patch(
            "app.services.deadline.get_job_info_direct", new=_job_info
        ), mock.patch.object(preview_upload, "keep_preview_upload_alive", new=_renew):
            await job_watcher._process_active_preview_job(PREVIEW, self._user())
        return renewed

    async def test_a_waiting_preview_is_renewed(self) -> None:
        self.assertEqual(await self._watch(6), [PREVIEW])

    async def test_a_running_preview_is_renewed(self) -> None:
        self.assertEqual(await self._watch(1), [PREVIEW])

    async def test_a_paused_preview_is_renewed(self) -> None:
        self.assertEqual(await self._watch(2), [PREVIEW])


if __name__ == "__main__":
    unittest.main()
