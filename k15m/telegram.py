"""
Telegram bot: outbound alerts and inbound commands.

Outbound: sendMessage over the Bot API (no extra dependencies).
Inbound: long-polling getUpdates, restricted to the configured chat id(s).

Commands (owner only):
    /status                      show setups, filters and current numbers
    /toggle <asset> <setup|filter> <on|off>
    /set <asset> <setting> <value>
    /pause | /resume             pause/resume all alerts
    /alerts                      show the last alerts from the CSV journal
    /help
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

import aiohttp

log = logging.getLogger("k15m.telegram")

CommandHandler = Callable[[List[str], Dict[str, Any]], Awaitable[None]]


class TelegramClient:
    """Minimal Telegram Bot API client (outbound + inbound polling)."""

    def __init__(
        self,
        token: str,
        chat_ids: Set[int],
        parse_mode: str = "HTML",
        enabled: bool = True,
        session: Optional[aiohttp.ClientSession] = None,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        self.token = token
        self.chat_ids = chat_ids
        self.parse_mode = parse_mode
        self.enabled = enabled and bool(token)
        self.session = session
        self.api_base = api_base.rstrip("/")
        self._own_session = session is None
        self._offset: Optional[int] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._stopping = False
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------ session
    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._own_session = True
        return self.session

    async def close(self) -> None:
        await self.stop_polling()
        if self._own_session and self.session:
            await self.session.close()
            self.session = None

    # ------------------------------------------------------------- send
    async def send(self, text: str, chat_id: Optional[int] = None, retries: int = 3) -> bool:
        """
        Send a message to one chat (or to every allowed chat).

        Retries with backoff so a transient network blip does not lose an
        alert.  Returns True when at least one chat accepted the message.
        """
        if not self.enabled:
            log.info("[telegram:disabled] %s", text)
            return False
        targets = [chat_id] if chat_id else sorted(self.chat_ids)
        if not targets:
            log.warning("telegram: no allowed chat ids configured; message dropped")
            return False
        session = await self._ensure_session()
        url = f"{self.api_base}/bot{self.token}/sendMessage"
        delivered = False
        for target in targets:
            payload = {
                "chat_id": target,
                "text": text,
                "parse_mode": self.parse_mode,
                "disable_web_page_preview": True,
            }
            for attempt in range(retries):
                try:
                    async with session.post(
                        url, json=payload, timeout=aiohttp.ClientTimeout(total=10)
                    ) as resp:
                        body = await resp.json(content_type=None)
                    if body.get("ok"):
                        delivered = True
                        break
                    self.last_error = str(body.get("description"))
                    log.warning("telegram send failed: %s", self.last_error)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.last_error = str(exc)
                    log.warning("telegram send error: %s", exc)
                if attempt < retries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        return delivered

    # ------------------------------------------------------------ polling
    async def start_polling(self, handler: CommandHandler) -> None:
        if not self.enabled:
            log.warning("telegram disabled (no token); commands will not be received")
            return
        self._stopping = False
        self._poll_task = asyncio.create_task(self._poll_loop(handler), name="telegram-poll")

    async def stop_polling(self) -> None:
        self._stopping = True
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._poll_task = None

    async def _poll_loop(self, handler: CommandHandler) -> None:
        session = await self._ensure_session()
        url = f"{self.api_base}/bot{self.token}/getUpdates"
        delay = 2.0
        while not self._stopping:
            try:
                params: Dict[str, Any] = {"timeout": 25, "allowed_updates": json.dumps(["message"])}
                if self._offset is not None:
                    params["offset"] = self._offset
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=40)) as resp:
                    body = await resp.json(content_type=None)
                delay = 2.0
                if not body.get("ok"):
                    await asyncio.sleep(delay)
                    delay = min(delay * 1.5, 15.0)
                    continue
                for update in body.get("result", []) or []:
                    self._offset = int(update.get("update_id", 0)) + 1
                    await self._handle_update(update, handler)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("telegram poll error: %s", exc)
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 15.0)

    async def _handle_update(self, update: Dict[str, Any], handler: CommandHandler) -> None:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text.startswith("/"):
            return
        if chat_id not in self.chat_ids:
            # Never answer an unauthorised chat: that would confirm the bot
            # exists to anybody who finds it.
            log.warning("ignored telegram command from unauthorised chat %s", chat_id)
            return
        parts = text.split()
        command = parts[0].split("@")[0].lower()
        args = parts[1:]
        try:
            await handler(args, {"chat_id": chat_id, "text": text, "command": command})
        except Exception as exc:  # noqa: BLE001
            log.exception("telegram command handler failed")
            await self.send(f"⚠️ Command failed: {exc}", chat_id=chat_id)
