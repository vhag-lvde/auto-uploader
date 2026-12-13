"""
Redeploy-Safe State Store (Local JSON + Telegram Pinned Message Backup)
======================================================================
Remembers processed 1TamilMV topic IDs (`tids`) and magnet `btih` hashes so
restarts / redeploys on Koyeb/Render/Heroku never re-download the same releases.
"""

import asyncio
import json
import logging
from pathlib import Path
import re

from cbgram import Client
from cbgram.enums import ParseMode

logger = logging.getLogger("tamilmv.state")

STATE_MARKER = "#TAMILMV_STATE_V1"


class PersistentStateStore:
    def __init__(self, state_file: Path, max_entries: int = 1000):
        self.state_file = state_file
        self.max_entries = max_entries
        self.processed_tids: list[str] = []
        self.processed_hashes: list[str] = []
        self._tid_set: set[str] = set()
        self._hash_set: set[str] = set()
        self._lock = asyncio.Lock()
        self._tg_msg_id: int | None = None

    def is_tid_done(self, tid: str | None) -> bool:
        return bool(tid and str(tid) in self._tid_set)

    def is_hash_done(self, btih: str | None) -> bool:
        return bool(btih and str(btih).lower() in self._hash_set)

    def _merge_payload(self, data: dict) -> None:
        for tid in data.get("tids") or []:
            s = str(tid).strip()
            if s and s not in self._tid_set:
                self._tid_set.add(s)
                self.processed_tids.append(s)
        for h in data.get("hashes") or []:
            s = str(h).strip().lower()
            if s and s not in self._hash_set:
                self._hash_set.add(s)
                self.processed_hashes.append(s)

        if len(self.processed_tids) > self.max_entries:
            self.processed_tids = self.processed_tids[-self.max_entries :]
            self._tid_set = set(self.processed_tids)
        if len(self.processed_hashes) > self.max_entries * 3:
            self.processed_hashes = self.processed_hashes[-(self.max_entries * 3) :]
            self._hash_set = set(self.processed_hashes)

    async def load(self, client: Client | None = None, log_chat_id: int | str | None = None) -> None:
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._merge_payload(data)
            except Exception as exc:
                logger.warning("Could not parse local state file: %s", exc)

        if client and log_chat_id:
            try:
                chat = await client.get_chat(log_chat_id)
                pinned = getattr(chat, "pinned_message", None)
                if pinned:
                    txt = pinned.text or pinned.caption or ""
                    if STATE_MARKER in txt:
                        m = re.search(r"\{.*\}", txt, re.DOTALL)
                        if m:
                            self._merge_payload(json.loads(m.group(0)))
                            self._tg_msg_id = pinned.id
                            logger.info(
                                "Restored %d processed topics & %d hashes from pinned LOG_CHANNEL_ID message.",
                                len(self.processed_tids),
                                len(self.processed_hashes),
                            )
            except Exception as exc:
                logger.debug("Could not restore state from Telegram pinned message: %s", exc)

    def mark_hash_done(self, btih: str | None) -> None:
        if not btih:
            return
        h = str(btih).strip().lower()
        if h not in self._hash_set:
            self._hash_set.add(h)
            self.processed_hashes.append(h)

    def mark_tid_done(self, tid: str | None) -> None:
        if not tid:
            return
        s = str(tid).strip()
        if s not in self._tid_set:
            self._tid_set.add(s)
            self.processed_tids.append(s)
        if len(self.processed_tids) > self.max_entries:
            self.processed_tids = self.processed_tids[-self.max_entries :]
            self._tid_set = set(self.processed_tids)

    async def save(self, client: Client | None = None, log_chat_id: int | str | None = None) -> None:
        async with self._lock:
            payload = {
                "tids": self.processed_tids[-400:],
                "hashes": self.processed_hashes[-600:],
            }
            try:
                self.state_file.parent.mkdir(parents=True, exist_ok=True)
                self.state_file.write_text(json.dumps(payload), encoding="utf-8")
            except Exception as exc:
                logger.warning("Failed writing local state file: %s", exc)

            if client and log_chat_id:
                compact_tids = self.processed_tids[-120:]
                compact_hashes = self.processed_hashes[-120:]
                tg_json = json.dumps({"tids": compact_tids, "hashes": compact_hashes}, separators=(",", ":"))
                msg_text = f"<b>{STATE_MARKER}</b>\n<code>{tg_json}</code>"[:4090]
                try:
                    if self._tg_msg_id:
                        await client.edit_message_text(
                            chat_id=log_chat_id,
                            message_id=self._tg_msg_id,
                            text=msg_text,
                            parse_mode=ParseMode.HTML,
                        )
                    else:
                        sent = await client.send_message(
                            chat_id=log_chat_id,
                            text=msg_text,
                            parse_mode=ParseMode.HTML,
                            disable_notification=True,
                        )
                        self._tg_msg_id = sent.id
                        try:
                            await client.pin_chat_message(
                                chat_id=log_chat_id,
                                message_id=sent.id,
                                disable_notification=True,
                            )
                        except Exception:
                            pass
                except Exception as exc:
                    logger.debug("Could not sync pinned state message: %s", exc)
