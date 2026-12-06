"""A preview job finishing while its upload is being sent leaves no stray message.

The worker posts the video a few seconds before Deadline reports the preview
job finished. The bot was already sending it - editing the progress message to
"ready", sending the video, deleting the message - when the job-finished event
saw the upload "delivering" and wrote "Waiting for worker upload to arrive...".
Its edit hit the deleted message, so it sent a new one, which nothing ever
replaced: the video was in the chat and the notice said it was still coming.
"""

import os
import sys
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
from app.services.job_state import notified_jobs
from app.services.preview import runtime


def _job() -> dict:
    return {
        "_id": "prev1",
        "Stat": 3,
        "Props": {"ExDic": {"PreviewLocal": r"Y:\r\p.mp4", "PreviewTelegram": "42"}},
    }


def _state(status: str) -> mock.Mock:
    return mock.Mock(
        status=status,
        token="tok",
        created_at=0,
        expires_at=4102444800,
        delivery_attempts=1,
        attempts_exhausted=False,
    )


class UploadWaitRaceTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        notified_jobs.remove(("prev1", 42))
        runtime.preview_upload_wait_notice_jobs.discard("prev1")
        runtime.preview_message_registry.pop("prev1", None)

    async def _complete(self, state, *, delivering: bool):
        with mock.patch(
            "app.core.preview_upload.get_preview_upload_state_for_job",
            new=mock.AsyncMock(return_value=state),
        ), mock.patch.object(
            preview_upload, "is_delivery_in_progress", return_value=delivering
        ), mock.patch.object(
            runtime.bot, "send_message", new=mock.AsyncMock()
        ) as send, mock.patch.object(
            runtime.bot, "edit_message_text", new=mock.AsyncMock()
        ) as edit:
            result = await runtime._notify_preview_job_completion(42, _job(), "Shot", "kp", "pw")
        return result, send, edit

    async def test_an_upload_being_sent_gets_no_waiting_notice(self) -> None:
        runtime.preview_message_registry["prev1"] = (42, 7)
        result, send, edit = await self._complete(
            _state(preview_upload.STATUS_DELIVERING), delivering=True
        )
        self.assertEqual(result.status, "deferred")
        send.assert_not_awaited()
        edit.assert_not_awaited()

    async def test_an_upload_not_yet_here_still_says_it_is_coming(self) -> None:
        runtime.preview_message_registry["prev1"] = (42, 7)
        result, send, edit = await self._complete(
            _state(preview_upload.STATUS_ISSUED), delivering=False
        )
        self.assertEqual(result.status, "deferred")
        edit.assert_awaited_once()
        self.assertIn("Waiting for worker upload", edit.await_args.args[0])

    async def test_a_sent_preview_gets_no_new_waiting_message(self) -> None:
        """Its edit fails on the deleted message; the video is already out."""
        runtime.preview_message_registry["prev1"] = (42, 7)
        notified_jobs.add(("prev1", 42))
        with mock.patch.object(
            runtime.bot, "edit_message_text", new=mock.AsyncMock(side_effect=RuntimeError("gone"))
        ), mock.patch.object(runtime.bot, "send_message", new=mock.AsyncMock()) as send:
            await runtime._edit_preview_waiting_for_upload("prev1", 42, "Shot")
        send.assert_not_awaited()


class DeliveryInProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_running_delivery_task_counts_and_a_finished_one_does_not(self) -> None:
        import asyncio

        gate = asyncio.Event()

        async def _deliver(_token: str) -> None:
            await gate.wait()

        with mock.patch.object(preview_upload, "_deliver_received_upload", new=_deliver):
            preview_upload._start_delivery_task("tok")
            self.assertTrue(preview_upload.is_delivery_in_progress("tok"))
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertFalse(preview_upload.is_delivery_in_progress("tok"))
        self.assertFalse(preview_upload.is_delivery_in_progress("other"))


if __name__ == "__main__":
    unittest.main()
