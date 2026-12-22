import unittest
from unittest.mock import MagicMock, patch, AsyncMock
import sys
import os
from datetime import datetime, timedelta, timezone
import asyncio

# Add parent directory to path so we can import modules
sys.path.append(os.path.dirname(os.path.realpath(__file__)) + "/../..")

import asyncprawcore as prawcore

from reddit_bridge import RedditBridge, StreamBackoff, multiflair_request_keys
import global_settings


def _ago(minutes: float) -> str:
    """A modmail-style ISO timestamp from `minutes` ago."""
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


class TestRedditBridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Clear error log queue before each test
        global_settings.error_log_queue.clear()

        # Mock global settings
        self.mock_settings = patch("global_settings.rleb_log_info").start()
        self.mock_warning = patch("global_settings.rleb_log_warning").start()
        self.mock_error = patch("global_settings.rleb_log_error").start()

        # Mock the Data singleton used in handle_flair_request
        self.mock_data_instance = MagicMock()
        self.mock_singleton = patch(
            "data_bridge.Data.singleton", return_value=self.mock_data_instance
        ).start()

        # Mock asyncpraw.Reddit
        self.mock_reddit_cls = patch("reddit_bridge.asyncpraw.Reddit").start()
        self.mock_reddit = self.mock_reddit_cls.return_value

        # Create instance of RedditBridge
        self.bridge = RedditBridge(
            "client_id", "secret", "agent", "user", "pass", "test_sub"
        )

        # Mock the subreddit object that gets created in start()
        self.mock_subreddit = AsyncMock()
        self.bridge.subreddit = self.mock_subreddit

        # Setup mock streams on the bridge instance directly for testing
        self.bridge.submission_stream = AsyncMock()
        self.bridge.comment_stream = AsyncMock()
        self.bridge.inbox_stream = AsyncMock()
        self.bridge.modmail_stream = AsyncMock()
        self.bridge.mod_log = AsyncMock()

        # Reset lists
        self.bridge.comments = []
        self.bridge.submissions = []
        self.bridge.mod_logs = []
        self.bridge.conversations = []
        self.bridge.moderators = []

    async def asyncTearDown(self):
        patch.stopall()

    async def test_start(self):
        """Test that start() initializes the subreddit and streams."""
        # Mock the reddit.subreddit coroutine
        self.mock_reddit.subreddit = AsyncMock(return_value=self.mock_subreddit)

        # Mock the stream generators to just be empty async iterators so start() doesn't hang if it iterates
        self.mock_subreddit.stream.submissions = MagicMock()
        self.mock_subreddit.stream.comments = MagicMock()
        self.mock_reddit.inbox.stream = MagicMock()
        self.mock_subreddit.mod.stream.modmail_conversations = MagicMock()
        self.mock_subreddit.mod.stream.log = MagicMock()

        # Mock get_moderators since it's called in start
        self.bridge.get_moderators = AsyncMock()

        # We need to prevent the event loop from actually scheduling the infinite tasks
        with patch("asyncio.get_event_loop") as mock_loop:
            await self.bridge.start()

            self.mock_reddit.subreddit.assert_called_with("test_sub")
            self.mock_subreddit.load.assert_called_once()

            # Verify create_task was called for the 5 loops
            self.assertEqual(mock_loop.return_value.create_task.call_count, 5)

    async def test_stream_new_submissions(self):
        """Test appending new submissions to the list."""
        mock_sub = MagicMock()
        mock_sub.title = "Test Submission"
        mock_sub.author.name = "Test User"
        mock_sub.created_utc = datetime.now().timestamp()

        # Setup the stream to yield one submission.
        async def mock_stream_gen():
            yield mock_sub

        self.bridge.submission_stream = mock_stream_gen()

        # The method is an infinite loop, run it as a task.
        task = asyncio.create_task(self.bridge.stream_new_submissions())

        # Let the task run long enough to process the one item.
        await asyncio.sleep(0.1)

        # The task should have processed the submission and be stuck in a busy loop
        # because the async generator is exhausted.
        self.assertEqual(len(self.bridge.submissions), 1)
        self.assertEqual(self.bridge.submissions[0].title, "Test Submission")

        # Cancel the task to prevent the test from hanging.
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass  # Expected

    async def test_stream_verified_comments(self):
        """Test filtering of verified comments."""
        global_settings.verified_needle = "verified"

        # Comment 1: Verified
        comment_verified = MagicMock()
        comment_verified.author = "verified_user"
        comment_verified.created_utc = datetime.now().timestamp()

        # Comment 2: Not Verified
        comment_normie = MagicMock()
        comment_normie.author = "normie_user"
        comment_normie.created_utc = datetime.now().timestamp()

        # Mock the flair call
        async def mock_flair_gen(author):
            if author == "verified_user":
                yield {"flair_text": "verified pro"}
            else:
                yield {"flair_text": "random fan"}

        self.bridge.subreddit.flair = mock_flair_gen  # type: ignore

        async def mock_stream_gen():
            yield comment_verified
            yield comment_normie
            yield None

        self.bridge.comment_stream = mock_stream_gen()

        task = asyncio.create_task(self.bridge.stream_verified_comments())

        await asyncio.sleep(0.1)

        self.assertEqual(len(self.bridge.comments), 1)
        self.assertEqual(self.bridge.comments[0].author, "verified_user")

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass  # Expected

    async def test_process_inbox_flair_request(self):
        """Test processing a flair request from inbox."""
        mock_message = MagicMock()
        mock_message.subject = (
            "Flair Request"  # Matches a key in multiflair_request_keys
        )
        mock_message.body = ":NRG: :G2:"
        mock_message.author = "fan_boy"
        mock_message.reply = AsyncMock()

        async def mock_stream_gen():
            yield mock_message
            yield None

        self.bridge.inbox_stream = mock_stream_gen()
        self.bridge.handle_flair_request = AsyncMock(
            return_value={"Succeeded": True, "Message": "Done"}
        )

        task = asyncio.create_task(self.bridge.process_inbox())

        await asyncio.sleep(0.1)

        # Should verify handle_flair_request was called
        self.bridge.handle_flair_request.assert_called_once_with(
            mock_message.author, mock_message.body
        )

        # The result is sent back to the user
        mock_message.reply.assert_awaited_once_with("Done")

        # Verify message marked as read
        self.bridge.reddit.inbox.mark_read.assert_called_once()  # type: ignore

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass  # Expected

    async def _run_inbox_with(self, subject, body, handler_result):
        """Run process_inbox over one DM and return (message, handler mock)."""
        mock_message = MagicMock()
        mock_message.subject = subject
        mock_message.body = body
        mock_message.author = "fan_boy"
        mock_message.reply = AsyncMock()
        self.bridge.reddit.inbox.mark_read = AsyncMock()

        async def mock_stream_gen():
            yield mock_message
            yield None

        self.bridge.inbox_stream = mock_stream_gen()
        self.bridge.handle_flair_request = AsyncMock(return_value=handler_result)

        task = asyncio.create_task(self.bridge.process_inbox())
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return mock_message, self.bridge.handle_flair_request

    async def test_process_inbox_sends_error_back(self):
        """A rejected DM request tells the user why."""
        message, handler = await self._run_inbox_with(
            "flair", ":Typo:", {"Succeeded": False, "Message": "not allowed"}
        )
        handler.assert_awaited_once()
        message.reply.assert_awaited_once_with("not allowed")

    async def test_process_inbox_reddit_error_asks_user_to_retry(self):
        message, _ = await self._run_inbox_with(
            "flair", ":NRG:", {"Succeeded": False, "Message": "Reddit Error"}
        )
        (reply,), _ = message.reply.await_args
        self.assertNotEqual(reply, "Reddit Error")
        self.assertIn("try again", reply)

    async def test_process_inbox_reply_with_flairs_is_processed(self):
        """A corrected request sent as a reply in the DM thread is handled."""
        message, handler = await self._run_inbox_with(
            "re: Flair", ":NRG:", {"Succeeded": True, "Message": "Done"}
        )
        handler.assert_awaited_once_with("fan_boy", ":NRG:")
        message.reply.assert_awaited_once_with("Done")

    async def test_process_inbox_reply_without_flairs_is_ignored(self):
        message, handler = await self._run_inbox_with(
            "re: flair", "thanks!", {"Succeeded": True, "Message": "Done"}
        )
        handler.assert_not_awaited()
        message.reply.assert_not_awaited()
        self.bridge.reddit.inbox.mark_read.assert_awaited_once()

    async def test_process_inbox_failed_reply_is_not_a_crash(self):
        """If the user can't be messaged back, the message is still marked read."""
        mock_message = MagicMock()
        mock_message.subject = "flair"
        mock_message.body = ":NRG:"
        mock_message.author = "fan_boy"
        mock_message.reply = AsyncMock(side_effect=RuntimeError("NOT_WHITELISTED_BY_USER"))
        self.bridge.reddit.inbox.mark_read = AsyncMock()

        async def mock_stream_gen():
            yield mock_message
            yield None

        stream = mock_stream_gen()
        self.bridge.inbox_stream = stream
        self.bridge.handle_flair_request = AsyncMock(
            return_value={"Succeeded": True, "Message": "Done"}
        )
        crashes_before = global_settings.thread_crashes["asyncio"]

        task = asyncio.create_task(self.bridge.process_inbox())
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        self.bridge.reddit.inbox.mark_read.assert_awaited_once_with([mock_message])
        self.assertEqual(global_settings.thread_crashes["asyncio"], crashes_before)
        self.mock_error.assert_not_called()
        # The stream wasn't rebuilt by the loop's crash handler.
        self.assertIs(self.bridge.inbox_stream, stream)

    async def test_process_inbox_non_flair_dm_is_ignored(self):
        message, handler = await self._run_inbox_with(
            "hello", ":NRG:", {"Succeeded": True, "Message": "Done"}
        )
        handler.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_stream_modmail_flair_request(self):
        """Test modmail stream handling a flair request."""
        mock_convo = MagicMock()
        mock_convo.subject = "Triflair Request"
        mock_convo.id = "123"
        mock_convo.messages = [MagicMock(body_markdown="body", author="user")]
        mock_convo.authors = ["user"]
        mock_convo.load = AsyncMock()
        mock_convo.reply = AsyncMock()
        mock_convo.archive = AsyncMock()

        async def mock_stream_gen():
            yield mock_convo
            yield None

        # Mock the subreddit.modmail.conversations method since that's what stream_modmail uses
        self.bridge.subreddit.modmail.conversations = MagicMock(return_value=mock_stream_gen())
        self.bridge.handle_flair_request = AsyncMock(
            return_value={"Succeeded": True, "Message": "Done"}
        )

        task = asyncio.create_task(self.bridge.stream_modmail())

        await asyncio.sleep(0.1)

        self.bridge.handle_flair_request.assert_called_once()
        mock_convo.reply.assert_called_with("Done")
        mock_convo.archive.assert_called()

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass  # Expected

    def _flair_convo(self, messages, state_times=None):
        """Build a mock flair-request conversation from (author, body) pairs."""
        convo = MagicMock()
        convo.subject = "Triflair"
        convo.id = "abc"
        convo.authors = ["user"]
        convo.messages = [MagicMock(author=a, body_markdown=b) for a, b in messages]
        convo.load = AsyncMock()
        convo.reply = AsyncMock()
        convo.archive = AsyncMock()
        convo.unarchive = AsyncMock()
        convo.read = AsyncMock()
        user_update, mod_update = state_times or (None, None)
        convo.last_user_update = user_update
        convo.last_mod_update = mod_update
        return convo

    async def test_flair_follow_up_with_flairs_is_processed(self):
        """A corrected request sent after the bot's error reply gets processed."""
        convo = self._flair_convo(
            [("user", ":typo:"), ("RLMatchThreads", "not allowed"), ("user", ":NRG:")]
        )
        self.bridge.handle_flair_request = AsyncMock(
            return_value={"Succeeded": True, "Message": "Done"}
        )

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "handled")
        self.bridge.handle_flair_request.assert_awaited_once_with("user", ":NRG:")
        convo.reply.assert_awaited_once_with("Done")
        convo.archive.assert_awaited_once()

    async def test_flair_follow_up_without_flairs_is_left_for_mods(self):
        """A follow-up with no flairs (e.g. a question) isn't auto-answered."""
        convo = self._flair_convo(
            [("user", ":NRG:"), ("RLMatchThreads", "Done"), ("user", "why only 3?")]
        )
        self.bridge.handle_flair_request = AsyncMock()

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "for_mods")
        self.bridge.handle_flair_request.assert_not_awaited()
        convo.reply.assert_not_awaited()
        convo.archive.assert_not_awaited()

    async def test_flair_conversation_bot_spoke_last_is_skipped(self):
        convo = self._flair_convo([("user", ":NRG:"), ("RLMatchThreads", "Done")])
        self.bridge.handle_flair_request = AsyncMock()

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "handled")
        self.bridge.handle_flair_request.assert_not_awaited()
        convo.archive.assert_awaited_once()

    async def test_flair_conversation_human_mod_spoke_last_is_left_alone(self):
        convo = self._flair_convo([("user", ":NRG:"), ("some_mod", "hold on")])
        self.bridge.handle_flair_request = AsyncMock()

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "for_mods")
        self.bridge.handle_flair_request.assert_not_awaited()
        convo.reply.assert_not_awaited()
        convo.archive.assert_not_awaited()

    async def test_flair_conversation_handled_by_human_mod_is_left_alone(self):
        """The bot never replied, a mod answered by hand, and the user replied."""
        convo = self._flair_convo(
            [
                ("user", "can I have custom text?"),
                ("some_mod", "no custom text allowed"),
                ("user", "ok"),
            ]
        )
        self.bridge.handle_flair_request = AsyncMock()

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "for_mods")
        self.bridge.handle_flair_request.assert_not_awaited()
        convo.reply.assert_not_awaited()
        convo.archive.assert_not_awaited()

    async def test_flair_conversation_mod_joined_after_bot_is_left_alone(self):
        """Once a mod steps in, even a valid request is left to them."""
        convo = self._flair_convo(
            [
                ("user", ":typo:"),
                ("RLMatchThreads", "not allowed"),
                ("some_mod", "copy it from the wiki"),
                ("user", ":NRG:"),
            ]
        )
        self.bridge.handle_flair_request = AsyncMock()

        status = await self.bridge.process_flair_conversation(convo)

        self.assertEqual(status, "for_mods")
        self.bridge.handle_flair_request.assert_not_awaited()
        convo.reply.assert_not_awaited()

    async def test_stream_modmail_non_flair_follow_up_goes_to_queue(self):
        """A non-flair follow-up that lands in New is queued for the mods."""
        convo = self._flair_convo(
            [("user", ":NRG:"), ("RLMatchThreads", "Done"), ("user", "thanks!")]
        )
        convo.last_unread = _ago(minutes=1)

        async def mock_stream_gen(*args, **kwargs):
            if kwargs.get("state") == "new":
                yield convo
            yield None

        self.bridge.subreddit.modmail.conversations = mock_stream_gen

        task = asyncio.create_task(self.bridge.stream_modmail())
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        self.assertEqual(self.bridge.conversations, [convo])
        convo.reply.assert_not_awaited()

    async def test_check_flair_follow_ups_archived(self):
        """User replies in archived flair threads are processed once."""
        replied = self._flair_convo(
            [("user", ":typo:"), ("RLMatchThreads", "not allowed"), ("user", ":NRG:")],
            (_ago(minutes=5), _ago(minutes=9)),
        )
        stale = self._flair_convo(
            [("user", ":NRG:"), ("RLMatchThreads", "Done")],
            (_ago(minutes=10), _ago(minutes=9)),
        )

        def conversations(state, **kwargs):
            async def gen():
                if state == "archived":
                    yield stale
                    yield replied

            return gen()

        self.bridge.subreddit.modmail.conversations = conversations
        self.bridge.handle_flair_request = AsyncMock(
            return_value={"Succeeded": True, "Message": "Done"}
        )

        await self.bridge.check_flair_follow_ups()
        await self.bridge.check_flair_follow_ups()

        stale.load.assert_not_awaited()
        self.bridge.handle_flair_request.assert_awaited_once_with("user", ":NRG:")
        replied.reply.assert_awaited_once_with("Done")

    async def test_check_flair_follow_ups_unarchives_non_flair_reply(self):
        convo = self._flair_convo(
            [("user", ":NRG:"), ("RLMatchThreads", "Done"), ("user", "a question")],
            (_ago(minutes=5), _ago(minutes=9)),
        )

        def conversations(state, **kwargs):
            async def gen():
                if state == "archived":
                    yield convo

            return gen()

        self.bridge.subreddit.modmail.conversations = conversations

        await self.bridge.check_flair_follow_ups()

        convo.unarchive.assert_awaited_once()
        convo.reply.assert_not_awaited()

    async def test_check_flair_follow_ups_ignores_old_replies(self):
        """Replies older than FLAIR_FOLLOW_UP_MAX_AGE aren't looked at."""
        import reddit_bridge

        max_age_minutes = reddit_bridge.FLAIR_FOLLOW_UP_MAX_AGE.total_seconds() / 60
        old = self._flair_convo(
            [("user", ":typo:"), ("RLMatchThreads", "not allowed"), ("user", ":NRG:")],
            (_ago(minutes=max_age_minutes + 5), _ago(minutes=max_age_minutes + 9)),
        )
        limits = []

        def conversations(state, **kwargs):
            limits.append(kwargs.get("limit"))

            async def gen():
                if state == "archived":
                    yield old

            return gen()

        self.bridge.subreddit.modmail.conversations = conversations
        self.bridge.handle_flair_request = AsyncMock()

        await self.bridge.check_flair_follow_ups()

        old.load.assert_not_awaited()
        self.bridge.handle_flair_request.assert_not_awaited()
        self.assertEqual(limits, [reddit_bridge.FLAIR_FOLLOW_UP_SCAN_LIMIT] * 2)

    async def test_check_flair_follow_ups_unarchives_mod_handled_thread(self):
        """The reviewer's case, in Archived: left for the mods and unarchived."""
        convo = self._flair_convo(
            [
                ("user", "can I have custom text?"),
                ("some_mod", "no custom text allowed"),
                ("user", "ok"),
            ],
            (_ago(minutes=5), _ago(minutes=9)),
        )

        def conversations(state, **kwargs):
            async def gen():
                if state == "archived":
                    yield convo

            return gen()

        self.bridge.subreddit.modmail.conversations = conversations
        self.bridge.handle_flair_request = AsyncMock()

        await self.bridge.check_flair_follow_ups()

        self.bridge.handle_flair_request.assert_not_awaited()
        convo.reply.assert_not_awaited()
        convo.archive.assert_not_awaited()
        convo.unarchive.assert_awaited_once()

    async def test_stream_modmail_removal_reason(self):
        """Test modmail stream filtering removal reasons."""
        mock_convo = MagicMock()
        mock_convo.subject = "Your comment was removed from /r/RocketLeagueEsports"
        # Only 1 message means it's just the notification, not a reply
        mock_convo.messages = [MagicMock()]
        mock_convo.load = AsyncMock()

        async def mock_stream_gen():
            yield mock_convo
            yield None

        # Mock the subreddit.modmail.conversations method since that's what stream_modmail uses
        self.bridge.subreddit.modmail.conversations = MagicMock(return_value=mock_stream_gen())

        task = asyncio.create_task(self.bridge.stream_modmail())

        await asyncio.sleep(0.1)

        # Should NOT be added to conversations list
        self.assertEqual(len(self.bridge.conversations), 0)

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass  # Expected

    async def test_handle_flair_request_success(self):
        """Test the logic for handling a valid flair request."""
        # Setup Data stub to return allowed flairs
        self.mock_data_instance.read_triflairs.return_value = [(":NRG:",), (":G2:",)]

        user = MagicMock()
        user.name = "TestUser"
        body = "Can I have :NRG: and :G2: please"

        # User is not a moderator
        self.bridge.moderators = []

        result = await self.bridge.handle_flair_request(user, body)

        self.assertTrue(result["Succeeded"])
        self.assertIn(":NRG:", result["Message"])
        self.assertIn(":G2:", result["Message"])

        # Verify set call
        self.bridge.subreddit.flair.set.assert_called_once()
        _, kwargs = self.bridge.subreddit.flair.set.call_args
        self.assertEqual(kwargs["text"], ":NRG: :G2:")

    async def test_handle_flair_request_too_many(self):
        """Test rejection when too many flairs are requested."""
        self.mock_data_instance.read_triflairs.return_value = [
            (":A:",),
            (":B:",),
            (":C:",),
            (":D:",),
        ]
        global_settings.number_of_allowed_flairs = 2

        user = MagicMock()
        user.name = "GreedyUser"
        body = ":A: :B: :C:"

        result = await self.bridge.handle_flair_request(user, body)

        self.assertFalse(result["Succeeded"])
        self.assertIn("limit is 2", result["Message"])
        self.bridge.subreddit.flair.set.assert_not_called()

    async def test_handle_flair_request_invalid_flair(self):
        """Test rejection when requesting an invalid flair."""
        self.mock_data_instance.read_triflairs.return_value = [(":NRG:",)]

        user = MagicMock()
        user.name = "ConfusedUser"
        body = ":NRG: :Invalid:"

        result = await self.bridge.handle_flair_request(user, body)

        self.assertFalse(result["Succeeded"])
        self.assertIn("not allowed", result["Message"])
        self.assertIn(":Invalid:", result["Message"])

    def _flair_user(self, name="TestUser"):
        user = MagicMock()
        user.name = name
        self.mock_data_instance.read_triflairs.return_value = [(":NRG:",)]
        return user

    async def test_handle_flair_request_permanent_error_is_not_retried(self):
        """An error retrying can't fix (e.g. deleted account) fails right away."""
        user = self._flair_user()
        self.bridge.subreddit.flair.set.side_effect = RuntimeError("USER_DOESNT_EXIST")
        crashes_before = global_settings.thread_crashes["asyncio"]

        result = await self.bridge.handle_flair_request(user, ":NRG:")

        self.assertFalse(result["Succeeded"])
        self.assertNotEqual(result["Message"], "Reddit Error")
        self.assertIn("couldn't set your flair", result["Message"])
        self.assertEqual(global_settings.thread_crashes["asyncio"], crashes_before)
        self.mock_error.assert_called()

    @patch("reddit_bridge.asyncio.sleep", new_callable=AsyncMock)
    async def test_handle_flair_request_gives_up_after_max_attempts(self, _sleep):
        """Temporary errors are retried, but only a few times."""
        import reddit_bridge
        from asyncprawcore.exceptions import RequestException

        user = self._flair_user()
        self.bridge.subreddit.flair.set.side_effect = RequestException(
            Exception("timeout"), (), {}
        )

        messages = [
            (await self.bridge.handle_flair_request(user, ":NRG:"))["Message"]
            for _ in range(reddit_bridge.FLAIR_MAX_ATTEMPTS)
        ]

        self.assertEqual(
            messages[:-1], ["Reddit Error"] * (reddit_bridge.FLAIR_MAX_ATTEMPTS - 1)
        )
        self.assertIn("couldn't set your flair", messages[-1])
        self.assertEqual(self.bridge.flair_attempts, {})

    @patch("reddit_bridge.asyncio.sleep", new_callable=AsyncMock)
    async def test_handle_flair_request_success_resets_attempts(self, _sleep):
        from asyncprawcore.exceptions import RequestException

        user = self._flair_user()
        self.bridge.subreddit.flair.set.side_effect = [
            RequestException(Exception("timeout"), (), {}),
            None,
        ]

        first = await self.bridge.handle_flair_request(user, ":NRG:")
        second = await self.bridge.handle_flair_request(user, ":NRG:")

        self.assertEqual(first["Message"], "Reddit Error")
        self.assertTrue(second["Succeeded"])
        self.assertEqual(self.bridge.flair_attempts, {})

    async def test_handle_flair_request_mod_error_does_not_raise(self):
        """A mod's free-text flair that Reddit rejects fails cleanly."""
        user = self._flair_user("a_mod")
        mod = MagicMock()
        mod.name = "a_mod"
        self.bridge.moderators = [mod]
        self.bridge.subreddit.flair.set.side_effect = RuntimeError("flair too long")

        result = await self.bridge.handle_flair_request(user, "x" * 100)

        self.assertFalse(result["Succeeded"])
        self.assertIn("couldn't set your flair", result["Message"])

    async def test_stream_modlog_appends_log(self):
        """Test that a valid mod log is appended."""
        global_settings.filtered_mod_log = ["some_bot"]
        global_settings.allowed_mod_actions = ["removelink"]

        mock_log = MagicMock()
        mock_log.mod = "a_moderator"
        mock_log.action = "removelink"
        mock_log.id = "1"

        async def mock_stream_gen():
            yield mock_log

        self.bridge.mod_log = mock_stream_gen()

        task = asyncio.create_task(self.bridge.stream_modlog())
        await asyncio.sleep(0.1)

        self.assertEqual(len(self.bridge.mod_logs), 1)
        self.assertEqual(self.bridge.mod_logs[0].id, "1")

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_stream_modlog_ignores_filtered_mod(self):
        """Test that a mod log from a filtered mod is ignored."""
        global_settings.filtered_mod_log = ["filtered_bot"]
        global_settings.allowed_mod_actions = ["removelink"]

        mock_log = MagicMock()
        mock_log.mod = "filtered_bot"
        mock_log.action = "removelink"
        mock_log.id = "1"

        async def mock_stream_gen():
            yield mock_log

        self.bridge.mod_log = mock_stream_gen()

        task = asyncio.create_task(self.bridge.stream_modlog())
        await asyncio.sleep(0.1)

        self.assertEqual(len(self.bridge.mod_logs), 0)

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_stream_modlog_ignores_disallowed_action(self):
        """Test that a mod log with a disallowed action is ignored."""
        global_settings.filtered_mod_log = ["some_bot"]
        global_settings.allowed_mod_actions = ["removelink"]

        mock_log = MagicMock()
        mock_log.mod = "a_moderator"
        mock_log.action = "approvelink"
        mock_log.id = "1"

        async def mock_stream_gen():
            yield mock_log

        self.bridge.mod_log = mock_stream_gen()

        task = asyncio.create_task(self.bridge.stream_modlog())
        await asyncio.sleep(0.1)

        self.assertEqual(len(self.bridge.mod_logs), 0)

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_get_modqueue_count(self):
        """Test getting the modqueue count from subreddit mod queue stream."""
        mock_item1 = MagicMock()
        mock_item2 = MagicMock()

        async def mock_modqueue_gen():
            yield mock_item1
            yield mock_item2

        self.mock_subreddit.mod.modqueue = mock_modqueue_gen
        count = await self.bridge.get_modqueue_count()
        self.assertEqual(count, 2)

    # --- Stream recovery ---

    # loop method, bridge attribute holding the stream, path of the mocked factory
    STREAMS = [
        (
            "stream_new_submissions",
            "submission_stream",
            "subreddit.stream.submissions",
        ),
        ("stream_verified_comments", "comment_stream", "subreddit.stream.comments"),
        ("process_inbox", "inbox_stream", "reddit.inbox.stream"),
        ("stream_modlog", "mod_log", "subreddit.mod.stream.log"),
    ]

    @staticmethod
    def _request_error():
        return prawcore.exceptions.RequestException(OSError("no network"), (), {})

    @staticmethod
    def _response_error(cls, status):
        return cls(MagicMock(status=status, headers={}))

    @staticmethod
    def _stream(*items):
        """A real async generator, so raising an item closes it like asyncpraw's."""

        async def gen():
            for item in items:
                if isinstance(item, Exception):
                    raise item
                yield item
            while True:
                yield None

        return gen()

    def _set_factory(self, path, **kwargs):
        *parents, name = path.split(".")
        target = self.bridge
        for parent in parents:
            target = getattr(target, parent)
        factory = MagicMock(**kwargs)
        setattr(target, name, factory)
        return factory

    async def _run_loop(self, method, passes):
        """Run a stream loop for some passes, without jitter. Returns its sleeps."""
        delays = []

        async def fake_sleep(delay, *args):
            delays.append(delay)
            if len(delays) >= passes:
                raise asyncio.CancelledError

        with (
            patch("reddit_bridge.asyncio.sleep", fake_sleep),
            patch("reddit_bridge.random.uniform", return_value=1),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await getattr(self.bridge, method)()
        return delays

    def _verified_comment(self):
        async def flair(author):
            yield {"flair_text": "verified pro"}

        self.bridge.subreddit.flair = flair
        return MagicMock(created_utc=datetime.now().timestamp())

    async def test_streams_are_replaced_after_any_error(self):
        errors = [
            self._request_error(),
            self._response_error(prawcore.exceptions.TooManyRequests, 429),
            self._response_error(prawcore.exceptions.ServerError, 503),
            ValueError("unexpected"),
        ]
        for method, attribute, path in self.STREAMS:
            for error in errors:
                with self.subTest(method=method, error=type(error).__name__):
                    dead, fresh = self._stream(error), self._stream()
                    setattr(self.bridge, attribute, dead)
                    factory = self._set_factory(path, return_value=fresh)

                    await self._run_loop(method, passes=2)

                    # Comments and submissions catch up on what they missed.
                    catch_up = attribute in ("comment_stream", "submission_stream")
                    factory.assert_called_once_with(
                        pause_after=0, skip_existing=not catch_up
                    )
                    self.assertIs(getattr(self.bridge, attribute), fresh)

    async def test_delay_grows_and_is_capped(self):
        for method, attribute, path in self.STREAMS:
            with self.subTest(method=method):
                setattr(self.bridge, attribute, self._stream(self._request_error()))
                self._set_factory(
                    path, side_effect=lambda **_: self._stream(self._request_error())
                )

                delays = await self._run_loop(method, passes=9)

                self.assertEqual(delays, [10, 20, 40, 80, 160, 320, 640, 900, 900])

    async def test_modmail_recovers_with_backoff(self):
        conversation = MagicMock(subject="hello", read=AsyncMock())
        self.bridge.last_flair_follow_up_check = datetime.now()
        self.bridge.subreddit.modmail.conversations = MagicMock(
            side_effect=[
                self._stream(self._request_error()),
                self._stream(self._request_error()),
                self._stream(conversation, None),
            ]
        )
        self._set_factory("subreddit.mod.stream.modmail_conversations")

        delays = await self._run_loop("stream_modmail", passes=3)

        self.assertEqual(delays, [10, 20, 10])
        self.assertEqual(self.bridge.conversations, [conversation])

    async def test_comments_keep_flowing_after_recovery(self):
        before, after, later = (self._verified_comment() for _ in range(3))
        self.bridge.comment_stream = self._stream(before, self._request_error())
        self._set_factory(
            "subreddit.stream.comments",
            side_effect=[
                self._stream(self._request_error()),
                self._stream(after, None, later, None, self._request_error()),
                self._stream(),
            ],
        )

        delays = await self._run_loop("stream_verified_comments", passes=5)

        self.assertEqual(self.bridge.comments, [before, after, later])
        # Two failures, two good passes, then the backoff starts over.
        self.assertEqual(delays, [10, 20, 10, 10, 10])
        self.assertIn("(1 in a row)", self.mock_warning.call_args.args[0])

    async def test_bad_modmail_conversation_does_not_block_the_rest(self):
        forbidden = self._response_error(prawcore.exceptions.Forbidden, 403)
        before = MagicMock(subject="hello", read=AsyncMock())
        bad = MagicMock(subject="flair", load=AsyncMock(side_effect=forbidden))
        after = MagicMock(subject="hello", read=AsyncMock())
        self.bridge.last_flair_follow_up_check = datetime.now()
        self.bridge.subreddit.modmail.conversations = MagicMock(
            side_effect=lambda **_: self._stream(before, bad, after)
        )

        with patch.dict(global_settings.thread_crashes, {"asyncio": 0}):
            delays = await self._run_loop("stream_modmail", passes=6)
            self.assertEqual(global_settings.thread_crashes["asyncio"], 1)

        self.assertEqual(delays, [10] * 6)
        self.assertEqual(self.bridge.conversations, [before, after] * 6)
        # Logged once (summary and traceback), not on every pass.
        self.assertEqual(self.mock_error.call_count, 2)

    async def test_bad_flair_follow_up_does_not_block_the_rest(self):
        bad, good = (
            MagicMock(subject="flair", last_user_update=_ago(1), last_mod_update=None)
            for _ in range(2)
        )
        self.bridge.subreddit.modmail.conversations = MagicMock(
            side_effect=[self._stream(bad, good, None), self._stream()]
        )
        self.bridge.process_flair_conversation = AsyncMock(
            side_effect=[ValueError("boom"), "handled"]
        )

        await self.bridge.check_flair_follow_ups()

        self.assertEqual(
            self.bridge.seen_flair_follow_ups, {(good.id, good.last_user_update)}
        )

    async def test_item_error_keeps_the_rest_of_the_batch(self):
        """The stream is still healthy, so it must not be rebuilt."""
        cases = [
            (self._request_error(), [10, 10]),
            (
                self._response_error(prawcore.exceptions.TooManyRequests, 429),
                [60, 10],
            ),
            (ValueError("unexpected"), [10, 10]),
        ]
        for error, expected_delays in cases:
            with self.subTest(loop="comments", error=type(error).__name__):
                bad, good = self._verified_comment(), self._verified_comment()

                async def flair(author):
                    if author is bad.author:
                        raise error
                    yield {"flair_text": "verified pro"}

                self.bridge.subreddit.flair = flair
                self.bridge.comments = []
                self.bridge.comment_stream = self._stream(bad, good)
                factory = self._set_factory("subreddit.stream.comments")

                delays = await self._run_loop("stream_verified_comments", passes=2)

                self.assertEqual(self.bridge.comments, [good])
                self.assertEqual(delays, expected_delays)
                factory.assert_not_called()

            with self.subTest(loop="inbox", error=type(error).__name__):
                messages = [
                    MagicMock(subject="flair", body=":a:", reply=AsyncMock())
                    for _ in range(2)
                ]
                self.bridge.handle_flair_request = AsyncMock(
                    return_value={"Message": "done"}
                )
                self.mock_reddit.inbox.mark_read = AsyncMock(side_effect=[error, None])
                self.bridge.inbox_stream = self._stream(*messages)
                factory = self._set_factory("reddit.inbox.stream")

                delays = await self._run_loop("process_inbox", passes=2)

                messages[1].reply.assert_awaited_once_with("done")
                self.assertEqual(delays, expected_delays)
                factory.assert_not_called()

    def test_backoff_base_depends_on_error_and_has_jitter(self):
        rate_limit = self._response_error(prawcore.exceptions.TooManyRequests, 429)
        server = self._response_error(prawcore.exceptions.ServerError, 503)
        for error, base in [
            (rate_limit, 60),
            (server, 10),
            (self._request_error(), 10),
            (ValueError(), 10),
        ]:
            with self.subTest(error=type(error).__name__):
                delays = [StreamBackoff("x").next_delay(error) for _ in range(200)]
                self.assertGreaterEqual(min(delays), base * 0.8)
                self.assertLessEqual(max(delays), base * 1.2)
                self.assertGreater(len(set(delays)), 1)

    def test_jitter_never_exceeds_the_cap(self):
        backoff = StreamBackoff("x")
        backoff.failures = 50
        delays = [backoff.next_delay(ValueError()) for _ in range(200)]
        self.assertLessEqual(max(delays), 60 * 15)
        self.assertGreaterEqual(min(delays), 60 * 15 * 0.8)

    async def test_first_expected_failure_is_logged_as_warning(self):
        crashes = global_settings.thread_crashes["asyncio"]
        self.bridge.comment_stream = self._stream(self._request_error())
        self._set_factory(
            "subreddit.stream.comments",
            side_effect=lambda **_: self._stream(self._request_error()),
        )

        await self._run_loop("stream_verified_comments", passes=1)

        self.mock_warning.assert_called_once()
        message = self.mock_warning.call_args.args[0]
        self.assertIn("stream_verified_comments", message)
        self.assertIn("RequestException", message)
        self.assertIn("0:00:10", message)
        self.mock_error.assert_not_called()

        # Repeated failures still reach #bot-logs.
        self.bridge.comment_stream = self._stream(self._request_error())
        await self._run_loop("stream_verified_comments", passes=3)
        self.mock_error.assert_called_once()
        self.assertEqual(global_settings.thread_crashes["asyncio"], crashes)

    async def test_unexpected_failure_is_logged_and_counted_as_crash(self):
        self.bridge.comment_stream = self._stream(ValueError("boom"))
        self._set_factory("subreddit.stream.comments", return_value=self._stream())

        with patch.dict(global_settings.thread_crashes, {"asyncio": 0}):
            await self._run_loop("stream_verified_comments", passes=2)
            self.assertEqual(global_settings.thread_crashes["asyncio"], 1)

        logged = "".join(call.args[0] for call in self.mock_error.call_args_list)
        self.assertIn("Traceback", logged)
        self.assertIn("ValueError: boom", logged)

    async def test_logging_failure_does_not_end_the_loop(self):
        """Logs are written to the database, which may be down too."""
        comment = self._verified_comment()
        self.mock_warning.side_effect = OSError("database unreachable")
        self.bridge.comment_stream = self._stream(self._request_error())
        self._set_factory(
            "subreddit.stream.comments", return_value=self._stream(comment)
        )

        await self._run_loop("stream_verified_comments", passes=2)

        self.assertEqual(self.bridge.comments, [comment])

    async def test_quiet_streams_are_rebuilt_after_an_hour(self):
        start = datetime.now()
        for method, attribute, path in self.STREAMS:
            if method == "process_inbox":
                continue  # A quiet inbox is normal; it has no hourly rebuild.
            for minutes, rebuilds in [(59, 0), (61, 1)]:
                with self.subTest(method=method, minutes=minutes):
                    setattr(self.bridge, attribute, self._stream())
                    factory = self._set_factory(path, return_value=self._stream())
                    with patch("reddit_bridge.datetime", wraps=datetime) as clock:
                        later = start + timedelta(minutes=minutes)
                        clock.now.side_effect = [start] + [later] * 5
                        await self._run_loop(method, passes=1)
                    self.assertEqual(factory.call_count, rebuilds)
