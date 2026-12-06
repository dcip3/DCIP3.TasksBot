"""End-to-end preview scenarios: what the chat holds once everything settles.

Each scenario drives the real upload endpoint, token store (SQLite in a temp
directory), delivery task, recovery sweep and watcher against a fake Telegram
that keeps the chat's state: which messages exist, what they say, which were
deleted. Timing is controlled with gates, so the interleavings that happen on
the farm - the job-finished event landing mid-upload, a second worker posting
the same video, a restart between submit and delivery - are replayed exactly.

The assertion is always about the chat the user is left with: one video, and
no message that claims something that is no longer true.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://example.local/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app.core import preview_upload
from app.core.bot_core import bot
from app.core.config import settings
from app.integrations.video_helpers import VideoDeliveryPreparation
from app.services import deadline, job_watcher
from app.services.job_state import notified_jobs
from app.services.preview import delivery, runtime
from app.services.preview.state import preview_state

USER = 42
JOB = "prev1"
SOURCE = "render1"
NAME = "Shot - Preview"


class FakeChat:
    """The parts of the Bot API the preview flow uses, with the chat's state."""

    def __init__(self) -> None:
        self.messages: dict[int, dict] = {}
        self._next_id = 100
        self.video_gate: Optional[asyncio.Event] = None
        self.video_started = asyncio.Event()
        self.video_failures = 0
        self.video_calls = 0

    def _new(self, kind: str, text: str) -> int:
        self._next_id += 1
        self.messages[self._next_id] = {"kind": kind, "text": text, "deleted": False}
        return self._next_id

    async def send_message(self, chat_id, text, **_kwargs):
        return mock.Mock(message_id=self._new("text", text))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **_kwargs):
        message = self.messages.get(message_id)
        if message is None or message["deleted"]:
            raise RuntimeError("Bad Request: message to edit not found")
        if message["text"] == text:
            raise RuntimeError("Bad Request: message is not modified")
        message["text"] = text
        return True

    async def delete_message(self, chat_id, message_id, **_kwargs):
        message = self.messages.get(message_id)
        if message is None or message["deleted"]:
            raise RuntimeError("Bad Request: message to delete not found")
        message["deleted"] = True
        return True

    async def send_video(self, chat_id, video, caption=None, **_kwargs):
        self.video_calls += 1
        self.video_started.set()
        if self.video_gate is not None:
            await self.video_gate.wait()
        if self.video_failures:
            self.video_failures -= 1
            raise RuntimeError("Telegram server says - Bad Gateway")
        return mock.Mock(message_id=self._new("video", caption or ""))

    def visible(self) -> list[dict]:
        return [m for m in self.messages.values() if not m["deleted"]]

    def videos(self) -> list[dict]:
        return [m for m in self.visible() if m["kind"] == "video"]

    def texts(self) -> list[str]:
        return [m["text"] for m in self.visible() if m["kind"] == "text"]


def _job(stat: int = 3) -> dict:
    return {
        "_id": JOB,
        "Stat": stat,
        "DateComp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "Props": {
            "Name": NAME,
            "ExDic": {
                "PreviewJob": "1",
                "PreviewLocal": "/nonexistent/render/preview.mp4",
                "PreviewTelegram": str(USER),
                "PreviewSource": SOURCE,
            },
        },
    }


class PreviewScenarioBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.chat = FakeChat()
        self.job_stat = 3
        self.job_exists = True
        # The preview's worker reports its task done; deletion waits for it.
        self.worker_done = asyncio.Event()
        self.worker_done.set()
        # Delivery's preparation (compression) of the uploaded video.
        self.prepare_gate: Optional[asyncio.Event] = None
        self.prepare_started = asyncio.Event()

        async def _job_info(_login, _password, job_id):
            if job_id != JOB or not self.job_exists:
                return None
            return _job(self.job_stat)

        async def _deleted(*_args, **_kwargs):
            self.job_exists = False
            return True

        async def _deleted_once_finished(*_args, **_kwargs):
            await self.worker_done.wait()
            self.job_exists = False
            return True

        async def _prepare(video_path, display_path=None, **_kwargs):
            self.prepare_started.set()
            if self.prepare_gate is not None:
                await self.prepare_gate.wait()
            return VideoDeliveryPreparation(
                video_path=video_path, size_mb=1.0, fallback_message=None
            )

        patches = [
            mock.patch.object(settings, "sqlite_db_path", str(tmp / "app.db")),
            mock.patch.object(settings, "temp_dir", str(tmp / "temp")),
            mock.patch.object(settings, "preview_upload_enabled", True),
            mock.patch.object(settings, "preview_upload_url", "http://bot.test/preview-upload"),
            mock.patch.object(settings, "preview_upload_delivery_max_attempts", 3),
            mock.patch.object(
                preview_upload,
                "_token_store",
                preview_upload.PreviewUploadTokenStore(ttl_seconds=6 * 3600),
            ),
            mock.patch.object(preview_upload, "prepare_video_for_delivery", new=_prepare),
            mock.patch.object(delivery, "probe_video_metadata", return_value=None),
            mock.patch.object(delivery, "make_video_thumbnail", return_value=None),
            mock.patch.object(deadline, "get_job_info_direct", new=_job_info),
            mock.patch.object(deadline, "get_job_tasks", new=mock.AsyncMock(return_value=[])),
            mock.patch.object(
                deadline, "get_worker_report_contents", new=mock.AsyncMock(return_value=[])
            ),
            mock.patch.object(deadline, "delete_job", new=_deleted),
            mock.patch.object(deadline, "delete_job_by_user_id", new=_deleted),
            mock.patch.object(
                deadline, "delete_job_once_finished_by_user_id", new=_deleted_once_finished
            ),
            # Other test files leave fakes in these modules' `bot`.
            mock.patch.object(delivery, "bot", bot),
            mock.patch.object(runtime, "bot", bot),
            mock.patch.object(preview_upload, "bot", bot),
            mock.patch.object(bot, "send_message", new=self.chat.send_message),
            mock.patch.object(bot, "edit_message_text", new=self.chat.edit_message_text),
            mock.patch.object(bot, "delete_message", new=self.chat.delete_message),
            mock.patch.object(bot, "send_video", new=self.chat.send_video),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        self._reset_memory()
        self._db_path = str(tmp / "app.db")
        preview_state.message_registry.clear()
        preview_state.message_registry.attach(self._db_path)
        app = web.Application()
        app.router.add_post(preview_upload.UPLOAD_PATH, preview_upload._handle_preview_upload)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        self.worker_done.set()
        await self.settle()
        await self.client.close()
        self._reset_memory()
        preview_state.message_registry.detach()
        preview_state.message_registry.clear()
        self._tmp.cleanup()

    def _reset_memory(self) -> None:
        """What a process restart forgets."""
        for task in list(preview_state.animation_tasks.values()):
            task.cancel()
        preview_state.message_registry.forget_in_memory()
        preview_state.animation_tasks.clear()
        preview_state.upload_wait_notice_jobs.clear()
        preview_state.tracked_previews.clear()
        preview_state.missing_preview_strikes.clear()
        notified_jobs.clear()
        preview_upload._delivery_tasks.clear()
        preview_upload._cleanup_tasks.clear()

    # --- actors -----------------------------------------------------------

    async def submit(self, *, silent: bool = False) -> str:
        """The bot submits a preview: token, job, progress message."""
        payload = preview_upload.PreviewUploadPayload(
            telegram_user_id=USER,
            job_name=NAME,
            expected_dropbox_path=None,
            expected_filename="preview.mp4",
            expected_local_path="/nonexistent/render/preview.mp4",
            source_job_id=SOURCE,
        )
        token = await preview_upload.issue_preview_upload_token(payload)
        await preview_upload.update_preview_upload_token(token, JOB)
        if silent:
            runtime.track_preview_job(JOB, USER, SOURCE)
        else:
            sent = await self.chat.send_message(USER, "✅ Preview job queued")
            runtime.register_preview_message(JOB, USER, sent.message_id, animate=False)
        return token

    async def upload(self, token: str, body: bytes = b"video-bytes") -> int:
        """A worker posts the finished video."""
        response = await self.client.post(
            preview_upload.UPLOAD_PATH,
            data=body,
            headers={"X-Preview-Token": token, "X-Preview-Filename": "preview.mp4"},
        )
        return response.status

    async def watcher_pass(self) -> None:
        """One watcher scan of the preview job (what a farm event triggers)."""
        user = mock.Mock(telegram_user_id=USER, login="kp", password="pw")
        await job_watcher._process_active_preview_job(JOB, user)

    async def recovery_tick(self, *, after_seconds: int = 0) -> None:
        """The two-minute recovery sweep, optionally as if time had passed."""
        if after_seconds:
            real_time = time.time
            with mock.patch.object(
                preview_upload.time, "time", side_effect=lambda: real_time() + after_seconds
            ):
                await preview_upload.recover_preview_uploads()
        else:
            await preview_upload.recover_preview_uploads()

    async def settle(self) -> None:
        for _ in range(50):
            pending = [
                t
                for t in list(preview_upload._delivery_tasks.values())
                + list(preview_upload._cleanup_tasks.values())
                if not t.done()
            ]
            if not pending:
                await asyncio.sleep(0)
                return
            await asyncio.wait(pending, timeout=1)

    def assert_clean_delivery(self) -> None:
        self.assertEqual(len(self.chat.videos()), 1, self.chat.visible())
        self.assertEqual(self.chat.texts(), [], "messages left next to the video")


class DeliveryScenarios(PreviewScenarioBase):
    async def test_upload_then_job_finished(self) -> None:
        token = await self.submit()
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        await self.watcher_pass()
        await self.settle()
        self.assert_clean_delivery()

    async def test_job_finished_while_the_video_is_being_sent(self) -> None:
        token = await self.submit()
        self.chat.video_gate = asyncio.Event()
        self.assertEqual(await self.upload(token), 202)
        await asyncio.wait_for(self.chat.video_started.wait(), 5)
        await self.watcher_pass()
        self.chat.video_gate.set()
        await self.settle()
        await self.watcher_pass()
        self.assert_clean_delivery()

    async def test_job_finished_before_the_upload_arrives(self) -> None:
        token = await self.submit()
        await self.watcher_pass()
        self.assertIn("Waiting for worker upload", self.chat.texts()[0])
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        self.assert_clean_delivery()

    async def test_a_silent_preview_stays_silent_until_its_video(self) -> None:
        token = await self.submit(silent=True)
        await self.watcher_pass()
        self.assertEqual(self.chat.texts(), [])
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        self.assert_clean_delivery()

    async def test_a_preview_that_fails_after_its_upload_is_not_reported_failed(self) -> None:
        token = await self.submit()
        self.prepare_gate = asyncio.Event()
        self.assertEqual(await self.upload(token), 202)
        await asyncio.wait_for(self.prepare_started.wait(), 5)
        self.job_stat = 4
        await self.watcher_pass()
        self.prepare_gate.set()
        await self.settle()
        self.assert_clean_delivery()

    async def test_a_failed_send_is_retried_cleanly(self) -> None:
        token = await self.submit()
        self.chat.video_failures = 1
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        await self.watcher_pass()
        await self.recovery_tick(after_seconds=120)
        await self.settle()
        await self.watcher_pass()
        self.assert_clean_delivery()

    async def test_exhausted_delivery_is_reported_once(self) -> None:
        token = await self.submit()
        self.chat.video_failures = 99
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        for step in range(1, 4):
            await self.watcher_pass()
            await self.recovery_tick(after_seconds=step * 900)
            await self.settle()
        await self.watcher_pass()
        self.assertEqual(self.chat.videos(), [])
        reports = [t for t in self.chat.texts() if "could not be delivered" in t]
        self.assertEqual(len(reports), 1, self.chat.texts())
        self.assertEqual(len(self.chat.texts()), 1, self.chat.texts())
        self.assertFalse(self.job_exists, "the undeliverable preview job stays on the farm")

    async def test_bookkeeping_failure_after_the_video_went_out(self) -> None:
        token = await self.submit()
        real = preview_upload._token_store.mark_delivered
        calls = {"n": 0}

        async def _flaky(tok):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return await real(tok)

        with mock.patch.object(preview_upload._token_store, "mark_delivered", new=_flaky):
            self.assertEqual(await self.upload(token), 202)
            await self.settle()
            for step in range(1, 4):
                await self.watcher_pass()
                await self.recovery_tick(after_seconds=step * 900)
                await self.settle()
        self.assertEqual(self.chat.video_calls, 1)
        self.assert_clean_delivery()
        self.assertFalse(self.job_exists, "the delivered preview job stays on the farm")


class ConcurrencyScenarios(PreviewScenarioBase):
    async def test_two_workers_post_the_same_video_at_once(self) -> None:
        token = await self.submit()
        statuses = await asyncio.gather(self.upload(token), self.upload(token))
        await self.settle()
        await self.watcher_pass()
        self.assertIn(202, statuses)
        self.assertEqual(self.chat.video_calls, 1)
        self.assert_clean_delivery()

    async def test_a_worker_retries_an_upload_that_already_arrived(self) -> None:
        token = await self.submit()
        self.worker_done.clear()
        self.chat.video_gate = asyncio.Event()
        self.assertEqual(await self.upload(token), 202)
        await asyncio.wait_for(self.chat.video_started.wait(), 5)
        self.assertIn(await self.upload(token), (200, 202))
        self.chat.video_gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        # Delivered; the worker's task has not reported yet.
        self.assertEqual(await self.upload(token), 200)
        self.worker_done.set()
        await self.settle()
        self.assertEqual(self.chat.video_calls, 1)
        self.assert_clean_delivery()

    async def test_recovery_sweep_during_a_slow_send(self) -> None:
        token = await self.submit()
        self.chat.video_gate = asyncio.Event()
        self.assertEqual(await self.upload(token), 202)
        await asyncio.wait_for(self.chat.video_started.wait(), 5)
        await self.recovery_tick(after_seconds=600)
        await self.recovery_tick(after_seconds=1200)
        self.chat.video_gate.set()
        await self.settle()
        self.assertEqual(self.chat.video_calls, 1)
        self.assert_clean_delivery()

    async def test_cancel_before_the_upload_arrives(self) -> None:
        from app.bot.handlers import preview as preview_handlers

        token = await self.submit()
        message_id = next(iter(self.chat.messages))
        query = mock.AsyncMock()
        query.data = f"preview_job_cancel:{JOB}"
        query.from_user = mock.Mock(id=USER)
        query.message = mock.Mock(chat=mock.Mock(id=USER), message_id=message_id)

        async def _delete_own():
            await self.chat.delete_message(USER, message_id)

        query.message.delete = _delete_own

        async def _deleted(*_args):
            self.job_exists = False
            return True

        with mock.patch.object(preview_handlers, "delete_job_by_user_id", new=_deleted):
            await preview_handlers.preview_job_cancel_callback(query)
        self.assertFalse(self.job_exists)
        await self.upload(token)
        await self.settle()
        self.assertEqual(self.chat.videos(), [])
        self.assertEqual(self.chat.texts(), [])


class RestartScenarios(PreviewScenarioBase):
    async def test_a_restart_between_submit_and_upload(self) -> None:
        token = await self.submit()
        self._reset_memory()
        preview_state.message_registry.attach(self._db_path)
        self.assertEqual(await self.upload(token), 202)
        await self.settle()
        await self.watcher_pass()
        self.assert_clean_delivery()


if __name__ == "__main__":
    unittest.main()
