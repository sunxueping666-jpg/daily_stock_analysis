# -*- coding: utf-8 -*-
"""Telegram Bot API webhook adapter."""

import hmac
import logging
import re
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from bot.models import BotMessage, BotResponse, ChatType, WebhookResponse
from bot.platforms.base import BotPlatform

logger = logging.getLogger(__name__)

_COMMAND_WITH_BOT_SUFFIX = re.compile(r"^(/[A-Za-z0-9_]+)@[A-Za-z0-9_]+(?=\s|$)")


class TelegramPlatform(BotPlatform):
    """Receive Telegram updates and send command results through ``sendMessage``."""

    def __init__(self):
        from src.config import get_config

        config = get_config()
        self._bot_token = (getattr(config, "telegram_bot_token", None) or "").strip()
        self._allowed_chat_id = (
            getattr(config, "telegram_chat_id", None) or ""
        ).strip()
        self._webhook_secret = (
            getattr(config, "telegram_webhook_secret", None) or ""
        ).strip()
        self._message_thread_id = (
            getattr(config, "telegram_message_thread_id", None) or ""
        ).strip()
        self._config = config

    @property
    def platform_name(self) -> str:
        return "telegram"

    def verify_request(self, headers: Dict[str, str], body: bytes) -> bool:
        """Validate Telegram's configured webhook secret header."""
        del body
        if not self._webhook_secret:
            logger.error(
                "[Telegram] TELEGRAM_WEBHOOK_SECRET 未配置，拒绝 Webhook 请求"
            )
            return False

        normalized_headers = {key.lower(): value for key, value in headers.items()}
        supplied_secret = normalized_headers.get(
            "x-telegram-bot-api-secret-token", ""
        )
        if not supplied_secret:
            logger.warning("[Telegram] Webhook 请求缺少 secret token")
            return False

        return hmac.compare_digest(supplied_secret, self._webhook_secret)

    def parse_message(self, data: Dict[str, Any]) -> Optional[BotMessage]:
        """Convert a Telegram text update to the shared bot message model."""
        telegram_message = data.get("message") or data.get("edited_message")
        if not isinstance(telegram_message, dict):
            return None

        sender = telegram_message.get("from") or {}
        if sender.get("is_bot"):
            return None

        raw_content = telegram_message.get("text")
        if not isinstance(raw_content, str) or not raw_content.strip():
            return None

        chat = telegram_message.get("chat") or {}
        chat_id = str(chat.get("id", "")).strip()
        if not chat_id:
            return None

        if not self._allowed_chat_id:
            logger.error("[Telegram] TELEGRAM_CHAT_ID 未配置，拒绝处理消息")
            return None
        if not hmac.compare_digest(chat_id, self._allowed_chat_id):
            logger.warning("[Telegram] 忽略未授权 chat_id=%s", chat_id)
            return None

        chat_type_value = str(chat.get("type", "")).lower()
        if chat_type_value == "private":
            chat_type = ChatType.PRIVATE
        elif chat_type_value in {"group", "supergroup", "channel"}:
            chat_type = ChatType.GROUP
        else:
            chat_type = ChatType.UNKNOWN

        content = _COMMAND_WITH_BOT_SUFFIX.sub(r"\1", raw_content.strip())
        if content.lower() == "/start":
            content = "/help"

        first_name = str(sender.get("first_name", "")).strip()
        last_name = str(sender.get("last_name", "")).strip()
        user_name = " ".join(part for part in (first_name, last_name) if part)
        if not user_name:
            user_name = str(sender.get("username", "")).strip()

        try:
            timestamp = datetime.fromtimestamp(int(telegram_message.get("date", 0)))
        except (TypeError, ValueError, OSError):
            timestamp = datetime.now()

        message_thread_id = telegram_message.get("message_thread_id")

        return BotMessage(
            platform=self.platform_name,
            message_id=str(telegram_message.get("message_id", "")),
            user_id=str(sender.get("id", "")),
            user_name=user_name,
            chat_id=chat_id,
            chat_type=chat_type,
            content=content,
            raw_content=raw_content,
            mentioned="@" in raw_content.split(maxsplit=1)[0],
            timestamp=timestamp,
            raw_data={
                **data,
                "_message_thread_id": (
                    str(message_thread_id)
                    if message_thread_id is not None
                    else ""
                ),
            },
        )

    def handle_webhook(
        self,
        headers: Dict[str, str],
        body: bytes,
        data: Dict[str, Any],
    ) -> Tuple[Optional[BotMessage], Optional[WebhookResponse]]:
        """Acknowledge valid Telegram updates before command execution."""
        message, response = super().handle_webhook(headers, body, data)
        if response is not None:
            return message, response
        return message, WebhookResponse.success()

    def format_response(
        self,
        response: BotResponse,
        message: BotMessage,
    ) -> WebhookResponse:
        """Return Telegram's direct webhook reply format for sync callers."""
        if not response.text:
            return WebhookResponse.success()
        return WebhookResponse.success(
            {
                "method": "sendMessage",
                "chat_id": message.chat_id,
                "text": response.text,
            }
        )

    def send_followup(self, response: BotResponse, message: BotMessage) -> bool:
        """Send the deferred command result to the originating Telegram chat."""
        if not self._bot_token:
            logger.error("[Telegram] TELEGRAM_BOT_TOKEN 未配置，无法发送回复")
            return False

        from src.notification_sender.telegram_sender import TelegramSender

        thread_id = (
            message.raw_data.get("_message_thread_id")
            or self._message_thread_id
            or None
        )
        sender = TelegramSender(self._config)
        return sender.send_to_telegram(
            response.text,
            chat_id=message.chat_id,
            message_thread_id=thread_id,
        )
