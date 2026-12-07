"""Preview runtime workflows: progress registry, delivery notifications, and auto-preview orchestration."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.bot_core import bot
from app.core.config import settings
from app.core.ui_helpers import cancel_inline_button
from app.integrations.video_helpers import get_file_size_mb
from app.services.preview.state import preview_state

logger = logging.getLogger(__name__)
_PREVIEW_RESOLVE_TIMEOUT_SECONDS = 60.0
_LOCAL_FILE_RETRY_DELAYS = (0, 1, 2, 4, 8, 12)

# Track preview submission progress messages (preview_job_id -> (chat_id, message_id)).
preview_message_registry = preview_state.message_registry
preview_animation_tasks = preview_state.animation_tasks
preview_upload_wait_notice_jobs = preview_state.upload_wait_notice_jobs
preview_tracked_jobs = preview_state.tracked_previews
preview_missing_strikes = preview_state.missing_preview_strikes


@dataclass(frozen=True)
class PreviewCompletionResult:
    status: str
    user_id: Optional[int] = None


def register_preview_message(
    preview_job_id: str,
    chat_id: int,
    message_id: int,
    *,
    animate: bool = True,
) -> None:
    """Store the progress message info for a manually requested preview.

    A preview held until its render finishes may wait for hours; animating
    its message all that time only runs into Telegram's rate limits, so such
    a message is left as it was written.
    """
    preview_message_registry[preview_job_id] = (chat_id, message_id)
    existing = preview_animation_tasks.pop(preview_job_id, None)
    if existing and not existing.done():
        existing.cancel()
    if animate:
        preview_animation_tasks[preview_job_id] = asyncio.create_task(
            _run_preview_animation(preview_job_id, chat_id, message_id)
        )


def track_preview_job(
    preview_job_id: str,
    telegram_user_id: int,
    source_job_id: Optional[str] = None,
) -> None:
    """Follow a preview job that has no progress message in chat.

    Auto previews are silent until the video is ready, but the watcher still
    has to notice failures and deliver results for them.
    """
    preview_tracked_jobs[preview_job_id] = (telegram_user_id, source_job_id)


def untrack_preview_job(preview_job_id: str) -> Optional[tuple[int, Optional[str]]]:
    preview_missing_strikes.pop(preview_job_id, None)
    return preview_tracked_jobs.pop(preview_job_id, None)


def pop_preview_message(preview_job_id: str) -> Optional[tuple[int, int]]:
    """Retrieve and remove stored progress message for a preview job."""
    preview_upload_wait_notice_jobs.discard(preview_job_id)
    untrack_preview_job(preview_job_id)
    info = preview_message_registry.pop(preview_job_id, None)
    task = preview_animation_tasks.pop(preview_job_id, None)
    if task and not task.done():
        task.cancel()
    return info


def peek_preview_message(preview_job_id: str) -> Optional[tuple[int, int]]:
    """Return stored progress message info without unregistering the preview job."""
    return preview_message_registry.get(preview_job_id)


def stop_preview_animation(preview_job_id: str) -> None:
    """Stop progress animation while keeping the preview job registered."""
    task = preview_animation_tasks.pop(preview_job_id, None)
    if task and not task.done():
        task.cancel()


async def _run_preview_animation(preview_job_id: str, chat_id: int, message_id: int) -> None:
    """Animate the preview queued message until the job finishes."""
    frames = ["□ □ □", "■ □ □", "■ ■ □", "■ ■ ■"]
    index = 1
    sleep_seconds = 4

    cancel_keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [cancel_inline_button(callback_data=f"preview_job_cancel:{preview_job_id}")]
        ]
    )

    try:
        while preview_message_registry.get(preview_job_id) == (chat_id, message_id):
            frame = frames[index % len(frames)]
            text = f"✅ Preview job queued\n{frame}"
            try:
                await bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=cancel_keyboard,
                )
            except TelegramRetryAfter as rate_exc:
                logger.warning(
                    "Preview animation rate limited for job %s: retry in %s seconds",
                    preview_job_id,
                    rate_exc.retry_after,
                )
                await asyncio.sleep(rate_exc.retry_after)
                continue
            except Exception as edit_error:
                message = str(edit_error).lower()
                if "message is not modified" in message:
                    index += 1
                    await asyncio.sleep(1)
                    continue
                logger.debug(
                    "Preview animation edit failed for job %s: %s",
                    preview_job_id,
                    edit_error,
                )
                return
            index += 1
            await asyncio.sleep(sleep_seconds)
    except asyncio.CancelledError:
        logger.debug("Preview animation task cancelled for job %s", preview_job_id)


def _extract_preview_context(
    props: Dict[str, Any],
    default_user_id: int,
) -> Tuple[str, str, str, int, Dict[str, Any], Optional[str]]:
    """Extract preview metadata from job properties."""
    local_path_hint = props.get("Ex0") or ""
    dropbox_path_hint = props.get("Ex1") or ""
    render_path_hint = ""

    extra_dict = props.get("ExDic") or {}
    if not isinstance(extra_dict, dict):
        extra_dict = {}

    local_path_hint = extra_dict.get("PreviewLocal", local_path_hint)
    dropbox_path_hint = extra_dict.get("PreviewDropbox", dropbox_path_hint)
    render_path_hint = extra_dict.get("PreviewRenderPath", render_path_hint)
    preview_user_id_str = extra_dict.get("PreviewTelegram")
    preview_source_id = extra_dict.get("PreviewSource")

    for key in (
        "ExtraInfoKeyValue0",
        "ExtraInfoKeyValue1",
        "ExtraInfoKeyValue2",
        "ExtraInfoKeyValue3",
        "ExtraInfoKeyValue4",
        "ExtraInfoKeyValue5",
    ):
        value = props.get(key)
        if not value or "=" not in value:
            continue
        prefix, payload = value.split("=", 1)
        if prefix == "PreviewLocal":
            local_path_hint = payload
        elif prefix == "PreviewDropbox":
            dropbox_path_hint = payload
        elif prefix == "PreviewRenderPath":
            render_path_hint = payload
        elif prefix == "PreviewTelegram":
            preview_user_id_str = payload
        elif prefix == "PreviewSource":
            preview_source_id = payload

    target_user_id = default_user_id
    if preview_user_id_str:
        try:
            target_user_id = int(str(preview_user_id_str).strip())
        except (TypeError, ValueError):
            logger.warning(
                "Invalid PreviewTelegram value '%s' in preview job metadata",
                preview_user_id_str,
            )

    source_job_id: Optional[str] = None
    if preview_source_id:
        source_job_id = str(preview_source_id).strip() or None

    return local_path_hint, dropbox_path_hint, render_path_hint, target_user_id, extra_dict, source_job_id


def _parse_deadline_timestamp(raw_value: object) -> Optional[float]:
    if not raw_value:
        return None
    raw = str(raw_value).strip()
    if not raw or raw == "0001-01-01T00:00:00Z":
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _preview_upload_wait_expired(
    job: dict,
    state_created_at: int,
    state_expires_at: int = 0,
) -> bool:
    """Decide whether to stop waiting for the worker upload.

    While the preview-upload token is still valid we keep deferring — the
    Deadline preview job may have queued for hours behind unrelated tasks, so
    the historical 600-seconds-after-DateComp window was firing while the
    worker was still legitimately retrying its HTTP push.
    """
    now = time.time()
    if state_expires_at and now < float(state_expires_at):
        return False

    completed_at = _parse_deadline_timestamp(job.get("DateComp") or job.get("Props", {}).get("DateComp"))
    wait_started_at = completed_at or float(state_created_at or 0)
    if wait_started_at <= 0:
        wait_started_at = now
    return (now - wait_started_at) >= settings.preview_upload_delivery_wait_seconds


async def _edit_preview_waiting_for_upload(
    job_id: str,
    target_user_id: int,
    job_name: str,
) -> None:
    """Turn the preview's progress message into "waiting for the upload".

    Only ever an edit. A notice sent as a message of its own outlived the
    video: the delivery replaces and deletes the progress message, and knew
    nothing of this one. With no progress message - a silent auto preview -
    there is nothing to say until the video itself.
    """
    from app.services.job_state import notified_jobs

    if (job_id, target_user_id) in notified_jobs:
        return
    stored_message = preview_message_registry.get(job_id)
    if not stored_message:
        return
    stop_preview_animation(job_id)
    message_text = (
        f"⏳ Preview for {job_name} finished. Waiting for worker upload to arrive..."
    )
    chat_id, message_id = stored_message
    try:
        await bot.edit_message_text(
            message_text,
            chat_id=chat_id,
            message_id=message_id,
        )
    except Exception as edit_error:
        if "message is not modified" not in str(edit_error).lower():
            logger.debug(
                "Failed to edit preview upload waiting message for job %s: %s",
                job_id,
                edit_error,
            )
            return
    preview_upload_wait_notice_jobs.add(job_id)


async def _notify_preview_job_completion(
    telegram_user_id: int,
    job: dict,
    job_name: str,
    login: str,
    password: str,
) -> PreviewCompletionResult:
    """Send ready preview video to the user when the ffmpeg job finishes."""
    props = job.get("Props", {})
    job_id = job.get("_id", "")

    (
        local_path_hint,
        dropbox_path_hint,
        render_path_hint,
        target_user_id,
        extra_dict,
        source_job_id,
    ) = _extract_preview_context(props, telegram_user_id)

    final_path: Optional[Path] = None
    display_path_hint = dropbox_path_hint

    if final_path is None:
        local_path = Path(local_path_hint) if local_path_hint else None
        if local_path is None:
            await bot.send_message(
                target_user_id,
                f"⚠️ Preview for {job_name} is ready, but the file path is missing.",
            )
            logger.warning("Preview job %s has no recorded paths", job_id)
            return PreviewCompletionResult("notified", target_user_id)

        upload_state = None
        if not local_path.exists():
            # The bot host (VPS) usually cannot see render paths at all — the
            # worker HTTP upload is the delivery channel there. Consult the
            # upload state first instead of polling an unreachable path.
            try:
                from app.core.preview_upload import get_preview_upload_state_for_job

                upload_state = await get_preview_upload_state_for_job(job_id)
            except Exception as upload_state_error:
                logger.warning(
                    "Failed to inspect preview upload token for job %s: %s",
                    job_id,
                    upload_state_error,
                )

            from app.core.preview_upload import STATUS_DELIVERED, finish_delivered_preview

            if upload_state is not None and upload_state.status == STATUS_DELIVERED:
                # Its video went out before a restart; only the job is left.
                finish_delivered_preview(upload_state.token, target_user_id, job_id)
                return PreviewCompletionResult("notified", target_user_id)

            if upload_state is not None:
                wait_expired = _preview_upload_wait_expired(
                    job,
                    upload_state.created_at,
                    upload_state.expires_at,
                )
                attempts_exhausted = upload_state.attempts_exhausted
                from app.core.preview_upload import is_delivery_in_progress

                if is_delivery_in_progress(upload_state.token):
                    # The worker's video arrived and is being sent: that
                    # delivery replaces the message and deletes it. A "waiting"
                    # notice now outlives the video as a stray message.
                    logger.info(
                        "Preview job %s finished while its upload is being delivered",
                        job_id,
                    )
                    return PreviewCompletionResult("deferred", target_user_id)
                if not wait_expired and not attempts_exhausted:
                    await _edit_preview_waiting_for_upload(
                        job_id,
                        target_user_id,
                        job_name,
                    )
                    logger.info(
                        "Preview job %s waiting for upload delivery (status=%s attempts=%s)",
                        job_id,
                        upload_state.status,
                        upload_state.delivery_attempts,
                    )
                    return PreviewCompletionResult("deferred", target_user_id)
            else:
                # No upload channel: give a slow shared filesystem a moment to
                # expose the freshly written file (local/on-prem deployments).
                deadline = time.monotonic() + _PREVIEW_RESOLVE_TIMEOUT_SECONDS
                for delay in _LOCAL_FILE_RETRY_DELAYS:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if delay:
                        await asyncio.sleep(min(delay, remaining))
                    if local_path.exists():
                        break

        if not local_path.exists():
            retry_markup = None
            if source_job_id:
                retry_markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🔁 Recreate preview",
                                callback_data=f"preview_render_options:{source_job_id}",
                            )
                        ]
                    ]
                )

            from app.core.path_utils import normalize_preview_path

            display_local_path = normalize_preview_path(str(local_path)) or str(local_path)
            if upload_state is not None:
                details = [
                    f"Upload status: {upload_state.status}",
                    f"Delivery attempts: {upload_state.delivery_attempts}/{settings.preview_upload_delivery_max_attempts}",
                ]
                if upload_state.last_error:
                    details.append(f"Last error: {upload_state.last_error}")
                message_text = (
                    f"⚠️ Preview for {job_name} finished, but the worker upload could not be delivered.\n"
                    f"{display_local_path}\n\n"
                    + "\n".join(details)
                    + "\n\nThe preview job will be removed."
                )
            else:
                message_text = (
                    f"⚠️ Preview for {job_name} finished, but the file is still not available at:\n"
                    f"{display_local_path}\n\n"
                    "Possible reasons: the preview upload token expired or the path is not accessible "
                    "from the bot host. The preview job will be removed."
                )

            stored_message = pop_preview_message(job_id)
            if stored_message:
                chat_id, message_id = stored_message
                try:
                    await bot.edit_message_text(
                        message_text,
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=retry_markup,
                    )
                except Exception as edit_error:
                    logger.warning(
                        "Failed to edit preview progress message for job %s: %s",
                        job_id,
                        edit_error,
                    )
                    await bot.send_message(
                        target_user_id,
                        message_text,
                        reply_markup=retry_markup,
                    )
            else:
                await bot.send_message(
                    target_user_id,
                    message_text,
                    reply_markup=retry_markup,
                )

            try:
                from app.services.deadline import delete_job

                deleted = await delete_job(login, password, job_id)
                if deleted:
                    logger.info("Preview job %s deleted after missing output", job_id)
                else:
                    logger.warning("Failed to delete preview job %s after missing output", job_id)
            except Exception as delete_error:
                logger.warning(
                    "Error deleting preview job %s after missing output: %s",
                    job_id,
                    delete_error,
                )

            logger.warning("Preview file %s not found after job %s", local_path, job_id)
            return PreviewCompletionResult("notified", target_user_id)

        final_path = local_path

    from app.core.path_utils import normalize_preview_path
    from app.core.preview_text import build_preview_caption
    from app.integrations.video_helpers import VideoDeliveryPreparation
    from app.services.deadline import delete_job
    from app.services.preview.delivery import is_preview_image_path, send_ready_preview_video

    max_video_size_mb = 45.0
    size_mb = get_file_size_mb(final_path)
    path_hint = render_path_hint or display_path_hint or str(final_path)
    display_path = normalize_preview_path(path_hint) or str(final_path)
    fallback_message = None
    if not is_preview_image_path(final_path) and size_mb > max_video_size_mb:
        location_hint = f"<code>{display_path}</code>"
        fallback_message = (
            "⚠️ Preview video is ready but too large to send via Telegram "
            f"({size_mb:.1f} MB > {max_video_size_mb:.0f} MB).\n"
            f"Please download it manually:\n{location_hint}"
        )

    preparation = VideoDeliveryPreparation(
        video_path=final_path,
        size_mb=size_mb,
        fallback_message=fallback_message,
    )
    caption = build_preview_caption(final_path.name, display_path)

    async def _delete() -> bool:
        deleted = await delete_job(login, password, job_id)
        if deleted:
            logger.info("Preview job %s deleted from Deadline after completion", job_id)
        else:
            logger.warning("Failed to delete preview job %s from Deadline", job_id)
        return deleted

    await send_ready_preview_video(
        target_user_id=target_user_id,
        preview_job_id=job_id,
        job_name=job_name,
        preparation=preparation,
        caption=caption,
        delete_job=_delete,
    )

    logger.info("Preview video sent to user %s for job %s", target_user_id, job_id)
    return PreviewCompletionResult("delivered", target_user_id)


async def _preview_video_already_arrived(job_id: str, target_user_id: int) -> bool:
    """Whether the worker's video reached the bot before its task failed.

    A worker can upload and then fail on its way out. The video is then being
    sent, or already in the chat, and "❌ Preview failed" next to it is wrong;
    the delivery reports for itself if it cannot send it, and deletes the job.
    """
    try:
        from app.core.preview_upload import (
            STATUS_DELIVERED,
            finish_delivered_preview,
            get_preview_upload_state_for_job,
        )

        state = await get_preview_upload_state_for_job(job_id)
    except Exception as exc:
        logger.warning("Failed to inspect preview upload for failed job %s: %s", job_id, exc)
        return False
    if state is None:
        return False
    if state.status == STATUS_DELIVERED:
        finish_delivered_preview(state.token, target_user_id, job_id)
    elif not state.has_received_file:
        return False
    logger.info(
        "Preview job %s failed after its video arrived (upload %s); not reporting it",
        job_id,
        state.status,
    )
    return True


async def _notify_preview_job_failure(
    telegram_user_id: int,
    job: dict,
    job_name: str,
    login: str,
    password: str,
) -> Optional[int]:
    """Notify requester about a failed preview job and include worker error details."""
    job_id = job.get("_id", "")
    props = job.get("Props", {})

    (
        _local_hint,
        _dropbox_hint,
        _render_hint,
        target_user_id,
        _extra_dict,
        source_job_id,
    ) = _extract_preview_context(props, telegram_user_id)

    if await _preview_video_already_arrived(job_id, target_user_id):
        return target_user_id

    try:
        # Its worker gave up; nothing will be posted with it now.
        from app.core.preview_upload import drop_preview_upload_for_job

        await drop_preview_upload_for_job(job_id)
    except Exception as drop_error:
        logger.warning("Could not withdraw the upload of failed preview %s: %s", job_id, drop_error)

    safe_name = html.escape(job_name)
    failure_title = f"❌ Preview for {safe_name} failed."
    stored_message = pop_preview_message(job_id)
    edited_progress: Optional[Tuple[int, int]] = None
    if stored_message:
        chat_id, message_id = stored_message
        try:
            await bot.edit_message_text(
                failure_title,
                chat_id=chat_id,
                message_id=message_id,
            )
            edited_progress = (chat_id, message_id)
        except Exception as edit_error:
            logger.warning(
                "Failed to edit preview progress message for job %s failure: %s",
                job_id,
                edit_error,
            )
            edited_progress = None

    worker_names: List[str] = []
    try:
        from app.services.deadline import get_job_tasks, get_worker_report_contents

        tasks = await get_job_tasks(login, password, job_id)
        for task in tasks:
            if not isinstance(task, dict):
                continue
            worker = task.get("Slave") or task.get("Worker") or task.get("Machine")
            if worker:
                worker_names.append(str(worker))
    except Exception as task_error:
        logger.warning(
            "Could not gather worker names for failed preview job %s: %s",
            job_id,
            task_error,
        )

    if not worker_names:
        fallback_worker = props.get("Mach") or props.get("Slave")
        if fallback_worker:
            worker_names.append(str(fallback_worker))

    worker_names = list(dict.fromkeys(worker_names))

    error_segments: List[str] = []
    try:
        if worker_names:
            reports = await get_worker_report_contents(login, password, worker_names)
            for report in reports:
                report_type = report.get("type")
                if str(report_type) not in {"1", "ErrorReport"}:
                    continue
                contents = report.get("contents") or ""
                if not contents:
                    continue
                worker_label = html.escape(str(report.get("worker") or "Unknown worker"))
                title_raw = report.get("title")
                header = f"• {worker_label}"
                if title_raw:
                    header += f" — {html.escape(str(title_raw))}"
                snippet_lines = contents.strip().splitlines()
                if not snippet_lines:
                    continue
                snippet = "\n".join(snippet_lines[:20])
                escaped_snippet = html.escape(snippet)
                error_segments.append(f"{header}\n<pre>{escaped_snippet}</pre>")
    except Exception as reports_error:
        logger.warning(
            "Failed to fetch worker reports for job %s: %s",
            job_id,
            reports_error,
        )

    body = "\n\n".join(error_segments) if error_segments else "No worker error logs were retrieved."
    full_message = f"{failure_title}\n\n{body}"

    retry_markup = None
    if source_job_id:
        retry_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔁 Recreate preview",
                        callback_data=f"preview_render_options:{source_job_id}",
                    )
                ]
            ]
        )

    if edited_progress is not None:
        chat_id, message_id = edited_progress
        try:
            await bot.edit_message_text(
                full_message,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="HTML",
                reply_markup=retry_markup,
            )
        except Exception as edit_error:
            logger.warning(
                "Failed to update preview failure message for job %s: %s",
                job_id,
                edit_error,
            )
            await bot.send_message(
                target_user_id,
                full_message,
                parse_mode="HTML",
                reply_markup=retry_markup,
            )
    else:
        await bot.send_message(
            target_user_id,
            full_message,
            parse_mode="HTML",
            reply_markup=retry_markup,
        )

    try:
        from app.services.deadline import delete_job

        deleted = await delete_job(login, password, job_id)
        if deleted:
            logger.info("Failed preview job %s deleted from Deadline", job_id)
        else:
            logger.warning("Failed to delete preview job %s from Deadline", job_id)
    except Exception as delete_error:
        logger.warning(
            "Error deleting failed preview job %s: %s",
            job_id,
            delete_error,
        )

    return target_user_id


async def _submit_auto_preview_deadline(
    telegram_user_id: int,
    job_id: str,
    job_name: str,
    default_worker: Optional[str],
    *,
    input_wait_seconds: Optional[int] = None,
    notify_on_failure: bool = True,
    waiting_for_render: bool = False,
    depends_on: Optional[str] = None,
    wait_for_frames: bool = True,
) -> bool:
    """Submit a Deadline preview job and register progress tracking.

    These previews cover the whole render, so by default they wait Pending
    until its frames are on the farm; a replacement for a preview of the
    frames rendered so far passes wait_for_frames=False.
    """
    from app.services.deadline import WorkerStatusError
    from app.services.preview.render import PreviewSubmissionError, create_video_from_job
    from app.storage.user_settings import PREVIEW_DEFAULT_WORKER_AUTO

    result = None
    fallback_used = False
    auto_mode = default_worker == PREVIEW_DEFAULT_WORKER_AUTO
    try:
        if auto_mode:
            default_worker = None
        result = await create_video_from_job(
            telegram_user_id,
            job_id,
            specific_worker=default_worker,
            skip_worker_validation=True,
            input_wait_seconds=input_wait_seconds,
            presubmitted=waiting_for_render,
            depends_on=depends_on,
            wait_for_frames=wait_for_frames,
        )
    except PreviewSubmissionError as exc:
        if not notify_on_failure:
            logger.warning("Auto preview presubmission failed for job %s: %s", job_id, exc)
            return False
        await bot.send_message(
            telegram_user_id,
            f"❌ Auto preview: {exc.user_message}",
        )
        return False
    except WorkerStatusError as worker_error:
        logger.warning(
            "Auto preview default worker unavailable for job %s: %s",
            job_id,
            worker_error,
        )
        fallback_used = True
        try:
            result = await create_video_from_job(
                telegram_user_id,
                job_id,
                use_any_machine=True,
                skip_worker_validation=True,
                input_wait_seconds=input_wait_seconds,
                presubmitted=waiting_for_render,
                depends_on=depends_on,
                wait_for_frames=wait_for_frames,
            )
        except Exception as exc:
            logger.error("Auto preview fallback submission failed for job %s: %s", job_id, exc)
            result = None
    except Exception as exc:
        logger.error("Auto preview submission failed for job %s: %s", job_id, exc)
        result = None

    if not result:
        if notify_on_failure:
            await bot.send_message(
                telegram_user_id,
                "❌ Auto preview: failed to submit preview job.",
            )
        return False

    # Auto previews stay silent until the video is ready: the user did not ask
    # for anything, so a progress message would just sit in the chat (for the
    # whole render, in the pre-submitted case). The watcher still follows the
    # job so failures are reported and the result gets delivered.
    preview_id = result.get("preview_job_id")
    if preview_id:
        track_preview_job(str(preview_id), telegram_user_id, job_id)
    logger.info(
        "Auto preview %s queued for %s%s (%s)",
        preview_id,
        job_name,
        " on any worker" if fallback_used else "",
        "waiting for render" if waiting_for_render else "render finished",
    )
    return True


async def _run_auto_preview_for_job(
    telegram_user_id: int,
    job_id: str,
    job_name: str,
    default_worker: Optional[str],
) -> None:
    """Dispatch auto preview creation for the completed render job."""
    try:
        await _submit_auto_preview_deadline(
            telegram_user_id,
            job_id,
            job_name,
            default_worker,
        )
    except Exception as exc:
        logger.error("Auto preview workflow failed for job %s: %s", job_id, exc)
