"""Shared helpers for delivering ready preview videos to a user.

Both `core.preview_upload` (worker push) and `services.preview.runtime`
(Deadline-watcher path) end with the same sequence: edit the stored progress
message to "ready", send the video (or a fallback message if too large),
record `notified_jobs`, and delete the preview job from Deadline. This module
extracts that common tail so both call sites share one implementation.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Awaitable, Callable, Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardMarkup

from app.core.bot_core import bot
from app.integrations.video_helpers import (
    VideoDeliveryPreparation,
    make_photo_jpeg,
    make_video_thumbnail,
    probe_video_metadata,
)
from app.services.job_state import notified_jobs
from app.services.preview.state import preview_state

logger = logging.getLogger(__name__)
PREVIEW_IMAGE_EXTS = {".png", ".jpg", ".jpeg"}
# Telegram refuses a photo over 10 MB; a document may be up to 50 MB.
TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024


async def _send_video_with_shape(chat_id: int, video_path: Path, caption: str) -> None:
    """Send a preview, telling Telegram what shape it is.

    Without explicit width/height and a matching thumbnail, Telegram clients
    guess the player geometry - and phones in particular guess square, which
    squashes a 3:2 render. Desktop usually gets it right, which is why this only
    showed up on mobile. Both the dimensions and the poster frame are read from
    the file actually being sent, so a video the bot re-compressed still reports
    its real size.
    """
    metadata = await asyncio.to_thread(probe_video_metadata, video_path)
    thumb_path = await asyncio.to_thread(make_video_thumbnail, video_path)

    kwargs: dict = {}
    if metadata:
        kwargs.update(
            width=metadata.width,
            height=metadata.height,
            supports_streaming=True,
        )
        if metadata.duration:
            kwargs["duration"] = metadata.duration
    else:
        logger.warning("No video metadata for %s; Telegram will guess", video_path.name)
    if thumb_path:
        kwargs["thumbnail"] = FSInputFile(str(thumb_path))

    try:
        await bot.send_video(
            chat_id,
            FSInputFile(str(video_path)),
            caption=caption,
            parse_mode="HTML",
            **kwargs,
        )
    finally:
        if thumb_path:
            with contextlib.suppress(Exception):
                thumb_path.unlink()


async def _send_photo(chat_id: int, path: Path, caption: str) -> bool:
    """Send `path` as a photo; False when Telegram refuses it as one."""
    try:
        await bot.send_photo(
            chat_id,
            FSInputFile(str(path)),
            caption=caption,
            parse_mode="HTML",
        )
        return True
    except TelegramBadRequest as exc:
        logger.warning("Telegram refused %s as a photo: %s", path.name, exc)
        return False


async def _send_image(chat_id: int, image_path: Path, caption: str) -> None:
    """Send a still preview as a photo, shrunk to a JPEG when it has to be.

    A full-resolution PNG is easily over Telegram's 10 MB photo limit, and
    Telegram also refuses photos with extreme dimensions. Such an image is
    re-encoded as a JPEG at the size Telegram displays, which looks the same in
    the chat. Only if even that is refused does it go as a file.
    """
    try:
        size = image_path.stat().st_size
    except OSError:
        size = 0
    if size <= TELEGRAM_PHOTO_MAX_BYTES and await _send_photo(chat_id, image_path, caption):
        return

    jpeg_path = None
    for quality in (2, 5, 10):
        jpeg_path = await asyncio.to_thread(make_photo_jpeg, image_path, quality=quality)
        if jpeg_path is None or jpeg_path.stat().st_size <= TELEGRAM_PHOTO_MAX_BYTES:
            break
    try:
        if jpeg_path is not None and jpeg_path.stat().st_size <= TELEGRAM_PHOTO_MAX_BYTES:
            logger.info(
                "Preview image %s (%.1f MB) sent as a %.1f MB JPEG photo",
                image_path.name,
                size / (1024 * 1024),
                jpeg_path.stat().st_size / (1024 * 1024),
            )
            if await _send_photo(chat_id, jpeg_path, caption):
                return
        logger.warning("Preview image %s goes as a file", image_path.name)
        await bot.send_document(
            chat_id,
            FSInputFile(str(image_path)),
            caption=caption,
            parse_mode="HTML",
        )
    finally:
        if jpeg_path is not None:
            with contextlib.suppress(Exception):
                jpeg_path.unlink(missing_ok=True)


def is_preview_image_path(path: str | Path) -> bool:
    return Path(path).suffix.lower() in PREVIEW_IMAGE_EXTS


def _peek_message(preview_job_id: Optional[str]) -> Optional[tuple[int, int]]:
    if not preview_job_id:
        return None
    return preview_state.message_registry.get(preview_job_id)


def _pop_message(preview_job_id: Optional[str]) -> Optional[tuple[int, int]]:
    if not preview_job_id:
        return None
    # Silent auto previews are followed without a message; stop following them
    # here too, otherwise the watcher would keep polling a delivered job.
    preview_state.tracked_previews.pop(preview_job_id, None)
    animation = preview_state.animation_tasks.pop(preview_job_id, None)
    if animation is not None and not animation.done():
        animation.cancel()
    return preview_state.message_registry.pop(preview_job_id, None)


async def _edit_or_send(
    chat_id: int,
    text: str,
    *,
    message_id: Optional[int],
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[int]:
    """Edit a stored progress message in-place; fall back to a fresh message on failure."""
    if message_id is not None:
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
            return message_id
        except Exception as edit_error:
            if "message is not modified" in str(edit_error).lower():
                # A retry: the message says "ready" from the last try. Sent
                # anew instead, the original stayed in the chat for good.
                return message_id
            logger.warning("Failed to edit preview progress message: %s", edit_error)
    sent_message = await bot.send_message(chat_id, text, reply_markup=reply_markup)
    return getattr(sent_message, "message_id", None)


async def _delete_message(chat_id: int, message_id: Optional[int]) -> None:
    if message_id is None:
        return
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception as exc:
        logger.warning("Failed to delete preview ready message %s: %s", message_id, exc)


async def send_ready_preview_video(
    *,
    target_user_id: int,
    preview_job_id: Optional[str],
    job_name: str,
    preparation: VideoDeliveryPreparation,
    caption: str,
    delete_job: Callable[[], Awaitable[bool]],
) -> None:
    """Edit the "ready" message, send the video (or fallback), notify and delete.

    `delete_job` lets the caller choose between credentials- and user_id-based
    deletion (`deadline.delete_job` vs `delete_job_by_user_id`).
    """
    stored = _peek_message(preview_job_id)
    chat_id, message_id = stored if stored else (target_user_id, None)

    ready_text = f"🎬 Preview for {job_name} is ready."
    ready_message_id = await _edit_or_send(chat_id, ready_text, message_id=message_id)
    is_image = is_preview_image_path(preparation.video_path)

    try:
        if preparation.fallback_message:
            if preparation.size_mb:
                logger.warning(
                    "Preview video %s is %.1f MB; sending fallback message",
                    preparation.video_path.name,
                    preparation.size_mb,
                )
            await bot.send_message(
                chat_id,
                preparation.fallback_message,
                parse_mode="HTML",
            )
        elif is_image:
            await _send_image(chat_id, preparation.video_path, caption)
        else:
            await _send_video_with_shape(chat_id, preparation.video_path, caption)
    except Exception:
        # A "ready" line sent just now goes, or every retry of a failing send
        # leaves another one in the chat. The progress message we edited stays:
        # the next attempt edits it again.
        if ready_message_id is not None and ready_message_id != message_id:
            await _delete_message(chat_id, ready_message_id)
        raise

    await _delete_message(chat_id, ready_message_id)

    if preview_job_id:
        latest = _pop_message(preview_job_id)
        if latest and latest != stored:
            # The request's handler attached its progress message while this
            # was being sent - a preview that took seconds. It goes too.
            await _delete_message(latest[0], latest[1])
        notified_jobs.add((preview_job_id, target_user_id))

    try:
        await delete_job()
    except Exception as exc:
        logger.warning("Failed to delete preview job %s: %s", preview_job_id, exc)
