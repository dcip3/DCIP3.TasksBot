"""Scenarios for getting a worker's preview into the chat, races included.

Each test runs the real path: the worker POSTs the file to the real upload
endpoint, the real token store (SQLite) records it, and the real delivery code
sends it. Telegram is a fake that keeps the chat as a list of messages and
enforces the limits the real one does: no photo over 10 MB, none whose sides
add up to more than 10000 px, none more than 20 times longer than wide. Images
and videos are real files made with ffmpeg.

Every test ends by looking at the chat as the user would see it: exactly one
preview, no leftover "ready" or "waiting" lines, the preview job gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://example.local/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app.core import preview_upload
from app.core.bot_core import bot
from app.core.config import settings
from app.core.preview_upload import PreviewUploadPayload
from app.services.job_state import notified_jobs
from app.services.preview import runtime
from app.services.preview.state import preview_state

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
USER = 4242
PHOTO_MAX_BYTES = 10 * 1024 * 1024


def _ffmpeg(*args: str) -> None:
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", *args], check=True)


def _image_size(path: Path) -> tuple[int, int]:
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    width, height = out.split(",")[:2]
    return int(width), int(height)


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=mock.Mock(), message=message)


def _network_error() -> TelegramNetworkError:
    return TelegramNetworkError(method=mock.Mock(), message="Request timeout error")


@dataclass
class Message:
    id: int
    kind: str  # text, photo, video, document
    text: str = ""
    file_name: str = ""
    file_size: int = 0


@dataclass
class FakeTelegram:
    """A chat, with Telegram's rules for photos and messages."""

    messages: dict[int, Message] = field(default_factory=dict)
    next_id: int = 100
    # Per method, exceptions to raise on the next calls, in order.
    failures: dict[str, list[BaseException]] = field(default_factory=dict)
    # Held open until set: lets a test act while a send is in flight.
    gate: Optional[asyncio.Event] = None
    gate_entered: Optional[asyncio.Event] = None
    calls: list[str] = field(default_factory=list)

    def _maybe_fail(self, method: str) -> None:
        self.calls.append(method)
        queue = self.failures.get(method)
        if queue:
            raise queue.pop(0)

    def _post(self, kind: str, text: str = "", path: Optional[Path] = None) -> SimpleNamespace:
        self.next_id += 1
        msg = Message(self.next_id, kind, text)
        if path is not None:
            msg.file_name = path.name
            msg.file_size = path.stat().st_size
        self.messages[msg.id] = msg
        return SimpleNamespace(message_id=msg.id)

    async def _wait_gate(self) -> None:
        if self.gate is not None:
            if self.gate_entered is not None:
                self.gate_entered.set()
            await self.gate.wait()

    async def send_message(self, chat_id, text, **kwargs):
        self._maybe_fail("send_message")
        return self._post("text", text)

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        self._maybe_fail("edit_message_text")
        msg = self.messages.get(message_id)
        if msg is None:
            raise _bad_request("Bad Request: message to edit not found")
        if msg.text == text:
            raise _bad_request("Bad Request: message is not modified")
        msg.text = text
        return SimpleNamespace(message_id=message_id)

    async def delete_message(self, chat_id, message_id, **kwargs):
        self._maybe_fail("delete_message")
        if self.messages.pop(message_id, None) is None:
            raise _bad_request("Bad Request: message to delete not found")
        return True

    async def send_photo(self, chat_id, photo, caption=None, **kwargs):
        await self._wait_gate()
        self._maybe_fail("send_photo")
        path = Path(photo.path)
        if path.stat().st_size > PHOTO_MAX_BYTES:
            raise _bad_request(
                f"Bad Request: file of size {path.stat().st_size} bytes is too big for a photo"
            )
        width, height = _image_size(path)
        if width + height > 10000 or max(width, height) > 20 * min(width, height):
            raise _bad_request("Bad Request: PHOTO_INVALID_DIMENSIONS")
        return self._post("photo", caption or "", path)

    async def send_video(self, chat_id, video, caption=None, **kwargs):
        await self._wait_gate()
        self._maybe_fail("send_video")
        return self._post("video", caption or "", Path(video.path))

    async def send_document(self, chat_id, document, caption=None, **kwargs):
        await self._wait_gate()
        self._maybe_fail("send_document")
        return self._post("document", caption or "", Path(document.path))

    def fail(self, method: str, *errors: BaseException) -> None:
        self.failures.setdefault(method, []).extend(errors)

    # What the user sees.
    def media(self) -> list[Message]:
        return [m for m in self.messages.values() if m.kind != "text"]

    def texts(self) -> list[str]:
        return [m.text for m in self.messages.values() if m.kind == "text"]


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg and ffprobe are needed for real media")
class _DeliveryHarness(unittest.IsolatedAsyncioTestCase):
    media_dir: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._media_tmp = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls._media_tmp.name)
        d = cls.media_dir
        _ffmpeg("-f", "lavfi", "-i", "testsrc=s=640x360", "-frames:v", "1", str(d / "small.png"))
        # Noise does not compress: a 4K 16-bit frame is ~50 MB as PNG, like a
        # real beauty render, and well over the photo limit.
        _ffmpeg(
            "-f", "lavfi", "-i",
            "nullsrc=s=4096x2160,geq=random(1)*255:random(2)*255:random(3)*255",
            "-frames:v", "1", "-pix_fmt", "rgb48be", str(d / "big.png"),
        )
        # A thin strip: small, but no photo Telegram would take.
        _ffmpeg("-f", "lavfi", "-i", "testsrc=s=96x4000", "-frames:v", "1", str(d / "strip.png"))
        _ffmpeg(
            "-f", "lavfi", "-i", "testsrc=s=320x240:d=1", "-pix_fmt", "yuv420p",
            str(d / "small.mp4"),
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._media_tmp.cleanup()

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        saved = {
            name: getattr(settings, name)
            for name in ("sqlite_db_path", "temp_dir", "preview_upload_enabled")
        }
        for name, value in saved.items():
            self.addCleanup(setattr, settings, name, value)
        settings.sqlite_db_path = str(root / "app.db")
        settings.temp_dir = str(root / "temp")
        settings.preview_upload_enabled = True
        Path(settings.temp_dir).mkdir()
        # As the bot's database is: in WAL mode already. A fresh file switches
        # on first use, and two connections switching at once collide - a
        # "database is locked" production never sees.
        with contextlib.closing(sqlite3.connect(settings.sqlite_db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")

        self.store = preview_upload.PreviewUploadTokenStore(ttl_seconds=3600)
        patcher = mock.patch.object(preview_upload, "_token_store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.tg = FakeTelegram()
        for method in (
            "send_message", "edit_message_text", "delete_message",
            "send_photo", "send_video", "send_document",
        ):
            patcher = mock.patch.object(bot, method, getattr(self.tg, method))
            patcher.start()
            self.addCleanup(patcher.stop)

        # The farm: which preview jobs were deleted.
        self.deleted_jobs: list[str] = []

        async def _delete_once_finished(user_id, job_id):
            self.deleted_jobs.append(job_id)
            return True

        async def _delete_by_user(user_id, job_id):
            self.deleted_jobs.append(job_id)
            return True

        async def _delete(login, password, job_id):
            self.deleted_jobs.append(job_id)
            return True

        for name, fake in (
            ("delete_job_once_finished_by_user_id", _delete_once_finished),
            ("delete_job_by_user_id", _delete_by_user),
            ("delete_job", _delete),
        ):
            patcher = mock.patch(f"app.services.deadline.{name}", fake)
            patcher.start()
            self.addCleanup(patcher.stop)

        self._clear_memory()
        self.addCleanup(self._clear_memory)

        app = web.Application(client_max_size=settings.preview_upload_max_mb * 1024 * 1024)
        app.router.add_post(preview_upload.UPLOAD_PATH, preview_upload._handle_preview_upload)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(self._cancel_tasks)

    def _clear_memory(self) -> None:
        """What a restart loses."""
        notified_jobs.clear()
        preview_state.message_registry.clear()
        preview_state.tracked_previews.clear()
        runtime.preview_upload_wait_notice_jobs.clear()

    async def _cancel_tasks(self) -> None:
        tasks = [
            *preview_upload._delivery_tasks.values(),
            *preview_upload._cleanup_tasks.values(),
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        preview_upload._delivery_tasks.clear()
        preview_upload._cleanup_tasks.clear()

    # ---- the world -------------------------------------------------------

    async def issue(self, job_id: str, *, filename: str, name: str = "SHOT_0040_v36") -> str:
        payload = PreviewUploadPayload(
            telegram_user_id=USER,
            job_name=name,
            expected_dropbox_path=None,
            expected_filename=filename,
            expected_local_path=None,
            preview_job_id=job_id,
        )
        token = await self.store.issue(payload)
        assert token
        return token

    def progress_message(self, job_id: str) -> int:
        """A manual preview: the chat already shows its progress message."""
        msg_id = self.tg._post("text", "⏳ Rendering preview...").message_id
        preview_state.message_registry[job_id] = (USER, msg_id)
        return msg_id

    async def upload(self, token: str, source: Path, *, name: Optional[str] = None) -> int:
        data = source.read_bytes()
        resp = await self.client.post(
            preview_upload.UPLOAD_PATH,
            data=data,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Preview-Filename": name or source.name,
                "Content-Type": "application/octet-stream",
            },
        )
        await resp.read()
        return resp.status

    async def settle(self) -> None:
        """Let every delivery and job cleanup in flight finish."""
        for _ in range(500):
            pending = [
                t
                for t in (
                    *preview_upload._delivery_tasks.values(),
                    *preview_upload._cleanup_tasks.values(),
                )
                if not t.done()
            ]
            if not pending:
                await asyncio.sleep(0)
                if not any(
                    not t.done()
                    for t in (
                        *preview_upload._delivery_tasks.values(),
                        *preview_upload._cleanup_tasks.values(),
                    )
                ):
                    return
                continue
            await asyncio.wait(pending, timeout=5)
        self.fail("deliveries never settled")

    def _db(self, sql: str, *args) -> list[tuple]:
        conn = sqlite3.connect(settings.sqlite_db_path)
        try:
            rows = conn.execute(sql, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    async def retry_tick(self) -> int:
        """The two-minute recovery job, with every back-off already over."""
        self._db("UPDATE preview_upload_tokens SET next_retry_at = 0")
        scheduled = await preview_upload.recover_preview_uploads()
        await self.settle()
        return scheduled

    async def restart(self) -> None:
        """The bot process dies and comes back: tasks and memory are gone."""
        await self._cancel_tasks()
        self._clear_memory()

    async def job_finished(self, job_id: str) -> str:
        """Deadline reports the preview job done; the watcher handles it.

        As `_process_active_preview_job` does: a preview already reported is
        skipped, and one the completion path settled is remembered.
        """
        status = await self._job_finished_no_settle(job_id)
        await self.settle()
        return status

    async def _job_finished_no_settle(self, job_id: str) -> str:
        if (job_id, USER) in notified_jobs:
            return "skipped"
        job = {
            "_id": job_id,
            "Stat": 3,
            "Props": {
                "ExDic": {
                    "PreviewLocal": str(Path(self._tmp.name) / "farm-only" / "preview.mp4"),
                    "PreviewTelegram": str(USER),
                }
            },
        }
        result = await runtime._notify_preview_job_completion(USER, job, "SHOT_0040_v36", "kp", "pw")
        if result.status != "deferred":
            notified_jobs.add((job_id, result.user_id or USER))
        return result.status

    def token_rows(self) -> list[tuple]:
        return self._db("SELECT status, delivery_attempts FROM preview_upload_tokens")

    # ---- what the user sees ---------------------------------------------

    def assert_delivered_once(self, kind: str, job_id: str) -> Message:
        media = self.tg.media()
        self.assertEqual(
            [m.kind for m in media], [kind], f"chat media: {media}; texts: {self.tg.texts()}"
        )
        self.assertEqual(self.tg.texts(), [], "no ready, waiting or error lines left behind")
        self.assertIn(job_id, self.deleted_jobs, "the preview job is removed from the farm")
        self.assertEqual(self.token_rows(), [], "the upload token is gone")
        return media[0]


class MediaScenarios(_DeliveryHarness):
    async def test_a_small_still_arrives_as_the_photo_itself(self) -> None:
        token = await self.issue("job-a", filename="small.png")
        self.assertEqual(await self.upload(token, self.media_dir / "small.png"), 202)
        await self.settle()

        photo = self.assert_delivered_once("photo", "job-a")
        self.assertEqual(photo.file_name, "small.png")

    async def test_a_still_over_10_mb_arrives_as_a_photo_not_a_file(self) -> None:
        """The case from production: a 14.6 MB PNG, refused ten times as a photo."""
        big = self.media_dir / "big.png"
        self.assertGreater(big.stat().st_size, PHOTO_MAX_BYTES)
        token = await self.issue("job-b", filename="big.png")
        self.assertEqual(await self.upload(token, big), 202)
        await self.settle()

        photo = self.assert_delivered_once("photo", "job-b")
        self.assertTrue(photo.file_name.endswith(".jpg"))
        self.assertLessEqual(photo.file_size, PHOTO_MAX_BYTES)
        self.assertEqual(self.tg.calls.count("send_photo"), 1, "no doomed first try")
        leftovers = list(Path(settings.temp_dir).rglob("*"))
        self.assertEqual([p for p in leftovers if p.is_file()], [], "temp JPEG and upload removed")

    async def test_a_still_no_photo_can_hold_arrives_as_a_file(self) -> None:
        token = await self.issue("job-c", filename="strip.png")
        self.assertEqual(await self.upload(token, self.media_dir / "strip.png"), 202)
        await self.settle()

        doc = self.assert_delivered_once("document", "job-c")
        self.assertEqual(doc.file_name, "strip.png", "the original, not a shrunk copy")

    async def test_a_video_arrives_as_a_video(self) -> None:
        token = await self.issue("job-d", filename="small.mp4")
        self.assertEqual(await self.upload(token, self.media_dir / "small.mp4"), 202)
        await self.settle()

        self.assert_delivered_once("video", "job-d")

    async def test_a_manual_preview_replaces_its_progress_message(self) -> None:
        self.progress_message("job-e")
        token = await self.issue("job-e", filename="big.png")
        await self.upload(token, self.media_dir / "big.png")
        await self.settle()

        self.assert_delivered_once("photo", "job-e")
        self.assertNotIn("job-e", preview_state.message_registry)

    async def test_a_progress_message_the_user_deleted_does_not_matter(self) -> None:
        msg_id = self.progress_message("job-f")
        del self.tg.messages[msg_id]
        token = await self.issue("job-f", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()

        self.assert_delivered_once("photo", "job-f")

    async def test_html_in_the_shot_name_reaches_the_chat_escaped(self) -> None:
        token = await self.issue("job-g", filename="small.png", name="A<B> & C")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()

        self.assert_delivered_once("photo", "job-g")


class FailureScenarios(_DeliveryHarness):
    async def test_telegram_down_once_then_one_photo(self) -> None:
        self.tg.fail("send_photo", _network_error())
        token = await self.issue("job-h", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()

        self.assertEqual(self.tg.media(), [])
        self.assertEqual(self.tg.texts(), [], "the failed try takes its ready line back")

        await self.retry_tick()
        self.assert_delivered_once("photo", "job-h")

    async def test_every_retry_failing_leaves_one_notice_and_no_ready_lines(self) -> None:
        attempts = settings.preview_upload_delivery_max_attempts
        self.tg.fail("send_photo", *[_network_error() for _ in range(attempts)])
        token = await self.issue("job-i", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        for _ in range(attempts + 3):
            await self.retry_tick()

        self.assertEqual(self.tg.calls.count("send_photo"), attempts)
        self.assertEqual(self.tg.media(), [])
        texts = self.tg.texts()
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("could not be delivered", texts[0])
        self.assertIn("job-i", self.deleted_jobs)

    async def test_exhausted_manual_preview_turns_its_progress_message_into_the_notice(self) -> None:
        attempts = settings.preview_upload_delivery_max_attempts
        self.tg.fail("send_photo", *[_network_error() for _ in range(attempts)])
        msg_id = self.progress_message("job-j")
        token = await self.issue("job-j", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        for _ in range(attempts):
            await self.retry_tick()

        self.assertEqual(list(self.tg.messages), [msg_id])
        self.assertIn("could not be delivered", self.tg.messages[msg_id].text)

    async def test_the_ready_line_itself_failing_is_just_retried(self) -> None:
        self.tg.fail("send_message", _network_error())
        token = await self.issue("job-k", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        await self.retry_tick()

        self.assert_delivered_once("photo", "job-k")

    async def test_a_ready_line_that_would_not_delete_never_resends_the_photo(self) -> None:
        self.tg.fail("delete_message", _network_error())
        token = await self.issue("job-l", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        for _ in range(3):
            await self.retry_tick()

        self.assertEqual([m.kind for m in self.tg.media()], ["photo"])
        self.assertIn("job-l", self.deleted_jobs)

    async def test_a_sent_photo_whose_record_failed_is_not_sent_again(self) -> None:
        real = self.store.mark_delivered
        calls = {"n": 0}

        async def flaky(token):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise sqlite3.OperationalError("database is locked")
            return await real(token)

        with mock.patch.object(self.store, "mark_delivered", flaky):
            token = await self.issue("job-m", filename="small.png")
            await self.upload(token, self.media_dir / "small.png")
            await self.settle()
        for _ in range(3):
            await self.retry_tick()

        self.assertEqual([m.kind for m in self.tg.media()], ["photo"])
        self.assertEqual(self.tg.texts(), [])
        self.assertIn("job-m", self.deleted_jobs)

    async def test_a_jpeg_that_cannot_be_made_still_gets_the_still_through(self) -> None:
        with mock.patch(
            "app.services.preview.delivery.make_photo_jpeg", return_value=None
        ):
            token = await self.issue("job-n", filename="big.png")
            await self.upload(token, self.media_dir / "big.png")
            await self.settle()

        self.assert_delivered_once("document", "job-n")


class RaceScenarios(_DeliveryHarness):
    async def test_the_worker_posting_twice_at_once_sends_one_photo(self) -> None:
        token = await self.issue("job-o", filename="small.png")
        statuses = await asyncio.gather(
            self.upload(token, self.media_dir / "small.png"),
            self.upload(token, self.media_dir / "small.png"),
        )
        await self.settle()

        self.assertIn(202, statuses)
        self.assert_delivered_once("photo", "job-o")

    async def test_the_worker_posting_again_mid_send_and_after_sends_one_photo(self) -> None:
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        token = await self.issue("job-p", filename="small.png")
        self.assertEqual(await self.upload(token, self.media_dir / "small.png"), 202)
        await asyncio.wait_for(self.tg.gate_entered.wait(), 10)

        again = await self.upload(token, self.media_dir / "small.png")
        self.assertIn(again, (200, 202))
        self.tg.gate.set()
        await self.settle()
        after = await self.upload(token, self.media_dir / "small.png")
        await self.settle()

        self.assertIn(after, (200, 403))
        self.assert_delivered_once("photo", "job-p")

    async def test_a_recovery_tick_mid_send_sends_one_photo(self) -> None:
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        token = await self.issue("job-q", filename="big.png")
        await self.upload(token, self.media_dir / "big.png")
        await asyncio.wait_for(self.tg.gate_entered.wait(), 30)

        self._db("UPDATE preview_upload_tokens SET next_retry_at = 0")
        self.assertEqual(await preview_upload.recover_preview_uploads(), 0)
        self.tg.gate.set()
        await self.settle()

        self.assert_delivered_once("photo", "job-q")

    async def test_the_job_finishing_mid_send_adds_nothing(self) -> None:
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        self.progress_message("job-r")
        token = await self.issue("job-r", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await asyncio.wait_for(self.tg.gate_entered.wait(), 10)

        finishing = asyncio.create_task(self._job_finished_no_settle("job-r"))
        await asyncio.sleep(0.05)
        self.tg.gate.set()
        await finishing
        await self.settle()

        self.assert_delivered_once("photo", "job-r")

    async def test_the_job_finishing_before_the_upload_lands(self) -> None:
        self.progress_message("job-s")
        token = await self.issue("job-s", filename="small.png")
        self.assertEqual(await self.job_finished("job-s"), "deferred")
        self.assertEqual(len(self.tg.texts()), 1, "the progress message says it is waiting")

        await self.upload(token, self.media_dir / "small.png")
        await self.settle()

        self.assert_delivered_once("photo", "job-s")

    async def test_a_silent_auto_preview_finishing_first_says_nothing(self) -> None:
        token = await self.issue("job-t", filename="small.png")
        self.assertEqual(await self.job_finished("job-t"), "deferred")
        self.assertEqual(self.tg.messages, {})

        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        self.assert_delivered_once("photo", "job-t")

    async def test_the_job_finishing_after_delivery_adds_nothing(self) -> None:
        token = await self.issue("job-u", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        await self.job_finished("job-u")

        self.assert_delivered_once("photo", "job-u")

    async def test_the_job_finishing_mid_retry_backoff_adds_nothing(self) -> None:
        self.tg.fail("send_photo", _network_error())
        self.progress_message("job-v")
        token = await self.issue("job-v", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        await self.job_finished("job-v")
        await self.retry_tick()

        self.assert_delivered_once("photo", "job-v")

    async def test_the_job_finishing_after_delivery_gave_up_reports_once(self) -> None:
        attempts = settings.preview_upload_delivery_max_attempts
        self.tg.fail("send_photo", *[_network_error() for _ in range(attempts)])
        token = await self.issue("job-w", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await self.settle()
        for _ in range(attempts):
            await self.retry_tick()
        await self.job_finished("job-w")
        await self.job_finished("job-w")

        texts = self.tg.texts()
        self.assertEqual(len(texts), 1, texts)
        self.assertEqual(self.tg.media(), [])

    async def test_an_upload_for_a_preview_already_sent_is_dropped(self) -> None:
        token = await self.issue("job-x", filename="small.png")
        notified_jobs.add(("job-x", USER))
        self.assertEqual(await self.upload(token, self.media_dir / "small.png"), 200)
        await self.settle()

        self.assertEqual(self.tg.messages, {})


class RestartScenarios(_DeliveryHarness):
    async def test_a_restart_after_the_upload_landed_sends_it_once(self) -> None:
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        token = await self.issue("job-y", filename="small.png")
        await self.upload(token, self.media_dir / "small.png")
        await asyncio.wait_for(self.tg.gate_entered.wait(), 10)
        await self.restart()  # killed while Telegram was still receiving it
        self.tg.gate = None
        self.tg.messages.clear()  # whatever the dead process posted

        await self.retry_tick()
        await self.retry_tick()

        self.assert_delivered_once("photo", "job-y")

    async def test_a_restart_between_sending_and_deleting_the_job(self) -> None:
        async def never_finished(user_id, job_id):
            return False

        with mock.patch(
            "app.services.deadline.delete_job_once_finished_by_user_id", never_finished
        ):
            token = await self.issue("job-z", filename="small.png")
            await self.upload(token, self.media_dir / "small.png")
            await self.settle()
        await self.restart()
        # The job is not deleted until it finishes, so its finish comes first.
        self.assertEqual(await self.job_finished("job-z"), "notified")
        await self.retry_tick()
        self.assertEqual(await self.job_finished("job-z"), "skipped")

        self.assert_delivered_once("photo", "job-z")

    async def test_dying_just_after_telegram_took_it_never_reports_a_failure(self) -> None:
        """Killed between the photo going out and the record of it.

        The window is milliseconds, but a restart there must not leave the
        upload's file deleted with its record still pending: every later try
        then fails on the missing file and, ten tries on, tells the user a
        preview they already have could not be delivered.
        """
        real = preview_upload._record_delivered
        killed = {"done": False}

        async def die_once(token, payload):
            if not killed["done"]:
                killed["done"] = True
                raise asyncio.CancelledError
            return await real(token, payload)

        with mock.patch.object(preview_upload, "_record_delivered", die_once):
            token = await self.issue("job-k2", filename="small.png")
            await self.upload(token, self.media_dir / "small.png")
            await self.settle()
            await self.restart()
            for _ in range(settings.preview_upload_delivery_max_attempts + 2):
                await self.retry_tick()

        self.assertTrue(self.tg.media(), "the photo is in the chat")
        self.assertTrue(all(m.kind == "photo" for m in self.tg.media()))
        self.assertEqual(self.tg.texts(), [], "no failure notice for a delivered preview")
        self.assertIn("job-k2", self.deleted_jobs)
        self.assertEqual(self.token_rows(), [])


class ConcurrentPreviewScenarios(_DeliveryHarness):
    async def test_two_previews_at_once_one_failing_keep_their_own_lines(self) -> None:
        self.tg.fail("send_video", _network_error())
        big = await self.issue("job-c1", filename="big.png")
        video = await self.issue("job-c2", filename="small.mp4")
        await asyncio.gather(
            self.upload(big, self.media_dir / "big.png"),
            self.upload(video, self.media_dir / "small.mp4"),
        )
        await self.settle()
        self.assertEqual([m.kind for m in self.tg.media()], ["photo"])
        self.assertEqual(self.tg.texts(), [])

        await self.retry_tick()
        self.assertEqual(sorted(m.kind for m in self.tg.media()), ["photo", "video"])
        self.assertEqual(self.tg.texts(), [])
        self.assertEqual(sorted(self.deleted_jobs), ["job-c1", "job-c2"])
        self.assertEqual(self.token_rows(), [])

    async def test_many_stills_at_once_each_arrive_once(self) -> None:
        names = ["small.png", "big.png", "strip.png", "small.png", "big.png"]
        tokens = [await self.issue(f"job-m{i}", filename=n) for i, n in enumerate(names)]
        await asyncio.gather(
            *(self.upload(t, self.media_dir / n) for t, n in zip(tokens, names))
        )
        await self.settle()

        kinds = sorted(m.kind for m in self.tg.media())
        self.assertEqual(kinds, ["document", "photo", "photo", "photo", "photo"])
        self.assertEqual(self.tg.texts(), [])
        self.assertEqual(sorted(self.deleted_jobs), [f"job-m{i}" for i in range(5)])
        self.assertEqual(self.token_rows(), [])
