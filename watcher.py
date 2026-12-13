"""
1TamilMV Recently Added Priority Watcher & Multi-Client Uploader
==================================================================
- Scrapes `1TamilMV` homepage Recently Added topics on startup (backfill, priority=1)
- Polls periodically (`POLL_INTERVAL_SECONDS`) and enqueues newly detected topics at
  `priority=0` so brand-new releases download/upload BEFORE older backfill posts.
- Processes topics through `TOPIC_WORKERS`, `DOWNLOAD_WORKERS`, and `UPLOAD_WORKERS`
  with round-robin multi-client upload routing (`EXTRA_BOT_TOKENS`, `PREMIUM_SESSION_STRING`).
"""

import asyncio
import html
import logging
import os
from pathlib import Path
import shutil
import time

from cbgram import Client, filters
from cbgram.enums import ParseMode
from cbgram.types import Message

from config import WatcherConfig
from downloader import VIDEO_EXTENSIONS, download_magnet_or_torrent
from release_utils import (
    extract_languages_from_text,
    format_af_release_name,
    plan_topic_slots,
)
from state_store import PersistentStateStore
from status_board import WatcherStatusBoard, format_bytes
from tamilmv_scraper import (
    extract_topic_id,
    extract_topic_magnets,
    fetch_recently_added_topics,
)

logger = logging.getLogger("tamilmv.watcher")


def _is_admin(message: Message, config: WatcherConfig) -> bool:
    if not config.admin_ids:
        return True
    user = getattr(message, "from_user", None)
    if not user:
        return False
    uid = user.id
    uname = (user.username or "").lower()
    for admin in config.admin_ids:
        if isinstance(admin, int) and uid == admin:
            return True
        if isinstance(admin, str) and uname and uname == admin.lstrip("@").lower():
            return True
    return False


def build_caption(
    file_path: Path,
    topic_title: str,
    slot_res: str,
    source_label: str,
    lang_bucket: str,
    heading: str,
) -> tuple[str, str]:
    langs = extract_languages_from_text(f"{file_path.name} {heading} {topic_title}")
    if not langs and lang_bucket and lang_bucket != "Default":
        langs = extract_languages_from_text(lang_bucket)
    lang_line = " + ".join(langs) if langs else "Multi / Original"

    clean_name = format_af_release_name(file_path.name, fallback_langs=langs)
    quality_line = f"{slot_res} · {source_label}" if source_label else slot_res
    size_line = format_bytes(file_path.stat().st_size) if file_path.exists() else "N/A"

    caption = (
        f"<b>🎬 {html.escape(clean_name)}</b>\n\n"
        f"<blockquote><b>⚙️ Quality :</b> <code>{html.escape(quality_line)}</code>\n"
        f"<b>🔊 Lang    :</b> <code>{html.escape(lang_line)}</code>\n"
        f"<b>📦 Size    :</b> <code>{html.escape(size_line)}</code></blockquote>"
    )[:1024]
    return clean_name, caption


