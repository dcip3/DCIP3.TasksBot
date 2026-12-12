"""Auto previews and pre-submission, replayed against a fake farm.

The watcher decides from the farm's job list, its run records (SQLite) and a
few in-memory sets when a render gets a preview. Farm events (a requeue) and
the submissions themselves run as their own tasks, so the decisions race each
other. Each scenario below drives one such interleaving and counts what was
submitted: the user should get exactly one preview per render run.
"""

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:ABCDEFabcdef1234567890")
os.environ.setdefault("DEADLINE_API_URL", "https://example.local/api")
os.environ.setdefault(
    "ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from app.core import farm_events
from app.core.config import settings
from app.services import job_watcher
from app.services.job_state import auto_preview_jobs, notified_jobs
from app.services.preview import runtime
from app.services.preview.state import preview_state
from app.storage import database

USER = 5151
RENDER = "render-1"


def _stamp(seconds_ago: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return moment.isoformat().replace("+00:00", "Z")


class FakeFarm:
    """Deadline as the watcher sees it: a job list, and preview submission."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.submissions: list[dict] = []
        self.submit_gate: Optional[asyncio.Event] = None
        self.submit_started = asyncio.Event()
        self.fail_submissions = 0
        # The bot is stopped mid-submission: before Deadline took the preview
        # ("before"), or after it did but before the bot heard back ("after").
        self.crash: Optional[str] = None
        self._next = 0

    # -- renders ---------------------------------------------------------
    def render(self, stat: int, *, completed: int = 0, rendering: int = 0, date_comp: str = "") -> None:
        self.jobs[RENDER] = {
            "_id": RENDER,
            "Stat": stat,
            "OutDir": "Y:/render/shot",
            "DateComp": date_comp,
            "RenderingChunks": rendering,
            "QueuedChunks": 0,
            "CompletedChunks": completed,
            "FailedChunks": 0,
            "Props": {"Name": "Shot v01", "User": "artist"},
        }

    # -- previews --------------------------------------------------------
    def previews(self) -> list[dict]:
        return [job for job in self.jobs.values() if job["Props"].get("ExDic")]

    def set_preview(self, preview_id: str, **fields) -> None:
        self.jobs[preview_id].update(fields)

    def deliver(self, preview_id: str) -> None:
        """The video reached the chat; the bot deletes the preview job."""
        notified_jobs.add((preview_id, USER))
        self.jobs.pop(preview_id, None)

    async def submit(
        self,
        telegram_user_id,
        job_id,
        job_name,
        default_worker,
        *,
        input_wait_seconds=None,
        notify_on_failure=True,
        waiting_for_render=False,
        depends_on=None,
        wait_for_frames=True,
    ) -> bool:
        self.submit_started.set()
        if self.submit_gate is not None:
            await self.submit_gate.wait()
        if self.crash == "before":
            raise asyncio.CancelledError
        if self.fail_submissions:
            self.fail_submissions -= 1
            return False
        self._next += 1
        preview_id = f"preview-{self._next}"
        ex_dic = {
            "PreviewJob": "1",
            "PreviewSource": job_id,
            "PreviewTelegram": str(telegram_user_id),
        }
        if waiting_for_render:
            ex_dic["PreviewPresubmit"] = "1"
        render = self.jobs.get(job_id) or {}
        held = bool(depends_on) and render.get("Stat") != 3
        self.jobs[preview_id] = {
            "_id": preview_id,
            "Stat": 6 if held else 1,
            "RenderingChunks": 0,
            "CompletedChunks": 0,
            "Errs": 0,
            "Date": _stamp(0),
            "Props": {"Name": f"{job_name} - Preview", "ExDic": ex_dic},
        }
        self.submissions.append(
            {"id": preview_id, "source": job_id, "presubmit": waiting_for_render}
        )
        if self.crash == "after":
            raise asyncio.CancelledError
        runtime.track_preview_job(preview_id, telegram_user_id, job_id)
        return True

    async def list_jobs(self, *args, **kwargs) -> list[dict]:
        return [dict(job) for job in self.jobs.values()]


class AutoPreviewScenarioBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = settings.sqlite_db_path
        settings.sqlite_db_path = str(Path(self._tmp.name) / "test.db")
        await database.init_db()
        self._reset_memory()

        self.farm = FakeFarm()
        patches = [
            mock.patch("app.services.deadline.get_jobs_by_credentials", new=self.farm.list_jobs),
            mock.patch.object(runtime, "_submit_auto_preview_deadline", new=self.farm.submit),
            mock.patch.object(settings, "preview_presubmit_enabled", True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        if self.farm.submit_gate is not None:
            self.farm.submit_gate.set()
        await self._settle()
        await database.close_db()
        settings.sqlite_db_path = self._old_path
        self._tmp.cleanup()
        self._reset_memory()

    def _reset_memory(self) -> None:
        auto_preview_jobs.clear()
        notified_jobs.clear()
        preview_state.tracked_previews.clear()
        preview_state.missing_preview_strikes.clear()
        job_watcher._presubmits_in_flight.clear()

    def user(self) -> job_watcher._WatcherUser:
        return job_watcher._WatcherUser(
            telegram_user_id=USER,
            login="artist",
            password="secret",
            notifications_enabled=True,
            notification_scope="all",
            auto_scope="all",
            preview_worker=None,
            auto_preview_enabled=True,
        )

    async def _settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    async def scan(self) -> None:
        await job_watcher._scan_auto_preview_candidates([self.user()])
        await self._settle()

    async def requeue_event(self) -> None:
        await farm_events.forget_previewed_runs_of(RENDER)

    def restart(self) -> None:
        """Memory goes, the database and the farm stay."""
        auto_preview_jobs.clear()
        notified_jobs.clear()
        preview_state.tracked_previews.clear()
        job_watcher._presubmits_in_flight.clear()

    def assertSubmissions(self, count: int) -> None:
        self.assertEqual(
            len(self.farm.submissions),
            count,
            f"submissions: {self.farm.submissions}",
        )


class PresubmitScenarios(AutoPreviewScenarioBase):
    async def test_one_render_one_preview(self) -> None:
        self.farm.render(1, rendering=2)
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)
        self.assertTrue(self.farm.submissions[0]["presubmit"])

        done = _stamp(5)
        self.farm.render(3, completed=10, date_comp=done)
        await self.scan()
        self.farm.set_preview("preview-1", Stat=1)
        await self.scan()
        self.farm.deliver("preview-1")
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)

    async def test_requeue_while_the_preview_waits_on_the_render(self) -> None:
        """Requeued mid-render: the preview held on the render is still to run,
        so it covers the new run too. A second one would mean two videos."""
        self.farm.render(1, rendering=2)
        await self.scan()
        self.assertSubmissions(1)

        await self.requeue_event()
        self.farm.render(1, rendering=2)
        await self.scan()

        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.assertSubmissions(1)

    async def test_requeue_and_completion_seen_after_the_release(self) -> None:
        """The farm event releases the held preview before the woken scan
        reads the job list: it is queued, not started, and still covers it."""
        self.farm.render(1, rendering=2)
        await self.scan()
        await self.requeue_event()

        self.farm.render(3, completed=10, date_comp=_stamp(5))
        self.farm.set_preview("preview-1", Stat=1)
        await self.scan()
        self.assertSubmissions(1)

    async def test_requeue_while_the_preview_is_being_submitted(self) -> None:
        self.farm.render(1, rendering=2)
        self.farm.submit_gate = asyncio.Event()
        await self.scan()
        await self.farm.submit_started.wait()

        # Requeued before the submission returned: the record is wiped while
        # the preview is still on its way to the farm.
        await self.requeue_event()
        await self.scan()

        self.farm.submit_gate.set()
        await self._settle()
        await self.scan()
        self.assertSubmissions(1)

    async def test_restart_while_the_preview_waits(self) -> None:
        self.farm.render(1, rendering=2)
        await self.scan()
        self.restart()
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.assertSubmissions(1)

    async def test_a_failed_presubmit_falls_back_to_completion(self) -> None:
        self.farm.render(1, rendering=2)
        self.farm.fail_submissions = 1
        await self.scan()
        self.assertSubmissions(0)

        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)
        self.assertFalse(self.farm.submissions[0]["presubmit"])

    async def test_a_presubmit_failing_after_the_render_finished(self) -> None:
        """The completion was claimed while the presubmit was in flight; when
        that presubmit then fails the completion must still get its preview."""
        self.farm.render(1, rendering=2)
        self.farm.fail_submissions = 1
        self.farm.submit_gate = asyncio.Event()
        await self.scan()
        await self.farm.submit_started.wait()

        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.farm.submit_gate.set()
        await self._settle()
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)

    async def test_a_render_finished_before_any_scan(self) -> None:
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)
        self.assertFalse(self.farm.submissions[0]["presubmit"])

    async def test_requeue_after_delivery_gets_a_new_preview(self) -> None:
        self.farm.render(1, rendering=2)
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(60))
        await self.scan()
        self.farm.deliver("preview-1")
        await self.scan()

        await self.requeue_event()
        self.farm.render(1, rendering=1, completed=9)
        await self.scan()
        self.assertSubmissions(2)

    async def test_short_requeue_outrunning_the_old_preview(self) -> None:
        """The old preview is already encoding the old frames when the new run
        completes; that run needs a preview of its own."""
        self.farm.render(1, rendering=2)
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(120))
        await self.scan()
        self.farm.set_preview("preview-1", Stat=1, RenderingChunks=1, DateStart=_stamp(100))

        await self.requeue_event()
        self.farm.render(1, rendering=1, completed=9)
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.assertSubmissions(2)

    async def test_requeue_event_racing_the_completion_scan(self) -> None:
        """A requeue that lands while a presubmitted preview is pending, with
        the render finishing in the same breath, must not double up even when
        the record is wiped between two scans of the same completion."""
        self.farm.render(1, rendering=2)
        await self.scan()
        done = _stamp(5)
        self.farm.render(3, completed=10, date_comp=done)
        await self.scan()
        await self.requeue_event()
        await self.scan()
        self.assertSubmissions(1)


class RestartMidSubmissionScenarios(AutoPreviewScenarioBase):
    """A deploy restarts the bot while a presubmit is on its way to Deadline."""

    async def _crash_during_presubmit(self, when: str) -> None:
        self.farm.render(1, rendering=2)
        self.farm.submit_gate = asyncio.Event()
        await self.scan()
        await self.farm.submit_started.wait()
        self.farm.crash = when
        self.farm.submit_gate.set()
        await self._settle()
        self.restart()
        self.farm.crash = None
        self.farm.submit_gate = None

    async def test_lost_submission_is_made_again_while_rendering(self) -> None:
        await self._crash_during_presubmit("before")
        self.assertSubmissions(0)
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.assertSubmissions(1)

    async def test_lost_submission_is_made_up_at_completion(self) -> None:
        await self._crash_during_presubmit("before")
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        await self.scan()
        self.assertSubmissions(1)

    async def test_submission_deadline_took_is_not_doubled(self) -> None:
        await self._crash_during_presubmit("after")
        self.assertSubmissions(1)
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.farm.set_preview("preview-1", Stat=1)
        await self.scan()
        self.assertSubmissions(1)


class FailedPreviewNoticeScenarios(AutoPreviewScenarioBase):
    """A failed preview the farm would not delete stays in the job list."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.failed = {
            "_id": "preview-9",
            "Stat": 4,
            "Props": {
                "Name": "Shot v01 - Preview",
                "ExDic": {
                    "PreviewJob": "1",
                    "PreviewSource": RENDER,
                    "PreviewTelegram": str(USER),
                },
            },
        }
        self.notices = 0
        self.delete_results = [False, False, True]
        self.deletes = 0

        async def _notify(*args, **kwargs):
            self.notices += 1
            return USER

        async def _delete(*args, **kwargs):
            self.deletes += 1
            return self.delete_results.pop(0) if self.delete_results else True

        async def _job_info(*args, **kwargs):
            return dict(self.failed)

        for patcher in (
            mock.patch.object(job_watcher, "_notify_preview_job_failure", new=_notify),
            mock.patch("app.services.deadline.delete_job", new=_delete),
            mock.patch("app.services.deadline.get_job_info_direct", new=_job_info),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def watch(self) -> None:
        await job_watcher._process_active_preview_job("preview-9", self.user())

    async def test_reported_once_across_restarts(self) -> None:
        await self.watch()
        await self.watch()
        self.restart()
        await self.watch()
        self.restart()
        await self.watch()
        self.assertEqual(self.notices, 1)

    async def test_deleting_it_is_tried_again_quietly(self) -> None:
        await self.watch()  # the failure handler's own delete is mocked away
        self.restart()
        await self.watch()
        self.restart()
        await self.watch()
        self.assertEqual(self.deletes, 2)
        self.assertEqual(self.notices, 1)


class HeldManualPreviewScenarios(AutoPreviewScenarioBase):
    """"Send it when the render finishes": a preview asked for from the chat,
    held on the render like a pre-submitted one."""

    def held_manual_preview(self, stat: int = 6) -> None:
        self.farm.jobs["manual-1"] = {
            "_id": "manual-1",
            "Stat": stat,
            "RenderingChunks": 0,
            "CompletedChunks": 0,
            "Errs": 0,
            "Props": {
                "Name": "Shot v01 - Preview",
                "ExDic": {
                    "PreviewJob": "1",
                    "PreviewSource": RENDER,
                    "PreviewTelegram": str(USER),
                    "PreviewPresubmit": "1",
                },
            },
        }

    async def test_auto_preview_stands_aside_while_rendering(self) -> None:
        self.farm.render(1, rendering=2)
        self.held_manual_preview()
        await self.scan()
        self.assertSubmissions(0)

    async def test_completion_is_not_sent_twice(self) -> None:
        """The user asked for the video of this render; the auto preview of
        the same completion would be the same frames a second time."""
        self.farm.render(1, rendering=2)
        self.held_manual_preview()
        await self.scan()
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.held_manual_preview(stat=1)  # released by the farm event
        await self.scan()
        self.assertSubmissions(0)

    async def test_cancelled_manual_preview_leaves_the_completion_to_auto(self) -> None:
        self.farm.render(1, rendering=2)
        self.held_manual_preview()
        await self.scan()
        self.farm.jobs.pop("manual-1")  # the user pressed Cancel
        self.farm.render(3, completed=10, date_comp=_stamp(5))
        await self.scan()
        self.assertSubmissions(1)


if __name__ == "__main__":
    unittest.main()


class GivingUpOnAFailingPreviewScenarios(AutoPreviewScenarioBase):
    """A preview that fails, is replaced, and fails again is given up on - once.

    In production the give-up deleted the replacement, the watcher then found
    it gone, took it for a lost preview and cleared the run's records, and the
    next scan made a third preview of the same render: it failed the same way
    and "keeps failing" reached the chat a second time, two minutes on.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        job_watcher._recently_replaced_previews.clear()
        self.addCleanup(job_watcher._recently_replaced_previews.clear)
        self.notices: list[str] = []

        async def _delete(login, password, job_id):
            return self.farm.jobs.pop(job_id, None) is not None

        async def _job_info(login, password, job_id):
            job = self.farm.jobs.get(job_id)
            return dict(job) if job else None

        async def _send(chat_id, text, **kwargs):
            self.notices.append(text)

        async def _no_workers(*args, **kwargs):
            return []

        for patcher in (
            mock.patch("app.services.deadline.delete_job", new=_delete),
            mock.patch("app.services.deadline.get_job_info_direct", new=_job_info),
            mock.patch("app.services.deadline.get_workers_by_credentials", new=_no_workers),
            mock.patch.object(job_watcher.bot, "send_message", new=_send),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def reconcile(self) -> None:
        await job_watcher._reconcile_previews(self.user(), await self.farm.list_jobs())
        await self._settle()

    async def follow_previews(self) -> None:
        """The active-preview pass, three times: enough to call a job gone."""
        for _ in range(job_watcher._MISSING_PREVIEW_STRIKES):
            for preview_id, (owner, _src) in list(preview_state.tracked_previews.items()):
                await job_watcher._process_active_preview_job(preview_id, self.user())
        await self._settle()

    async def fail(self, preview_id: str) -> None:
        self.farm.set_preview(preview_id, Stat=1, Errs=job_watcher._PREVIEW_ERROR_LIMIT)
        await self.reconcile()

    async def test_given_up_once_and_not_previewed_again(self) -> None:
        self.farm.render(3, completed=10, date_comp=_stamp(60))
        await self.scan()
        self.assertSubmissions(1)

        await self.fail("preview-1")
        self.assertSubmissions(2)  # one fresh try
        await self.fail("preview-2")
        self.assertEqual(len(self.notices), 1)
        self.assertIn("keeps failing", self.notices[0])

        for _ in range(3):
            await self.follow_previews()
            await self.scan()
            await self.reconcile()

        self.assertSubmissions(2)
        self.assertEqual(len(self.notices), 1, self.notices)

    async def test_given_up_survives_a_restart(self) -> None:
        self.farm.render(3, completed=10, date_comp=_stamp(60))
        await self.scan()
        await self.fail("preview-1")
        await self.fail("preview-2")
        self.restart()

        for _ in range(3):
            await self.follow_previews()
            await self.scan()
            await self.reconcile()

        self.assertSubmissions(2)
        self.assertEqual(len(self.notices), 1, self.notices)
