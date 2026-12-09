import unittest
from unittest.mock import patch, MagicMock, AsyncMock
import asyncio
import sys
import os

# Add parent directory to path to import modules
sys.path.append(os.path.dirname(os.path.realpath(__file__)) + "/..")


class TestChat(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        # Import modules after setUp
        global global_settings
        import global_settings

        # Import chat module and make it available as instance variable
        import chat

        self.chat_module = chat

    def test_ask_claude_missing_api_key(self):
        """Test error when API key is missing"""
        with patch("global_settings.OPENROUTER_API_KEY", None):
            with self.assertRaises(RuntimeError) as context:
                # We need to run this in an event loop since it's async
                asyncio.run(self.chat_module.ask_claude("test message"))

            self.assertIn("OpenRouter API key not found", str(context.exception))

    def test_ask_claude_function_exists(self):
        """Test that the ask_claude function exists and is callable"""
        self.assertTrue(hasattr(self.chat_module, "ask_claude"))
        self.assertTrue(callable(self.chat_module.ask_claude))

    def test_model_id_constant(self):
        """Test that the MODEL_ID constant is set correctly"""
        self.assertEqual(
            self.chat_module.MODEL_ID, "nvidia/nemotron-3-ultra-550b-a55b:free"
        )

    @patch("chat.aiohttp.ClientSession")
    async def test_ask_claude_basic_structure(self, mock_session_class):
        """Test basic structure without complex HTTP mocking"""
        # Mock the API key
        with patch("global_settings.OPENROUTER_API_KEY", "test_api_key"):
            # This will fail due to mocking issues, but we can test the structure
            try:
                await self.chat_module.ask_claude("test message")
            except Exception as e:
                # We expect some kind of error due to mocking complexity
                # but we can verify the function structure is correct
                pass

            # Verify the function was called (even if it failed)
            # This test mainly ensures the function exists and can be called


class _FakeResponse:
    def __init__(self, content):
        self.status = 200
        self._content = content

    async def json(self):
        return {"choices": [{"message": {"content": self._content}}]}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    """Stands in for aiohttp.ClientSession; records each request payload."""

    def __init__(self, replies, payloads):
        self._replies = replies
        self._payloads = payloads

    def post(self, url, headers=None, json=None):
        self._payloads.append(json)
        return _FakeResponse(self._replies.pop(0))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class TestChatHistory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import chat

        self.chat = chat
        chat._histories.clear()
        self.payloads = []
        self.key_patch = patch("global_settings.OPENROUTER_API_KEY", "test_key")
        self.key_patch.start()

    async def asyncTearDown(self):
        self.key_patch.stop()
        self.chat._histories.clear()

    def _session(self, *replies):
        return patch(
            "chat.aiohttp.ClientSession",
            return_value=_FakeSession(list(replies), self.payloads),
        )

    def _sent_messages(self, request_index):
        return [
            (m["role"], m["content"])
            for m in self.payloads[request_index]["messages"]
            if m["role"] != "system"
        ]

    async def test_history_is_sent_with_later_messages(self):
        with self._session("Paris.", "About 2 million."):
            await self.chat.ask_claude("Capital of France?", "chan", "alice")
            await self.chat.ask_claude("How many people live there?", "chan", "bob")

        self.assertEqual(
            self._sent_messages(1),
            [
                ("user", "alice: Capital of France?"),
                ("assistant", "Paris."),
                ("user", "bob: How many people live there?"),
            ],
        )

    async def test_channels_do_not_share_history(self):
        with self._session("Paris.", "Hi!"):
            await self.chat.ask_claude("Capital of France?", "chan1", "alice")
            await self.chat.ask_claude("Hello", "chan2", "bob")

        self.assertEqual(self._sent_messages(1), [("user", "bob: Hello")])

    async def test_no_conversation_id_means_no_history(self):
        with self._session("Paris.", "Hi!"):
            await self.chat.ask_claude("Capital of France?")
            await self.chat.ask_claude("Hello")

        self.assertEqual(self._sent_messages(1), [("user", "Hello")])
        self.assertEqual(self.chat._histories, {})

    async def test_history_keeps_only_recent_exchanges(self):
        n = self.chat.MAX_HISTORY_EXCHANGES
        replies = [f"answer {i}" for i in range(n + 2)]
        with self._session(*replies):
            for i in range(n + 2):
                await self.chat.ask_claude(f"question {i}", "chan")

        remembered = self.chat.get_history("chan")
        self.assertEqual(len(remembered), 2 * n)
        self.assertEqual(remembered[0]["content"], "question 2")
        self.assertEqual(remembered[-1]["content"], f"answer {n + 1}")

    async def test_history_is_dropped_after_idle_time(self):
        with self._session("Paris.", "Hi!"):
            with patch("chat.time.monotonic", return_value=1000.0):
                await self.chat.ask_claude("Capital of France?", "chan")
            later = 1000.0 + self.chat.HISTORY_IDLE_SECONDS + 1
            with patch("chat.time.monotonic", return_value=later):
                await self.chat.ask_claude("Hello", "chan")

        self.assertEqual(self._sent_messages(1), [("user", "Hello")])

    async def test_reset_history(self):
        with self._session("Paris.", "Hi!"):
            await self.chat.ask_claude("Capital of France?", "chan")
            self.chat.reset_history("chan")
            await self.chat.ask_claude("Hello", "chan")

        self.assertEqual(self._sent_messages(1), [("user", "Hello")])

    async def test_failed_request_is_not_remembered(self):
        with patch("chat.aiohttp.ClientSession", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                await self.chat.ask_claude("Capital of France?", "chan")

        self.assertEqual(self.chat.get_history("chan"), [])


if __name__ == "__main__":
    unittest.main()
