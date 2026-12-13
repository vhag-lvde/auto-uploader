"""
WZML-X / LOG CHANNEL Style Multi-Task Status Dashboard & Client Router
=====================================================================
Tracks priority (new) & backfill queues, active downloading/uploading tasks,
round-robin multi-client uploads, and live CPU/RAM/Disk/Speed stats.
"""

import asyncio
from dataclasses import dataclass, field
import html
import logging
import os
from pathlib import Path
import shutil
import time

from cbgram import Client
from cbgram.enums import ParseMode

from config import WatcherConfig

logger = logging.getLogger("tamilmv.status")


def format_bytes(num_bytes: float) -> str:
    size = float(max(0.0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024.0
    return f"{int(num_bytes)}B"


def _format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m}m{s}s"
    if m > 0:
        return f"{m}m{s}s"
    return f"{s}s"


def _render_circle_bar(percent: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    exact = (pct / 100.0) * width
    full = int(exact)
    frac = exact - full
    if full >= width:
        return "⬤" * width
    partial = "◔" if frac >= 0.25 else "○"
    empty = max(0, width - full - 1)
    return "⬤" * full + partial + "○" * empty


class _SysMetrics:
    def __init__(self, target_dir: Path, start_ts: float):
        self.target_dir = target_dir
        self.start_ts = start_ts
        self._prev_cpu: tuple[int, int] | None = None

    def _cpu_pct(self) -> float | None:
        stat = Path("/proc/stat")
        if stat.exists():
            try:
                first = stat.read_text().splitlines()[0].split()
                if first and first[0] == "cpu":
                    vals = [int(x) for x in first[1:]]
                    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                    tot = sum(vals)
                    if self._prev_cpu is not None:
                        pi, pt = self._prev_cpu
                        dt, di = tot - pt, idle - pi
                        self._prev_cpu = (idle, tot)
                        if dt > 0:
                            return max(0.0, min(100.0, (1.0 - (di / dt)) * 100.0))
                    self._prev_cpu = (idle, tot)
            except Exception:
                pass
        if hasattr(os, "getloadavg"):
            try:
                return max(0.0, min(100.0, (os.getloadavg()[0] / (os.cpu_count() or 1)) * 100.0))
            except Exception:
                pass
        return None

    def _ram_pct(self) -> float | None:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            try:
                kv: dict[str, int] = {}
                for line in meminfo.read_text().splitlines():
                    p = line.split()
                    if len(p) >= 2 and p[1].isdigit():
                        kv[p[0].rstrip(":")] = int(p[1])
                tot = kv.get("MemTotal") or 0
                avail = kv.get("MemAvailable") or ((kv.get("MemFree") or 0) + (kv.get("Buffers") or 0) + (kv.get("Cached") or 0))
                if tot > 0:
                    return max(0.0, min(100.0, ((tot - avail) / tot) * 100.0))
            except Exception:
                pass
        return None

    def snapshot(self) -> dict:
        free_b = 0
        try:
            d = self.target_dir if self.target_dir.exists() else Path(".")
            free_b = shutil.disk_usage(d).free
        except Exception:
            pass
        return {
            "cpu_pct": self._cpu_pct(),
            "ram_pct": self._ram_pct(),
            "free_bytes": free_b,
            "uptime_s": time.monotonic() - self.start_ts,
        }


@dataclass
class ActiveTask:
    task_id: str
    title: str
    stage: str = "Downloading..."
    source: str = "1TamilMV"
    mode_tag: str = "#1TamilMV » #Upload"
    percent: float = 0.0
    processed_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta: str = ""
    started_at: float = field(default_factory=time.monotonic)


class WatcherStatusBoard:
    def __init__(self, main_client: Client, config: WatcherConfig):
        self.main_client = main_client
        self.config = config
        self.download_sem = asyncio.Semaphore(config.download_workers)
        self.upload_sem = asyncio.Semaphore(config.upload_workers)

        self.start_ts = time.monotonic()
        self.metrics = _SysMetrics(config.download_dir, self.start_ts)

        self.priority_queue_titles: dict[str, str] = {}
        self.backfill_queue_titles: dict[str, str] = {}
        self.active_tasks: dict[str, ActiveTask] = {}
        self.completed_uploads: int = 0
        self.completed_topics: int = 0

        self._bot_rr = 0
        self._prem_rr = 0
        self._lock = asyncio.Lock()
        self._status_chat_id = config.log_channel_id or config.file_channel_id
        self._status_msg = None
        self._last_text = ""
        self._last_edit_ts = 0.0
        self._min_interval = 4.5
        self._wake_event = asyncio.Event()
        self._refresher_task: asyncio.Task | None = None

    def pick_upload_client(self, needs_premium: bool = False) -> Client:
        if needs_premium:
            pool = [c for c in (self.config.premium_clients or []) if c is not None]
            if not pool and self.config.premium_client is not None:
                pool = [self.config.premium_client]  # type: ignore[list-item]
            if pool:
                chosen = pool[self._prem_rr % len(pool)]
                self._prem_rr += 1
                return chosen  # type: ignore[return-value]
            return self.main_client

        pool = [c for c in (self.config.upload_clients or []) if c is not None]
        if not pool:
            return self.main_client
        chosen = pool[self._bot_rr % len(pool)]
        self._bot_rr += 1
        return chosen  # type: ignore[return-value]

    def _wake(self) -> None:
        self._wake_event.set()
        if (self._refresher_task is None or self._refresher_task.done()) and self._status_chat_id:
            try:
                self._refresher_task = asyncio.get_running_loop().create_task(self._refresh_loop())
            except RuntimeError:
                pass

    def mark_queued(self, tid: str, title: str, is_priority: bool) -> None:
        if is_priority:
            self.backfill_queue_titles.pop(tid, None)
            self.priority_queue_titles[tid] = title
        else:
            if tid not in self.priority_queue_titles:
                self.backfill_queue_titles[tid] = title
        self._wake()

    def mark_dequeued(self, tid: str) -> None:
        self.priority_queue_titles.pop(tid, None)
        self.backfill_queue_titles.pop(tid, None)
        self._wake()

    def register_task(self, task_id: str, title: str, stage: str = "Downloading...", source: str = "1TamilMV", mode_tag: str = "#1TamilMV » #Upload") -> None:
        self.active_tasks[task_id] = ActiveTask(task_id=task_id, title=title, stage=stage, source=source, mode_tag=mode_tag)
        self._wake()

    def update_task(
        self,
        task_id: str,
        stage: str | None = None,
        title: str | None = None,
        source: str | None = None,
        mode_tag: str | None = None,
        current: int | None = None,
        total: int | None = None,
        percent: float | None = None,
        speed_bps: float | None = None,
        eta: str | int | float | None = None,
    ) -> None:
        t = self.active_tasks.get(task_id)
        if not t:
            return
        if stage is not None:
            t.stage = stage
        if title is not None:
            t.title = title
        if source is not None:
            t.source = source
        if mode_tag is not None:
            t.mode_tag = mode_tag
        if current is not None:
            t.processed_bytes = max(0, int(current))
        if total is not None:
            t.total_bytes = max(0, int(total))
        if percent is not None:
            t.percent = float(percent)
        elif t.total_bytes > 0:
            t.percent = (t.processed_bytes * 100.0) / t.total_bytes
        if speed_bps is not None:
            t.speed_bps = max(0.0, float(speed_bps))
        if eta is not None and str(eta).strip() != "":
            t.eta = _format_duration(float(eta)) if isinstance(eta, (int, float)) else str(eta).strip()
        elif t.speed_bps > 0 and t.total_bytes > t.processed_bytes:
            t.eta = _format_duration((t.total_bytes - t.processed_bytes) / t.speed_bps)
        self._wake()

    def finish_task(self, task_id: str, uploaded: bool = True) -> None:
        if self.active_tasks.pop(task_id, None) is not None and uploaded:
            self.completed_uploads += 1
        self._wake()

    def render_text(self) -> str:
        tasks = list(self.active_tasks.values())
        snap = self.metrics.snapshot()
        blocks: list[str] = []

        dl_speed = sum(t.speed_bps for t in tasks if "download" in t.stage.lower())
        ul_speed = sum(t.speed_bps for t in tasks if "upload" in t.stage.lower())

        for idx, t in enumerate(tasks[:8], start=1):
            bar = _render_circle_bar(t.percent)
            elapsed = _format_duration(time.monotonic() - t.started_at)
            icon = "⬆️" if "upload" in t.stage.lower() else "💡"
            proc_txt = format_bytes(t.processed_bytes)
            tot_txt = format_bytes(t.total_bytes) if t.total_bytes else "--"
            spd_txt = f"{format_bytes(t.speed_bps)}/s" if t.speed_bps else "0B/s"
            eta_txt = html.escape(t.eta or "--")

            blocks.append(
                f"<b>{idx}. {html.escape(t.title[:95])}</b>\n"
                f"╭{icon} <b>{html.escape(t.stage)}</b> | <code>{html.escape(t.source)}</code>\n"
                f"├ [{bar}] » <b>{t.percent:.2f}%</b>\n"
                f"├ Processed: <code>{proc_txt}</code> / <code>{tot_txt}</code>\n"
                f"├ Speed: <code>{spd_txt}</code> | ETA: <code>{eta_txt}</code>\n"
                f"├ Elapsed: <code>{elapsed}</code>\n"
                f"╰ Mode: <code>{html.escape(t.mode_tag)}</code>"
            )

        if len(tasks) > 8:
            blocks.append(f"<i>... +{len(tasks) - 8} more active task(s)</i>")

        if self.priority_queue_titles:
            p_names = ", ".join(f"<code>{html.escape(v[:28])}</code>" for v in list(self.priority_queue_titles.values())[:4])
            blocks.append(f"🆕 <b>Priority New ({len(self.priority_queue_titles)}):</b> {p_names}")
        if self.backfill_queue_titles:
            b_names = ", ".join(f"<code>{html.escape(v[:28])}</code>" for v in list(self.backfill_queue_titles.values())[:4])
            blocks.append(f"📦 <b>Recent Backfill ({len(self.backfill_queue_titles)}):</b> {b_names}")

        if not blocks:
            blocks.append("✅ <b>Idle</b> — Watching 1TamilMV Recently Added...")

        cpu_str = f"{snap['cpu_pct']:.1f}%" if snap["cpu_pct"] is not None else "N/A"
        ram_str = f"{snap['ram_pct']:.1f}%" if snap["ram_pct"] is not None else "N/A"
        footer = (
            "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n"
            f"<b>Tasks:</b> <code>{len(tasks)}</code> | "
            f"<b>NewQ:</b> <code>{len(self.priority_queue_titles)}</code> | "
            f"<b>BackfillQ:</b> <code>{len(self.backfill_queue_titles)}</code> | "
            f"<b>Files:</b> <code>{self.completed_uploads}</code>\n"
            f"<b>Cpu:</b> <code>{cpu_str}</code> | <b>Free:</b> <code>{format_bytes(snap['free_bytes'])}</code>\n"
            f"<b>Ram:</b> <code>{ram_str}</code> | <b>Uptime:</b> <code>{_format_duration(snap['uptime_s'])}</code>\n"
            f"<b>DL:</b> <code>{format_bytes(dl_speed)}/s</code> | <b>UL:</b> <code>{format_bytes(ul_speed)}/s</code>"
        )
        blocks.append(footer)
        return "\n".join(blocks)[:4090]

    async def _push_update(self, force: bool = False) -> None:
        if not self._status_chat_id:
            return
        if not force and (time.monotonic() - self._last_edit_ts) < self._min_interval:
            return
        has_work = bool(self.active_tasks or self.priority_queue_titles or self.backfill_queue_titles)

        async with self._lock:
            if not has_work and self._status_chat_id != self.config.log_channel_id:
                if self._status_msg is not None:
                    try:
                        await self._status_msg.delete()
                    except Exception:
                        pass
                    self._status_msg = None
                    self._last_text = ""
                return

            txt = self.render_text()
            if txt == self._last_text and self._status_msg is not None:
                return

            try:
                if self._status_msg is None:
                    self._status_msg = await self.main_client.send_message(
                        chat_id=self._status_chat_id,
                        text=txt,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await self._status_msg.edit_text(text=txt, parse_mode=ParseMode.HTML)
                self._last_text = txt
                self._last_edit_ts = time.monotonic()
            except Exception as exc:
                if "message_id_invalid" in str(exc).lower() or "not found" in str(exc).lower():
                    self._status_msg = None

    async def _refresh_loop(self) -> None:
        while True:
            self._wake_event.clear()
            await self._push_update(force=True)
            while self.active_tasks or self.priority_queue_titles or self.backfill_queue_titles:
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=self._min_interval)
                except asyncio.TimeoutError:
                    pass
                self._wake_event.clear()
                await self._push_update(force=False)
                await asyncio.sleep(self._min_interval)
            await self._push_update(force=True)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                if not (self.active_tasks or self.priority_queue_titles or self.backfill_queue_titles):
                    break
