import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_DEPS_AVAILABLE = True
PROJECT_DEPS_SKIP_REASON = ""
try:
    import aiogram  # noqa: F401
except ModuleNotFoundError as exc:  # pragma: no cover - local env guard
    PROJECT_DEPS_AVAILABLE = False
    PROJECT_DEPS_SKIP_REASON = f"Project dependencies unavailable: {exc.name}"


os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://deadline.example/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)


def _import_delivery_module():
    video_helpers_stub = types.ModuleType("app.integrations.video_helpers")
    video_helpers_stub.VideoDeliveryPreparation = object
    with unittest.mock.patch.dict(
        sys.modules,
        {"app.integrations.video_helpers": video_helpers_stub},
    ):
        return importlib.import_module("app.services.preview.delivery")


class _FakeBot:
    def __init__(self, *, send_video_error=None, send_photo_error=None) -> None:
        self.events = []
        self.send_video_error = send_video_error
        self.send_photo_error = send_photo_error
        self.next_message_id = 1000

    async def edit_message_text(self, text, **kwargs):
        self.events.append(("edit", kwargs["chat_id"], kwargs["message_id"], text))
        return SimpleNamespace(message_id=kwargs["message_id"])

    async def send_message(self, chat_id, text, **kwargs):
        self.next_message_id += 1
        self.events.append(("message", chat_id, self.next_message_id, text))
        return SimpleNamespace(message_id=self.next_message_id)

    async def send_video(self, chat_id, video, **kwargs):
        self.events.append(("video", chat_id, kwargs.get("caption")))
        if self.send_video_error is not None:
            raise self.send_video_error
        return SimpleNamespace(message_id=2000)

    async def send_photo(self, chat_id, photo, **kwargs):
        self.events.append(("photo", chat_id, kwargs.get("caption")))
        if self.send_photo_error is not None:
            raise self.send_photo_error
        return SimpleNamespace(message_id=2000)

    async def send_document(self, chat_id, document, **kwargs):
        self.events.append(("document", chat_id, kwargs.get("caption")))
        return SimpleNamespace(message_id=2001)

    async def delete_message(self, chat_id, message_id):
        self.events.append(("delete", chat_id, message_id))
        return True


