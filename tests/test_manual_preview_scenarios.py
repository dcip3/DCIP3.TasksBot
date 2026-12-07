"""Scenarios for a preview asked for from the chat, from the button press on.

The user presses 🔍 Preview; the real handler submits the preview through the
real submission code to a fake farm, which hands the job - and the upload token
in its environment - to a fake worker. The worker posts real files to the real
upload endpoint, and the real delivery code answers in the chat. Cancel,
failure, "send it when the render finishes", rate limits and restarts are
played against that, in the orders they happen in on the farm.

Each test ends with the chat as the user sees it: the preview, once, in place
of its progress message, and nothing that says otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiogram.exceptions import TelegramRetryAfter

from test_preview_delivery_scenarios import (  # noqa: E402
    USER,
    _DeliveryHarness,
    _network_error,
)

from app.bot.handlers import preview as handlers  # noqa: E402
from app.core import preview_upload  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.services.deadline import DeadlineSubmissionError  # noqa: E402
from app.services.job_state import notified_jobs  # noqa: E402
from app.services.preview import runtime  # noqa: E402
from app.services.preview.state import preview_state  # noqa: E402

RENDER = "render-1"


class FakeMessage:
    """A chat message as aiogram hands it to a handler."""

    def __init__(self, harness: "_ManualHarness", message_id: int) -> None:
        self._h = harness
        self.message_id = message_id
        self.chat = SimpleNamespace(id=USER)

    async def edit_text(self, text, reply_markup=None, parse_mode=None, **kwargs):
        await self._h.before_handler_edit(text)
        await self._h.tg.edit_message_text(
            text, chat_id=USER, message_id=self.message_id, reply_markup=reply_markup
        )
        self._h.buttons[self.message_id] = _button_data(reply_markup)
        return self

    async def answer(self, text, reply_markup=None, parse_mode=None, **kwargs):
        sent = await self._h.tg.send_message(USER, text, reply_markup=reply_markup)
        self._h.buttons[sent.message_id] = _button_data(reply_markup)
        return FakeMessage(self._h, sent.message_id)

    async def delete(self):
        return await self._h.tg.delete_message(USER, self.message_id)


def _button_data(markup) -> list[str]:
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class _ManualHarness(_DeliveryHarness):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        settings_saved = {
            name: getattr(settings, name)
            for name in ("preview_upload_url", "preview_attach_ocio_config")
        }
        for name, value in settings_saved.items():
            self.addCleanup(setattr, settings, name, value)
        settings.preview_upload_url = "http://bot.example:8081/preview-upload"
        settings.preview_attach_ocio_config = False

        self.alerts: list[str] = []
        self.buttons: dict[int, list[str]] = {}
        self.edit_hook = None  # awaited before each handler edit
        self.render = {
            "_id": RENDER,
            "Stat": 1,
            "CompletedChunks": 4,
            "Props": {
                "Name": "SHOT_0040_v36",
                "Frames": "1001-1010",
                "Pri": 50,
                "PlugInfo": {},
            },
            "OutDir": [r"Y:\proj\render\SHOT_0040_v36"],
            "OutFile": ["SHOT_0040_v36.####.exr"],
        }
        self.submitted: list[dict] = []
        self.submit_error: Optional[BaseException] = None
        self.submit_gate: Optional[asyncio.Event] = None

        async def credentials(user_id):
            return ("kp", "pw")

        async def job_info(login, password, job_id):
            return self.render if job_id == RENDER else None

        async def job_info_by_user(user_id, job_id):
            return self.render if job_id == RENDER else None

        async def workers(*args, **kwargs):
            return [{"Info": {"Name": "xd1", "Stat": 2}}]

        async def submit(*, telegram_user_id, job_info, plugin_info, aux_files, complete_submission):
            if self.submit_gate is not None:
                await self.submit_gate.wait()
            if self.submit_error is not None:
                raise self.submit_error
            job_id = f"preview-{len(self.submitted) + 1}"
            env = {}
            for key, value in job_info.items():
                if key.startswith("EnvironmentKeyValue"):
                    name, _, val = value.partition("=")
                    env[name] = val
            self.submitted.append({"id": job_id, "info": job_info, "env": env})
            return {"job_id": job_id}

        async def default_worker(user_id):
            return handlers.PREVIEW_DEFAULT_WORKER_AUTO

        async def post_effects(user_id):
            return {"color_transform": False, "lut": True, "color_controls": True}

        async def delete_by_user(user_id, job_id):
            self.deleted_jobs.append(job_id)
            return True

        for target, fake in (
            ("app.auth.get_deadline_credentials", credentials),
            ("app.bot.handlers.preview.get_deadline_credentials", credentials),
            ("app.services.preview.render.get_job_info", job_info),
            ("app.bot.handlers.preview.get_job_info_by_user_id", job_info_by_user),
            ("app.services.preview.render.get_workers_by_credentials", workers),
            ("app.services.preview.render.submit_deadline_job", submit),
            ("app.bot.handlers.preview.get_preview_default_worker", default_worker),
            ("app.storage.user_settings.get_preview_post_effects", post_effects),
            ("app.bot.handlers.preview.delete_job_by_user_id", delete_by_user),
        ):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

        # The job card the 🔍 Preview button sits on.
        self.card_id = self.tg._post("text", "SHOT_0040_v36 rendering 40%").message_id
        self.addAsyncCleanup(self._stop_animations)

    async def _stop_animations(self) -> None:
        tasks = list(preview_state.animation_tasks.values())
        preview_state.animation_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task

    async def before_handler_edit(self, text: str) -> None:
        if self.edit_hook is not None:
            await self.edit_hook(text)

    # ---- the user ---------------------------------------------------------

    def callback(self, data: str, message_id: Optional[int] = None):
        alerts = self.alerts

        async def answer(text=None, show_alert=False, **kwargs):
            if text:
                alerts.append(text)

        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=USER),
            message=FakeMessage(self, message_id or self.card_id),
            answer=answer,
        )

    async def press_preview(self) -> None:
        await handlers.preview_job_callback(self.callback(f"preview_job:{RENDER}"))

    async def press(self, data: str, message_id: int) -> None:
        cb = self.callback(data, message_id)
        if data.startswith("preview_job_cancel:"):
            await handlers.preview_job_cancel_callback(cb)
        elif data.startswith("preview_after_render:"):
            await handlers.preview_after_render_callback(cb)
        elif data.startswith("preview_render_options:"):
            await handlers.preview_render_options_callback(cb)
        else:
            raise AssertionError(f"no handler wired for {data}")

    def progress_id(self) -> int:
        ids = [i for i in self.tg.messages if i != self.card_id]
        self.assertEqual(len(ids), 1, f"one progress message: {self.tg.messages}")
        return ids[0]

    # ---- the farm and its worker -----------------------------------------

    def preview(self, n: int = 1) -> dict:
        return self.submitted[n - 1]

    async def worker_posts(self, source_name: str, n: int = 1) -> int:
        job = self.preview(n)
        token = job["env"].get("PREVIEW_UPLOAD_TOKEN")
        self.assertTrue(token, "the preview job carries its upload token")
        return await self.upload(token, self.media_dir / source_name)

    async def preview_failed(self, n: int = 1) -> None:
        job = {
            "_id": self.preview(n)["id"],
            "Stat": 4,
            "Props": {
                "ExDic": {"PreviewTelegram": str(USER), "PreviewSource": RENDER},
            },
        }
        with mock.patch(
            "app.services.deadline.get_job_tasks", mock.AsyncMock(return_value=[])
        ):
            await runtime._notify_preview_job_failure(USER, job, "SHOT_0040_v36", "kp", "pw")
        notified_jobs.add((job["_id"], USER))

    # ---- what the user sees ----------------------------------------------

    def assert_preview_in_place(self, kind: str, n: int = 1) -> None:
        """The card, the preview, and nothing else; nothing still animating."""
        others = {i: m for i, m in self.tg.messages.items() if i != self.card_id}
        self.assertEqual(
            [m.kind for m in others.values()], [kind], f"chat besides the card: {others}"
        )
        self.assertIn(self.preview(n)["id"], self.deleted_jobs)
        self.assertEqual(self.token_rows(), [], "no upload token left behind")
        live = [t for t in preview_state.animation_tasks.values() if not t.done()]
        self.assertEqual(live, [], "no progress animation left running")
        self.assertNotIn(self.preview(n)["id"], preview_state.message_registry)


class RequestScenarios(_ManualHarness):
    async def test_press_preview_then_the_video_replaces_the_progress_message(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        self.assertIn("Preview job queued", self.tg.messages[progress].text)
        self.assertIn(f"preview_job_cancel:{self.preview()['id']}", self.buttons[progress])
        self.assertEqual(self.tg.messages[self.card_id].text, "SHOT_0040_v36 rendering 40%")

        self.assertEqual(await self.worker_posts("small.mp4"), 202)
        await self.settle()

        self.assert_preview_in_place("video")

    async def test_a_still_render_comes_back_as_a_photo(self) -> None:
        self.render["Props"]["Frames"] = "1001"
        await self.press_preview()
        self.assertTrue(self.preview()["info"]["ExtraInfoKeyValue0"].endswith(".png"))

        await self.worker_posts("big.png")
        await self.settle()

        self.assert_preview_in_place("photo")

    async def test_the_preview_job_failing_turns_the_message_into_the_failure(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        await self.preview_failed()

        self.assertEqual(list(self.tg.messages), [self.card_id, progress])
        self.assertIn("failed", self.tg.messages[progress].text)
        live = [t for t in preview_state.animation_tasks.values() if not t.done()]
        self.assertEqual(live, [])

    async def test_a_submission_the_farm_refuses_says_so_and_leaves_no_token(self) -> None:
        self.submit_error = DeadlineSubmissionError("repository unreachable")
        await self.press_preview()

        progress = self.progress_id()
        self.assertTrue(self.tg.messages[progress].text.startswith("❌"))
        self.assertEqual(self.token_rows(), [], "the token issued for it is withdrawn")

    async def test_nothing_rendered_yet_then_send_it_when_the_render_finishes(self) -> None:
        self.render["CompletedChunks"] = 0
        await self.press_preview()
        progress = self.progress_id()
        self.assertIn("Nothing to preview yet", self.tg.messages[progress].text)
        self.assertEqual(self.submitted, [])

        await self.press(f"preview_after_render:{RENDER}", progress)
        self.assertEqual(self.progress_id(), progress, "the same message carries on")
        self.assertIn("starts as soon as the render completes", self.tg.messages[progress].text)
        self.assertEqual(self.preview()["info"]["JobDependencies"], RENDER)

        await self.worker_posts("small.mp4")
        await self.settle()
        self.assert_preview_in_place("video")


class CancelScenarios(_ManualHarness):
    async def test_cancel_while_queued_clears_the_chat_and_refuses_the_upload(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        await self.press(f"preview_job_cancel:{self.preview()['id']}", progress)

        self.assertEqual(list(self.tg.messages), [self.card_id])
        self.assertIn(self.preview()["id"], self.deleted_jobs)

        # The worker had already rendered it.
        self.assertEqual(await self.worker_posts("small.mp4"), 403)
        await self.settle()
        self.assertEqual(list(self.tg.messages), [self.card_id])
        self.assertEqual(self.token_rows(), [])

    async def test_cancel_while_the_video_is_being_sent(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        await self.worker_posts("small.mp4")
        await asyncio.wait_for(self.tg.gate_entered.wait(), 10)

        await self.press(f"preview_job_cancel:{self.preview()['id']}", progress)
        self.tg.gate.set()
        await self.settle()

        # Cancelled mid-send: the video may make it or not, depending on how
        # far Telegram got, but nothing else may be left - no "ready", no
        # "queued", no failure notice for a preview the user called off.
        for _ in range(settings.preview_upload_delivery_max_attempts):
            await self.retry_tick()
        others = [m for i, m in self.tg.messages.items() if i != self.card_id]
        self.assertIn([m.kind for m in others], ([], ["video"]), others)
        self.assertEqual(self.token_rows(), [])

    async def test_cancel_after_the_video_arrived_changes_nothing(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        await self.worker_posts("small.mp4")
        await self.settle()

        await self.press(f"preview_job_cancel:{self.preview()['id']}", progress)
        self.assert_preview_in_place("video")


class RaceScenarios(_ManualHarness):
    async def test_a_preview_that_arrives_before_its_message_is_registered(self) -> None:
        """A still renders in seconds: the photo can beat the handler's own
        "queued" edit, and that message must not stay behind, animating."""
        delivered = {"done": False}

        async def deliver_first(text):
            if "Preview job queued" in text and not delivered["done"]:
                delivered["done"] = True
                await self.worker_posts("small.png")
                await self.settle()

        self.render["Props"]["Frames"] = "1001"
        self.edit_hook = deliver_first
        await self.press_preview()
        await self.settle()

        self.assert_preview_in_place("photo")

    async def test_rate_limited_queued_edit_still_hands_the_message_to_delivery(self) -> None:
        async def rate_limit(text):
            if "Preview job queued" in text:
                raise TelegramRetryAfter(method=mock.Mock(), message="Too Many Requests", retry_after=3)

        self.edit_hook = rate_limit
        await self.press_preview()
        self.edit_hook = None

        await self.worker_posts("small.mp4")
        await self.settle()

        self.assert_preview_in_place("video")

    async def test_pressing_preview_twice_quickly(self) -> None:
        self.submit_gate = asyncio.Event()
        first = asyncio.create_task(self.press_preview())
        second = asyncio.create_task(self.press_preview())
        await asyncio.sleep(0.05)
        self.submit_gate.set()
        await asyncio.gather(first, second)

        for n in range(1, len(self.submitted) + 1):
            await self.worker_posts("small.mp4", n)
        await self.settle()

        others = [m for i, m in self.tg.messages.items() if i != self.card_id]
        self.assertEqual([m.kind for m in others], ["video"] * len(self.submitted))
        self.assertEqual(self.token_rows(), [])

    async def test_telegram_down_when_the_video_is_sent_then_retried(self) -> None:
        await self.press_preview()
        self.tg.fail("send_video", _network_error())
        await self.worker_posts("small.mp4")
        await self.settle()
        progress = self.progress_id()
        self.assertIn("is ready", self.tg.messages[progress].text)

        await self.retry_tick()
        self.assert_preview_in_place("video")

    async def test_the_user_deleting_the_progress_message_while_queued(self) -> None:
        await self.press_preview()
        del self.tg.messages[self.progress_id()]

        await self.worker_posts("small.mp4")
        await self.settle()
        self.assert_preview_in_place("video")

    async def test_recreate_after_a_failure_starts_a_fresh_preview(self) -> None:
        await self.press_preview()
        progress = self.progress_id()
        await self.preview_failed()

        await self.press(f"preview_render_options:{RENDER}", progress)
        self.assertEqual(len(self.submitted), 2)
        await self.worker_posts("small.mp4", 2)
        await self.settle()

        others = {i: m for i, m in self.tg.messages.items() if i != self.card_id}
        kinds = sorted(m.kind for m in others.values())
        self.assertEqual(kinds, ["text", "video"], others)  # the failure stays, as a record
        self.assertIn(self.preview(2)["id"], self.deleted_jobs)
        self.assertEqual(self.token_rows(), [])


class RestartScenarios(_ManualHarness):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        preview_state.message_registry.attach(settings.sqlite_db_path)
        self.addCleanup(preview_state.message_registry.detach)

    async def restart(self) -> None:
        await self._stop_animations()
        await self._cancel_tasks()
        notified_jobs.clear()
        preview_state.message_registry.forget_in_memory()
        preview_state.tracked_previews.clear()
        runtime.preview_upload_wait_notice_jobs.clear()
        preview_state.message_registry.attach(settings.sqlite_db_path)

    async def test_a_deploy_while_queued_still_replaces_the_message(self) -> None:
        await self.press_preview()
        await self.restart()

        await self.worker_posts("small.mp4")
        await self.settle()
        self.assert_preview_in_place("video")

    async def test_a_deploy_while_waiting_for_the_render(self) -> None:
        self.render["CompletedChunks"] = 0
        await self.press_preview()
        progress = self.progress_id()
        await self.press(f"preview_after_render:{RENDER}", progress)
        await self.restart()

        await self.job_finished(self.preview()["id"])
        await self.worker_posts("small.mp4")
        await self.settle()
        self.assert_preview_in_place("video")


class MidSendRegistrationScenarios(_ManualHarness):
    async def test_the_handler_attaching_its_message_while_the_video_is_sent(self) -> None:
        """The delivery looked for a progress message, found none, and is
        sending; only then does the handler register its own. The delivery
        must take that message with it when it is done."""
        real_register = handlers.register_preview_message
        self.tg.gate = asyncio.Event()
        self.tg.gate_entered = asyncio.Event()
        state = {"raced": False}

        def register_late(preview_id, chat_id, message_id, *, animate=True):
            if not state["raced"]:
                state["raced"] = True
                self._race = asyncio.ensure_future(self.worker_posts("small.mp4"))
            return real_register(preview_id, chat_id, message_id, animate=animate)

        async def wait_for_send(text):
            if "Preview job queued" in text and state["raced"]:
                await self._race
                await asyncio.wait_for(self.tg.gate_entered.wait(), 10)

        with mock.patch.object(handlers, "register_preview_message", register_late):
            # The delivery must not see the message: hold it off until sending.
            with mock.patch(
                "app.services.preview.delivery._peek_message", return_value=None
            ):
                self.edit_hook = wait_for_send
                await self.press_preview()
                self.edit_hook = None
                self.tg.gate.set()
                await self.settle()

        self.assert_preview_in_place("video")

    async def test_delivered_between_registering_and_the_queued_edit(self) -> None:
        async def deliver_now(text):
            if "Preview job queued" in text:
                self.edit_hook = None
                await self.worker_posts("small.mp4")
                await self.settle()

        self.edit_hook = deliver_now
        await self.press_preview()
        await self.settle()

        self.assert_preview_in_place("video")