class TamilMVWatcherService:
    def __init__(self, app: Client, config: WatcherConfig):
        self.app = app
        self.config = config
        self.state = PersistentStateStore(config.state_file)
        self.board = WatcherStatusBoard(app, config)

        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq_counter: int = 0
        self._enqueued_tids: set[str] = set()
        self._initial_scan_done: bool = False
        self.paused: bool = False

        self._worker_tasks: list[asyncio.Task] = []
        self._poll_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        await self.state.load(self.app, self.config.log_channel_id)
        for idx in range(self.config.topic_workers):
            self._worker_tasks.append(asyncio.create_task(self._topic_worker(idx + 1)))
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info(
            "1TamilMV Watcher started (poll=%ss, topic_workers=%d, dl_workers=%d, ul_workers=%d)",
            self.config.poll_interval_seconds,
            self.config.topic_workers,
            self.config.download_workers,
            self.config.upload_workers,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task:
            self._poll_task.cancel()
        for t in self._worker_tasks:
            t.cancel()
        await self.state.save(self.app, self.config.log_channel_id)

    async def _enqueue_topic(self, topic: dict, is_priority: bool) -> bool:
        tid = str(topic.get("tid") or extract_topic_id(topic.get("url") or "") or topic.get("url"))
        if self.state.is_tid_done(tid) or tid in self._enqueued_tids:
            return False

        self._enqueued_tids.add(tid)
        self._seq_counter += 1
        priority = 0 if is_priority else 1
        self.board.mark_queued(tid, topic.get("title") or tid, is_priority=is_priority)
        await self.queue.put((priority, self._seq_counter, {**topic, "tid": tid, "is_priority": is_priority}))
        return True

    async def scan_once(self) -> tuple[int, int]:
        """
        Scan 1TamilMV Recently Added topics.
        - On the very first scan after boot: enqueue unseen items as backfill (`priority=1`).
        - On subsequent scans (and for freshly discovered top entries): enqueue as high priority (`priority=0`)!
        Returns `(discovered_total, newly_enqueued)`.
        """
        topics = await asyncio.to_thread(
            fetch_recently_added_topics,
            self.config.tamilmv_base_url,
            self.config.max_recent_topics,
        )
        added = 0
        is_followup_scan = self._initial_scan_done

        for topic in topics:
            if await self._enqueue_topic(topic, is_priority=is_followup_scan):
                added += 1

        self._initial_scan_done = True
        if added:
            logger.info(
                "1TamilMV scan found %d topics (%d newly queued as %s)",
                len(topics),
                added,
                "PRIORITY_NEW" if is_followup_scan else "BACKFILL",
            )
        return len(topics), added

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.paused:
                try:
                    await self.scan_once()
                except Exception as exc:
                    logger.warning("1TamilMV Recently Added scan failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.poll_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _topic_worker(self, worker_id: int) -> None:
        while not self._stop_event.is_set():
            priority, _, topic = await self.queue.get()
            tid = str(topic["tid"])
            try:
                while self.paused and not self._stop_event.is_set():
                    await asyncio.sleep(2)
                self.board.mark_dequeued(tid)
                await self._process_topic(topic)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("Topic worker #%d error on %r: %s", worker_id, topic.get("title"), exc)
            finally:
                self._enqueued_tids.discard(tid)
                self.queue.task_done()

    async def _process_topic(self, topic: dict) -> None:
        tid = str(topic["tid"])
        topic_url = topic["url"]
        logger.info("Processing 1TamilMV topic [%s] %r -> %s", tid, topic.get("title"), topic_url)

        info = await asyncio.to_thread(extract_topic_magnets, topic_url, self.config.tamilmv_base_url)
        topic_title = info.get("page_title") or topic.get("title") or tid
        qualities = info.get("qualities") or []
        if not qualities:
            logger.info("No magnets/torrents found on topic [%s]: %s", tid, topic_url)
            self.state.mark_tid_done(tid)
            await self.state.save(self.app, self.config.log_channel_id)
            return

        effective_max_mb = self.config.effective_max_file_mb
        slots = plan_topic_slots(
            topic_title=topic_title,
            qualities=qualities,
            max_file_mb=effective_max_mb,
            max_quality=self.config.max_quality,
            target_languages=self.config.target_languages,
        )
        if not slots:
            logger.info("All entries filtered out (size/quality/lang) for topic [%s]", tid)
            self.state.mark_tid_done(tid)
            await self.state.save(self.app, self.config.log_channel_id)
            return

        if not self.config.file_channel_id:
            logger.error("FILE_CHANNEL_ID is not set; skipping upload for topic [%s]", tid)
            return

        topic_dir = self.config.download_dir / f"topic_{tid}_{int(time.time())}"
        uploaded_any = False

        async def _run_slot(slot_idx: int, slot: dict) -> bool:
            nonlocal uploaded_any
            slot_dir = topic_dir / f"slot_{slot_idx}"
            slot_lang = slot["lang_bucket"]
            slot_res = slot["resolution"]
            task_id = f"t_{tid}_s{slot_idx}"

            winning_cand = None
            dl_res = None

            try:
                async with self.board.download_sem:
                    first_c = slot["candidates"][0]
                    init_name = format_af_release_name(topic_title, fallback_langs=extract_languages_from_text(slot_lang))
                    self.board.register_task(
                        task_id,
                        title=f"{init_name} [{slot_res}]",
                        stage="Downloading...",
                        source=f"{slot_lang} · {slot_res}",
                        mode_tag="#RD » #Upload" if os.getenv("REAL_DEBRID_API") else "#Torrent » #Upload",
                    )

                    for cand in slot["candidates"]:
                        btih = cand.get("btih")
                        if btih and self.state.is_hash_done(btih):
                            logger.info("Skipping duplicate btih hash %s for [%s]", btih, tid)
                            continue

                        async def _dl_prog(payload: dict) -> None:
                            self.board.update_task(
                                task_id,
                                stage="Downloading...",
                                current=payload.get("current"),
                                total=payload.get("total"),
                                percent=payload.get("percent"),
                                speed_bps=payload.get("speed_bps"),
                                eta=payload.get("eta"),
                            )

                        dl_res = await download_magnet_or_torrent(
                            cand["url"],
                            output_dir=slot_dir,
                            max_file_mb=effective_max_mb,
                            progress_cb=_dl_prog,
                        )
                        if dl_res.success and dl_res.files:
                            winning_cand = cand
                            break
                        logger.warning("Slot [%s | %s] candidate failed: %s", slot_lang, slot_res, dl_res.error)

                if not winning_cand or not dl_res or not dl_res.success or not dl_res.files:
                    self.board.finish_task(task_id, uploaded=False)
                    return False

                async with self.board.upload_sem:
                    slot_uploaded = False
                    for file_path in dl_res.files:
                        fsize = file_path.stat().st_size if file_path.exists() else 0
                        needs_premium = fsize > 2000 * 1024 * 1024
                        if needs_premium and (not self.config.allow_2gb_plus_upload or not self.config.has_premium_uploader):
                            logger.warning("Skipping %s (>2000 MiB and 2GB+ upload OFF/no premium session)", file_path.name)
                            continue

                        up_client = self.board.pick_upload_client(needs_premium=needs_premium)
                        clean_name, caption = build_caption(
                            file_path=file_path,
                            topic_title=topic_title,
                            slot_res=slot_res,
                            source_label=winning_cand["source_label"],
                            lang_bucket=slot_lang,
                            heading=winning_cand["heading"],
                        )
                        ul_start = time.monotonic()
                        self.board.update_task(
                            task_id,
                            title=clean_name,
                            stage="Uploading...",
                            source="Telegram Premium" if needs_premium else "Telegram Bot",
                            mode_tag="#Telegram » #Channel",
                            current=0,
                            total=fsize,
                            percent=0.0,
                            speed_bps=0.0,
                            eta="",
                        )

                        async def _ul_prog(cur: int, tot: int) -> None:
                            elapsed = max(0.1, time.monotonic() - ul_start)
                            self.board.update_task(
                                task_id,
                                stage="Uploading...",
                                current=cur,
                                total=tot or fsize,
                                speed_bps=cur / elapsed,
                            )

                        is_video = file_path.suffix.lower() in VIDEO_EXTENSIONS
                        if is_video:
                            sent = await up_client.send_video(
                                chat_id=self.config.file_channel_id,
                                video=str(file_path),
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                                file_name=clean_name,
                                supports_streaming=True,
                                progress=_ul_prog,
                            )
                        else:
                            sent = await up_client.send_document(
                                chat_id=self.config.file_channel_id,
                                document=str(file_path),
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                                file_name=clean_name,
                                progress=_ul_prog,
                            )
                        if sent:
                            slot_uploaded = True
                            uploaded_any = True
                            self.state.mark_hash_done(winning_cand.get("btih"))
                            logger.info("Uploaded %s to %s (msg_id=%s)", clean_name, self.config.file_channel_id, sent.id)

                    self.board.finish_task(task_id, uploaded=slot_uploaded)
                    return slot_uploaded
            finally:
                if self.config.delete_after_upload and slot_dir.exists():
                    shutil.rmtree(slot_dir, ignore_errors=True)

        await asyncio.gather(*[_run_slot(i, s) for i, s in enumerate(slots, start=1)])
        if uploaded_any:
            self.board.completed_topics += 1
        self.state.mark_tid_done(tid)
        await self.state.save(self.app, self.config.log_channel_id)
        if self.config.delete_after_upload and topic_dir.exists():
            shutil.rmtree(topic_dir, ignore_errors=True)


def register_watcher_handlers(app: Client, watcher: TamilMVWatcherService) -> None:
    cfg = watcher.config

    @app.on_message(filters.command(["start", "help"]) & filters.private)
    async def cmd_start(client: Client, message: Message):
        text = (
            "<b>🧲 1TamilMV Recently Added Auto-Bot</b>\n\n"
            "<b>Commands:</b>\n"
            "• /status — Watcher, queue & 2GB+ status\n"
            "• /tasks — View live dashboard snapshot\n"
            "• /scan — Scan Recently Added right now\n"
            "• /add <code>topic_url</code> — Queue a 1TamilMV topic (Priority)\n"
            "• /2gb <code>on|off</code> — Toggle 2GB+ Premium upload mode\n"
            "• /pause / /resume — Pause or resume auto-processing"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command(["status"]))
    async def cmd_status(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        text = (
            "<b>🧲 1TamilMV Watcher Status</b>\n"
            f"• <b>Base URL:</b> <code>{html.escape(cfg.tamilmv_base_url)}</code>\n"
            f"• <b>State:</b> <code>{'PAUSED ⏸' if watcher.paused else 'RUNNING ▶️'}</code>\n"
            f"• <b>Workers (Topic/DL/UL):</b> <code>{cfg.topic_workers} / {cfg.download_workers} / {cfg.upload_workers}</code>\n"
            f"• <b>Upload Clients (Bot/Prem):</b> <code>{len(cfg.upload_clients) or 1} / {len(cfg.premium_clients)}</code>\n"
            f"• <b>2GB+ Upload:</b> <code>{'ON' if cfg.allow_2gb_plus_upload else 'OFF'}</code> (limit: <code>{cfg.effective_max_file_mb} MB</code>)\n"
            f"• <b>Max Quality:</b> <code>{html.escape(cfg.max_quality.upper())}</code>\n"
            f"• <b>Target Languages:</b> <code>{', '.join(cfg.target_languages) or 'ALL'}</code>\n"
            f"• <b>Processed Topics / Files:</b> <code>{len(watcher.state.processed_tids)} / {watcher.board.completed_uploads}</code>\n"
            f"• <b>Poll Interval:</b> <code>{cfg.poll_interval_seconds}s</code>"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command(["tasks", "statusboard"]))
    async def cmd_tasks(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        await message.reply_text(watcher.board.render_text(), parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("scan"))
    async def cmd_scan(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        msg = await message.reply_text("🔎 Scanning 1TamilMV Recently Added...")
        try:
            tot, added = await watcher.scan_once()
            await msg.edit_text(
                f"✅ Scan complete: found <code>{tot}</code> recent topics, queued <code>{added}</code> new.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            await msg.edit_text(f"❌ Scan error: <code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("add"))
    async def cmd_add(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or "http" not in parts[1]:
            await message.reply_text("Usage: <code>/add https://www.1tamilmv.fr/index.php?/topic/...</code>", parse_mode=ParseMode.HTML)
            return
        url = parts[1].strip()
        tid = extract_topic_id(url) or url
        # Allow manual re-queue even if seen before
        watcher.state._tid_set.discard(str(tid))
        queued = await watcher._enqueue_topic({"tid": tid, "title": url, "url": url, "section": "manual"}, is_priority=True)
        await message.reply_text(
            "✅ Added to Priority Queue!" if queued else "⏳ Already queued.",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command(["2gb", "bigfile"]))
    async def cmd_2gb(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) >= 2 and parts[1].strip():
            arg = parts[1].strip().lower()
            if arg in {"on", "true", "1", "yes", "enable"}:
                if not cfg.has_premium_uploader:
                    await message.reply_text(
                        "⚠️ <b>2GB+ Upload ON karne ke liye PREMIUM_SESSION_STRING ya SESSION_STRING zaroori hai!</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    return
                cfg.allow_2gb_plus_upload = True
            elif arg in {"off", "false", "0", "no", "disable"}:
                cfg.allow_2gb_plus_upload = False
        await message.reply_text(
            f"📦 <b>2GB+ Upload:</b> <code>{'ON' if cfg.allow_2gb_plus_upload else 'OFF'}</code> (limit: <code>{cfg.effective_max_file_mb} MB</code>)",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("pause"))
    async def cmd_pause(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        watcher.paused = True
        await message.reply_text("⏸ 1TamilMV Watcher paused.")

    @app.on_message(filters.command("resume"))
    async def cmd_resume(client: Client, message: Message):
        if not _is_admin(message, cfg):
            return
        watcher.paused = False
        await message.reply_text("▶️ 1TamilMV Watcher resumed.")
