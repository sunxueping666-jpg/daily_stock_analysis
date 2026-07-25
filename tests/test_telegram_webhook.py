# -*- coding: utf-8 -*-
"""Telegram webhook adapter and FastAPI route tests."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from bot.models import BotResponse, ChatType, WebhookResponse
from bot.platforms.telegram import TelegramPlatform


def _config(**overrides):
    values = {
        "telegram_bot_token": "test-token",
        "telegram_chat_id": "1066297063",
        "telegram_webhook_secret": "test_secret-123",
        "telegram_message_thread_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _update(text="/analyze 601229", chat_id=1066297063):
    return {
        "update_id": 100,
        "message": {
            "message_id": 10,
            "date": 1_700_000_000,
            "from": {
                "id": 1066297063,
                "is_bot": False,
                "first_name": "Test",
                "username": "tester",
            },
            "chat": {
                "id": chat_id,
                "type": "private",
            },
            "text": text,
        },
    }


class TestTelegramPlatform(unittest.TestCase):
    def _platform(self, **overrides):
        with patch("src.config.get_config", return_value=_config(**overrides)):
            return TelegramPlatform()

    def test_secret_header_is_required_and_case_insensitive(self):
        platform = self._platform()

        self.assertTrue(
            platform.verify_request(
                {"X-Telegram-Bot-Api-Secret-Token": "test_secret-123"},
                b"{}",
            )
        )
        self.assertFalse(platform.verify_request({}, b"{}"))
        self.assertFalse(
            platform.verify_request(
                {"x-telegram-bot-api-secret-token": "wrong"},
                b"{}",
            )
        )

    def test_missing_configured_secret_fails_closed(self):
        platform = self._platform(telegram_webhook_secret="")

        self.assertFalse(
            platform.verify_request(
                {"x-telegram-bot-api-secret-token": "anything"},
                b"{}",
            )
        )

    def test_parses_command_and_removes_bot_username_suffix(self):
        platform = self._platform()

        message = platform.parse_message(
            _update("/analyze@sunxueping_bot 601229")
        )

        self.assertIsNotNone(message)
        self.assertEqual(message.content, "/analyze 601229")
        self.assertEqual(message.chat_type, ChatType.PRIVATE)
        self.assertEqual(message.chat_id, "1066297063")

    def test_start_command_maps_to_help(self):
        platform = self._platform()

        message = platform.parse_message(_update("/start"))

        self.assertIsNotNone(message)
        self.assertEqual(message.content, "/help")

    def test_unauthorized_chat_is_ignored(self):
        platform = self._platform()

        self.assertIsNone(platform.parse_message(_update(chat_id=999)))

    def test_valid_update_returns_immediate_ack(self):
        platform = self._platform()
        data = _update()
        body = json.dumps(data).encode()

        message, response = platform.handle_webhook(
            {"x-telegram-bot-api-secret-token": "test_secret-123"},
            body,
            data,
        )

        self.assertIsNotNone(message)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, {})

    def test_followup_uses_originating_chat(self):
        platform = self._platform()
        message = platform.parse_message(_update())

        with patch(
            "src.notification_sender.telegram_sender.TelegramSender.send_to_telegram",
            return_value=True,
        ) as send:
            result = platform.send_followup(
                BotResponse.text_response("done"),
                message,
            )

        self.assertTrue(result)
        send.assert_called_once_with(
            "done",
            chat_id="1066297063",
            message_thread_id=None,
        )


class TestTelegramWebhookRoute(unittest.TestCase):
    def test_route_forwards_raw_request_to_async_handler(self):
        from api.app import create_app

        result = WebhookResponse.success({"ok": True})
        static_dir = MagicMock()
        static_dir.exists.return_value = False

        with patch(
            "bot.handler.handle_webhook_async",
            new=AsyncMock(return_value=result),
        ) as handler:
            client = TestClient(create_app(static_dir=static_dir))
            response = client.post(
                "/bot/telegram",
                content=b'{"update_id":1}',
                headers={
                    "content-type": "application/json",
                    "x-telegram-bot-api-secret-token": "secret",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        handler.assert_awaited_once()
        args = handler.await_args.args
        self.assertEqual(args[0], "telegram")
        self.assertEqual(args[2], b'{"update_id":1}')


if __name__ == "__main__":
    unittest.main()