@unittest.skipUnless(PROJECT_DEPS_AVAILABLE, PROJECT_DEPS_SKIP_REASON)
class PreviewDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.delivery = _import_delivery_module()
        # The tests swap in a fake bot; later test files need the real one.
        original_bot = self.delivery.bot
        self.addCleanup(setattr, self.delivery, "bot", original_bot)
        self.delivery.preview_state.message_registry.clear()
        self.delivery.notified_jobs.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.video_path = Path(self.temp_dir.name) / "preview.mp4"
        self.video_path.write_bytes(b"video")

    async def asyncTearDown(self) -> None:
        self.delivery.preview_state.message_registry.clear()
        self.delivery.notified_jobs.clear()

    async def test_ready_status_is_deleted_after_successful_video_send(self) -> None:
        fake_bot = _FakeBot()
        self.delivery.bot = fake_bot
        self.delivery.preview_state.message_registry["preview-job"] = (101, 555)

        await self.delivery.send_ready_preview_video(
            target_user_id=101,
            preview_job_id="preview-job",
            job_name="Example",
            preparation=SimpleNamespace(
                video_path=self.video_path,
                size_mb=1.0,
                fallback_message=None,
            ),
            caption="caption",
            delete_job=unittest.mock.AsyncMock(return_value=True),
        )

        self.assertEqual(
            fake_bot.events,
            [
                ("edit", 101, 555, "🎬 Preview for Example is ready."),
                ("video", 101, "caption"),
                ("delete", 101, 555),
            ],
        )
        self.assertNotIn("preview-job", self.delivery.preview_state.message_registry)

    async def test_ready_status_stays_when_video_send_fails(self) -> None:
        fake_bot = _FakeBot(send_video_error=RuntimeError("telegram failed"))
        self.delivery.bot = fake_bot
        self.delivery.preview_state.message_registry["preview-job"] = (101, 555)

        with self.assertRaises(RuntimeError):
            await self.delivery.send_ready_preview_video(
                target_user_id=101,
                preview_job_id="preview-job",
                job_name="Example",
                preparation=SimpleNamespace(
                    video_path=self.video_path,
                    size_mb=1.0,
                    fallback_message=None,
                ),
                caption="caption",
                delete_job=unittest.mock.AsyncMock(return_value=True),
            )

        self.assertNotIn(("delete", 101, 555), fake_bot.events)
        self.assertIn("preview-job", self.delivery.preview_state.message_registry)

    async def test_transient_ready_message_is_deleted_after_fallback_send(self) -> None:
        fake_bot = _FakeBot()
        self.delivery.bot = fake_bot

        await self.delivery.send_ready_preview_video(
            target_user_id=101,
            preview_job_id=None,
            job_name="Example",
            preparation=SimpleNamespace(
                video_path=self.video_path,
                size_mb=99.0,
                fallback_message="Too large.",
            ),
            caption="caption",
            delete_job=unittest.mock.AsyncMock(return_value=True),
        )

        self.assertEqual(
            fake_bot.events,
            [
                ("message", 101, 1001, "🎬 Preview for Example is ready."),
                ("message", 101, 1002, "Too large."),
                ("delete", 101, 1001),
            ],
        )

    async def test_png_preview_is_sent_as_photo(self) -> None:
        fake_bot = _FakeBot()
        self.delivery.bot = fake_bot
        png_path = Path(self.temp_dir.name) / "preview.png"
        png_path.write_bytes(b"png")

        await self.delivery.send_ready_preview_video(
            target_user_id=101,
            preview_job_id=None,
            job_name="Example",
            preparation=SimpleNamespace(
                video_path=png_path,
                size_mb=1.0,
                fallback_message=None,
            ),
            caption="caption",
            delete_job=unittest.mock.AsyncMock(return_value=True),
        )

        self.assertEqual(
            fake_bot.events,
            [
                ("message", 101, 1001, "🎬 Preview for Example is ready."),
                ("photo", 101, "caption"),
                ("delete", 101, 1001),
            ],
        )

    async def _send_image(self, fake_bot, size: int) -> None:
        self.delivery.bot = fake_bot
        png_path = Path(self.temp_dir.name) / "preview.png"
        png_path.write_bytes(b"x" * size)
        await self.delivery.send_ready_preview_video(
            target_user_id=101,
            preview_job_id=None,
            job_name="Example",
            preparation=SimpleNamespace(
                video_path=png_path,
                size_mb=size / (1024 * 1024),
                fallback_message=None,
            ),
            caption="caption",
            delete_job=unittest.mock.AsyncMock(return_value=True),
        )

    def _fake_jpeg(self, size: int):
        made = []

        def make_photo_jpeg(image_path, *, quality=2):
            jpeg = Path(self.temp_dir.name) / f"photo_q{quality}.jpg"
            jpeg.write_bytes(b"j" * size)
            made.append(jpeg)
            return jpeg

        patcher = unittest.mock.patch.object(self.delivery, "make_photo_jpeg", make_photo_jpeg)
        patcher.start()
        self.addCleanup(patcher.stop)
        return made

    async def test_image_over_the_photo_limit_goes_as_a_jpeg_photo(self) -> None:
        # A 14.6 MB PNG was refused as a photo on every one of ten attempts.
        made = self._fake_jpeg(2 * 1024 * 1024)
        fake_bot = _FakeBot()
        await self._send_image(fake_bot, self.delivery.TELEGRAM_PHOTO_MAX_BYTES + 1)

        self.assertEqual(
            fake_bot.events,
            [
                ("message", 101, 1001, "🎬 Preview for Example is ready."),
                ("photo", 101, "caption"),
                ("delete", 101, 1001),
            ],
        )
        self.assertEqual(len(made), 1)
        self.assertFalse(made[0].exists(), "the temporary JPEG is removed")

    async def test_image_telegram_refuses_as_a_photo_is_retried_as_a_jpeg(self) -> None:
        from aiogram.exceptions import TelegramBadRequest

        self._fake_jpeg(1024)
        refusal = TelegramBadRequest(
            method=unittest.mock.Mock(), message="Bad Request: PHOTO_INVALID_DIMENSIONS"
        )

        class _RefuseFirstPhoto(_FakeBot):
            async def send_photo(self, chat_id, photo, **kwargs):
                self.send_photo_error = refusal if not any(
                    e[0] == "photo" for e in self.events
                ) else None
                return await super().send_photo(chat_id, photo, **kwargs)

        fake_bot = _RefuseFirstPhoto()
        await self._send_image(fake_bot, 3)

        self.assertEqual(
            [e[0] for e in fake_bot.events],
            ["message", "photo", "photo", "delete"],
        )

    async def test_image_goes_as_a_file_when_no_jpeg_can_be_made(self) -> None:
        with unittest.mock.patch.object(self.delivery, "make_photo_jpeg", return_value=None):
            fake_bot = _FakeBot()
            await self._send_image(fake_bot, self.delivery.TELEGRAM_PHOTO_MAX_BYTES + 1)

        self.assertEqual(
            [e[0] for e in fake_bot.events],
            ["message", "document", "delete"],
        )

    async def test_failed_send_takes_back_the_ready_line_it_posted(self) -> None:
        # Each retry of a failing delivery used to leave one more "is ready".
        fake_bot = _FakeBot(send_video_error=RuntimeError("telegram failed"))
        self.delivery.bot = fake_bot

        for _ in range(3):
            with self.assertRaises(RuntimeError):
                await self.delivery.send_ready_preview_video(
                    target_user_id=101,
                    preview_job_id="preview-job",
                    job_name="Example",
                    preparation=SimpleNamespace(
                        video_path=self.video_path,
                        size_mb=1.0,
                        fallback_message=None,
                    ),
                    caption="caption",
                    delete_job=unittest.mock.AsyncMock(return_value=True),
                )

        posted = [e[2] for e in fake_bot.events if e[0] == "message"]
        deleted = [e[2] for e in fake_bot.events if e[0] == "delete"]
        self.assertEqual(len(posted), 3)
        self.assertEqual(deleted, posted)
