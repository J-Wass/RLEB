import asyncio
import asyncprawcore as prawcore
import asyncpraw
import traceback
import random
import re
from collections.abc import Awaitable, Callable
from data_bridge import Data
from datetime import datetime, timezone, timedelta
from functools import partial
from typing import Any

import global_settings
from global_settings import rleb_log_info
from asyncpraw.models import ModmailConversation
from pprint import pprint

# How many times to try setting a flair when Reddit has temporary errors.
FLAIR_MAX_ATTEMPTS = 3

FLAIR_FAILED_MESSAGE = (
    "Sorry, I couldn't set your flair because Reddit returned an error. "
    "Please try again in 30 minutes."
)

# keys that trigger multiflair request, from modmail or u/RLMatchThreads's inbox. The keys should be lowercase and stripped of whitespace.
multiflair_request_keys = [
    "flair",
    "flairs",
    "flairrequest",
    "dualflair",
    "dualflairs",
    "dualflairrequest",
    "triflair",
    "triflairs",
    "triflairrequest",
    "multiflair",
    "multiflairs",
    "multiflairrequest",
]

# The bot account that answers flair requests.
FLAIR_BOT_NAME = "RLMatchThreads"

# How often to look for user replies in flair threads outside the New folder.
FLAIR_FOLLOW_UP_INTERVAL_SECONDS = 60

# How many of the most recent In Progress / Archived threads to look at (one API call).
FLAIR_FOLLOW_UP_SCAN_LIMIT = 100

# User replies older than this are ignored by the follow-up check.
FLAIR_FOLLOW_UP_MAX_AGE = timedelta(days=1)

# How long a stream loop waits between normal passes.
STREAM_POLL_SECONDS = 10

# Backoff after a stream error: the base delay doubles on each consecutive failure,
# with +/-20% jitter, and is never longer than the cap.
STREAM_RATE_LIMIT_BASE_SECONDS = 60
STREAM_ERROR_BASE_SECONDS = 10
STREAM_BACKOFF_CAP_SECONDS = 60 * 15
STREAM_BACKOFF_JITTER = 0.2

# Expected errors (rate limit, server, network) are logged as warnings at first, and as
# errors (which go to #bot-logs) from this many failures in a row.
STREAM_FAILURES_BEFORE_ALERT = 3

# Errors that mean Reddit is unavailable or rate limiting us, so waiting should help.
EXPECTED_REDDIT_ERRORS = (
    prawcore.exceptions.TooManyRequests,
    prawcore.exceptions.ServerError,
    prawcore.exceptions.RequestException,
)


class StreamBackoff:
    """Counts a stream's consecutive failures and works out how long to wait."""

    def __init__(self, stream_name: str):
        self.stream_name = stream_name
        self.failures = 0

    def next_delay(self, error: Exception) -> float:
        """Record a failure and return the number of seconds to wait before retrying."""
        self.failures += 1
        base = (
            STREAM_RATE_LIMIT_BASE_SECONDS
            if isinstance(error, prawcore.exceptions.TooManyRequests)
            else STREAM_ERROR_BASE_SECONDS
        )
        delay = min(base * 2 ** (self.failures - 1), STREAM_BACKOFF_CAP_SECONDS)
        jitter = random.uniform(1 - STREAM_BACKOFF_JITTER, 1 + STREAM_BACKOFF_JITTER)
        return min(delay * jitter, STREAM_BACKOFF_CAP_SECONDS)

    def reset(self) -> None:
        """Call after a successful pass through the stream loop."""
        self.failures = 0


def is_flair_request_subject(subject: str) -> bool:
    """Whether a modmail/inbox subject marks a flair request."""
    return subject.lower().replace(" ", "") in multiflair_request_keys


def parse_reddit_time(value: object) -> datetime | None:
    """Parse a modmail ISO timestamp, or None if it's missing or malformed."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def user_replied_last(conversation: ModmailConversation) -> bool:
    """Whether the user's latest message is newer than the mods' latest activity.

    Uses the listing's timestamps, so no extra API call is needed.
    """
    user_update = parse_reddit_time(getattr(conversation, "last_user_update", None))
    if user_update is None:
        return False
    mod_update = parse_reddit_time(getattr(conversation, "last_mod_update", None))
    if mod_update is None:
        return True
    return user_update > mod_update


class RedditBridge:
    """Class to handle Reddit interactions."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        user_agent: str,
        username: str,
        password: str,
        subreddit_name: str,
    ):
        rleb_log_info("[REDDIT]: RedditBridge initialized.")
        # Temporary-error counts per (username, flair text), so a flair request
        # isn't retried forever.
        self.flair_attempts: dict[tuple[str, str], int] = {}
        # Create new async Praw instance
        self.reddit = asyncpraw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent=user_agent,
            username=username,
            password=password,
        )
        # Store our subreddit name
        self.subreddit_name = subreddit_name

        # Flair follow-ups (user replies to flair threads that have left the New folder)
        # are checked less often than new modmail, to save API calls.
        self.last_flair_follow_up_check = datetime.min
        # (conversation id, last user update) pairs already handled, so a follow-up
        # left for the mods isn't reloaded every loop.
        self.seen_flair_follow_ups: set[tuple[str, str]] = set()
        # (stream name, item id) of items whose unexpected failure was already logged.
        # Modmail is retried on every pass, so it would be logged every 10s otherwise.
        self.failed_items: set[tuple[str, str]] = set()

    # When called, it will create all async streaming tasks and add them to the event loop.
    async def start(self):
        # We are required to await the subreddit before using it in future calls.
        self.subreddit = await self.reddit.subreddit(self.subreddit_name)

        await self.subreddit.load()

        self._rebuild_modlog_stream()
        self.last_modlog = datetime.now()

        self._rebuild_submission_stream()
        self.last_submission = datetime.now()

        self._rebuild_comment_stream()
        self.last_comment = datetime.now()

        self._rebuild_inbox_stream()

        self._rebuild_modmail_stream()
        self.last_modmail = datetime.now()

        self.comments = []
        self.submissions = []
        self.mod_logs = []
        self.conversations = []
        self.moderators = []

        await self.get_moderators()

        self.event_loop = asyncio.get_event_loop()

        self.event_loop.create_task(self.stream_new_submissions())
        self.event_loop.create_task(self.stream_verified_comments())
        self.event_loop.create_task(self.process_inbox())
        self.event_loop.create_task(self.stream_modlog())
        self.event_loop.create_task(self.stream_modmail())

    # An exception raised inside an asyncpraw stream closes that generator for good:
    # iterating over it again yields nothing and raises nothing. So a stream must be
    # rebuilt after any error it raises, always through these helpers.
    #
    # Comments and submissions are rebuilt with skip_existing=False after an error, to
    # pick up what was posted in the meantime. Their loops drop anything older than 5
    # minutes, and discord_bridge drops duplicates.

    def _rebuild_modlog_stream(self) -> None:
        """(Re)create the stream of new mod log entries."""
        self.mod_log = self.subreddit.mod.stream.log(pause_after=0, skip_existing=True)

    def _rebuild_submission_stream(self, skip_existing: bool = True) -> None:
        """(Re)create the stream of new submissions."""
        self.submission_stream = self.subreddit.stream.submissions(
            pause_after=0, skip_existing=skip_existing
        )

    def _rebuild_comment_stream(self, skip_existing: bool = True) -> None:
        """(Re)create the stream of new comments."""
        self.comment_stream = self.subreddit.stream.comments(
            pause_after=0, skip_existing=skip_existing
        )

    def _rebuild_inbox_stream(self) -> None:
        """(Re)create the stream of new inbox messages."""
        self.inbox_stream = self.reddit.inbox.stream(pause_after=0, skip_existing=True)

    def _rebuild_modmail_stream(self) -> None:
        """(Re)create the stream of new modmail conversations.

        stream_modmail() doesn't read this stream; it requests a fresh listing on
        every pass, so it can't get stuck on a closed generator.
        """
        self.modmail_stream = self.subreddit.mod.stream.modmail_conversations(
            pause_after=0, skip_existing=True
        )

    async def _back_off(self, backoff: StreamBackoff, error: Exception) -> None:
        """Log a stream loop's error and wait before retrying."""
        delay = backoff.next_delay(error)
        summary = (
            f"[REDDIT]: {backoff.stream_name} failed ({backoff.failures} in a row) - "
            f"{type(error).__name__}: {error}. "
            f"Retrying in {timedelta(seconds=round(delay))}."
        )
        if not isinstance(error, EXPECTED_REDDIT_ERRORS):
            self._report_crash(summary, error)
        elif backoff.failures >= STREAM_FAILURES_BEFORE_ALERT:
            self._log_safely(global_settings.rleb_log_error, summary)
        else:
            self._log_safely(global_settings.rleb_log_warning, summary)
        await asyncio.sleep(delay)

    async def _handle_item(
        self,
        backoff: StreamBackoff,
        item: Any,
        handler: Callable[[Any], Awaitable[None]],
    ) -> None:
        """Run handler on one item, so that its failure doesn't affect other items.

        The stream that the item came from is still healthy, so it isn't rebuilt: that
        would drop the items still waiting in it.
        """
        key = (backoff.stream_name, item.id)
        try:
            await handler(item)
        except EXPECTED_REDDIT_ERRORS as e:
            # Reddit is having trouble, so wait before going on to the next item.
            await self._back_off(backoff, e)
        except Exception as e:
            if key not in self.failed_items:
                self.failed_items.add(key)
                self._report_crash(
                    f"[REDDIT]: {backoff.stream_name} skipped item {item.id} - "
                    f"{type(e).__name__}: {e}",
                    e,
                )
        else:
            self.failed_items.discard(key)

    def _report_crash(self, summary: str, error: Exception) -> None:
        """Log an unexpected error with its traceback, and count it as a crash."""
        global_settings.thread_crashes["asyncio"] += 1
        global_settings.last_datetime_crashed["asyncio"] = datetime.now()
        self._log_safely(global_settings.rleb_log_error, summary)
        self._log_safely(
            global_settings.rleb_log_error, "".join(traceback.format_exception(error))
        )

    @staticmethod
    def _log_safely(log: Callable[[str], None], message: str) -> None:
        """Log without raising.

        Logging can write to the database, which may be down in the same network
        outage. Raising from an error handler would end the stream's task for good.
        """
        try:
            log(message)
        except Exception as log_error:
            print(f"[REDDIT]: Couldn't log stream error - {log_error}")

    async def get_comments(self):
        """Async generator that yields verified comments."""
        while True:
            if len(self.comments) > 0:
                yield self.comments.pop(0)
            else:
                break

    async def get_submissions(self):
        """Async generator that yields new submissions."""
        while True:
            if len(self.submissions) > 0:
                yield self.submissions.pop(0)
            else:
                break

    async def get_mod_logs(self):
        """Async generator that yields modlog entries."""
        while True:
            if len(self.mod_logs) > 0:
                yield self.mod_logs.pop(0)
            else:
                break

    async def get_modmail(self):
        """Async generator that yields modmail conversations."""
        while True:
            if len(self.conversations) > 0:
                yield self.conversations.pop(0)
            else:
                break

    async def get_moderators(self):
        """Populates self.moderators with the latest list of subreddit moderators"""
        self.moderators = []
        async for moderator in self.subreddit.moderator:
            self.moderators.append(moderator)

    def is_mod(self, username: str) -> bool:
        """Return true if username belongs to a sub moderator.

        Args:
            user (str): Queried subreddit username.
        """
        return username in list(map(lambda x: x.name, self.moderators))

    async def get_modqueue_count(self):
        """Returns the number of items currently in the modqueue"""
        modqueue_count = 0
        try:
            async for item in self.subreddit.mod.modqueue():
                modqueue_count += 1
        except prawcore.exceptions.TooManyRequests as e:
            global_settings.rleb_log_error(
                f"[REDDIT]: get_modqueue_count() -> {str(e)}"
            )
            await asyncio.sleep(60 * 11)
        except prawcore.exceptions.ServerError:
            await asyncio.sleep(10)  # Reddit server borked, try again
            pass
        except prawcore.exceptions.RequestException as e:
            global_settings.rleb_log_error(
                f"[REDDIT]: get_modqueue_count() -> {str(e)}"
            )
            await asyncio.sleep(60)  # timeout error, just wait awhile and try again
        except Exception as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_modqueue_count - {str(e)}")
            global_settings.rleb_log_error(traceback.format_exc())
            global_settings.thread_crashes["asyncio"] += 1
            global_settings.last_datetime_crashed["asyncio"] = datetime.now()
        return modqueue_count

    async def stream_new_submissions(self):
        """Stream subreddit submissions. Will add new submissions to self.submissions list."""
        self.last_submission = datetime.now()
        backoff = StreamBackoff("stream_new_submissions")
        while True:
            try:
                # This will check for any new submissions and add them to self.submissions list
                async for submission in self.submission_stream:
                    if submission is None:
                        # stream is empty, quit out
                        break
                    if submission.author is None or submission.author.name is None:
                        # either the message or author got deleted since we streamed, just continue
                        continue

                    # Sometimes, reddit submission stream gives us old posts. Only accept posts that are within 5m of now.
                    submission_datetime = datetime.fromtimestamp(submission.created_utc)
                    if (
                        abs((datetime.now() - submission_datetime).total_seconds())
                        > 60 * 5
                    ):
                        continue
                    self.submissions.append(submission)
                    self.last_submission = datetime.now()

                # reddit submission stream is historically fragile, rebuild it every hour just to clear any reddit bugs
                if datetime.now() - self.last_submission > timedelta(hours=1):
                    self._rebuild_submission_stream()
                    self.last_submission = datetime.now()

            except Exception as e:
                self._rebuild_submission_stream(skip_existing=False)
                await self._back_off(backoff, e)
            else:
                backoff.reset()
                await asyncio.sleep(STREAM_POLL_SECONDS)

    async def _handle_comment(self, comment: Any) -> None:
        """Queue the comment if its author is verified."""
        async for flair in self.subreddit.flair(comment.author):
            if (
                (not flair)
                or ("flair_text" not in flair)
                or (not flair["flair_text"])
            ):
                continue
            if (
                global_settings.verified_needle
                in flair["flair_text"].strip().lower()
            ):
                self.comments.append(comment)
                break

    async def stream_verified_comments(self):
        """Stream verified comments. Updates self.comments when a new verified comment is found."""
        self.last_comment = datetime.now()
        backoff = StreamBackoff("stream_verified_comments")
        while True:
            try:
                async for comment in self.comment_stream:
                    if comment is None:
                        break
                    # check if it arrived in the last 5 mins.
                    submission_datetime = datetime.fromtimestamp(comment.created_utc)
                    if (
                        abs((datetime.now() - submission_datetime).total_seconds())
                        > 60 * 5
                    ):
                        continue
                    # Deliberately updated for every recent comment, not just verified
                    # ones: it shows that the stream is alive.
                    self.last_comment = datetime.now()

                    await self._handle_item(backoff, comment, self._handle_comment)
                # no comments at all for an hour is suspicious, rebuild in case the stream is stuck
                if datetime.now() - self.last_comment > timedelta(hours=1):
                    self._rebuild_comment_stream()
                    self.last_comment = datetime.now()

            except Exception as e:
                self._rebuild_comment_stream(skip_existing=False)
                await self._back_off(backoff, e)
            else:
                backoff.reset()
                await asyncio.sleep(STREAM_POLL_SECONDS)

    async def _handle_inbox_message(self, unread_message: Any) -> None:
        """Answer an inbox message if it is a flair request, and mark it as read."""
        body = unread_message.body
        user = unread_message.author

        # if message is a flair request
        subject = unread_message.subject.lower().replace(" ", "")
        # Replies in a flair DM thread come in as "re: flair".
        is_reply = subject.startswith("re:")
        while subject.startswith("re:"):
            subject = subject[len("re:") :]
        # A reply only counts if it has flairs in it, so a "thanks"
        # doesn't get an error back.
        if subject in multiflair_request_keys and (
            not is_reply
            or re.findall(global_settings.flair_pattern, body)
        ):
            result = await self.handle_flair_request(user, body)
            reply = result["Message"]
            if reply == "Reddit Error":
                # The inbox stream won't give us this message again, so
                # ask the user to retry instead of dropping it.
                reply = (
                    "Reddit had a problem setting your flair. "
                    "Please try again in a few minutes."
                )
            try:
                await unread_message.reply(reply)
            except Exception as e:
                # e.g. the user blocked the bot or deleted their account.
                # The flair request is already done, so this isn't a crash.
                rleb_log_info(
                    f"[REDDIT]: Couldn't reply to flair DM from u/{user} - "
                    f"{type(e).__name__}: {e}"
                )

        # Mark message as read now that we have processed it.
        await self.reddit.inbox.mark_read([unread_message])

    # TODO refactor
    async def process_inbox(self):
        """Process inbox messages, handling flair requests."""
        backoff = StreamBackoff("process_inbox")
        while True:
            try:
                async for unread_message in self.inbox_stream:
                    if unread_message is None:
                        break

                    await self._handle_item(
                        backoff, unread_message, self._handle_inbox_message
                    )
            except Exception as e:
                self._rebuild_inbox_stream()
                await self._back_off(backoff, e)
            else:
                backoff.reset()
                await asyncio.sleep(STREAM_POLL_SECONDS)

    async def stream_modlog(self):
        """Stream mod log entries. Async generator that yields modlog entries."""
        self.last_modlog = datetime.now()
        backoff = StreamBackoff("stream_modlog")
        while True:
            try:
                async for log in self.mod_log:
                    if log is None:
                        break
                    self.last_modlog = datetime.now()
                    # only accept logs that have an appropriate mod & action
                    if log.mod != None and (
                        log.mod in global_settings.filtered_mod_log
                    ):
                        continue
                    if log.action != None and (
                        log.action.lower() not in global_settings.allowed_mod_actions
                    ):
                        continue
                    self.mod_logs.append(log)
                # rebuild after a quiet hour in case the stream is stuck
                if datetime.now() - self.last_modlog > timedelta(hours=1):
                    self._rebuild_modlog_stream()
                    self.last_modlog = datetime.now()

            except Exception as e:
                self._rebuild_modlog_stream()
                await self._back_off(backoff, e)
            else:
                backoff.reset()
                await asyncio.sleep(STREAM_POLL_SECONDS)

    async def _handle_modmail(self, conversation: ModmailConversation) -> None:
        """Answer a modmail conversation if it is a flair request, or queue it."""
        # Handle multiflairs from subreddit.
        subject = conversation.subject
        if is_flair_request_subject(subject):
            status = await self.process_flair_conversation(conversation)
            # Anything that isn't the bot's to answer is normal modmail.
            if status != "for_mods":
                return

        # Filter modmail from removal reasons.
        # Make sure replies to removal reasons aren't filtered (check if they have a parent).
        if subject in {
            "Your comment was removed from /r/RocketLeagueEsports",
            "Your comment from RocketLeagueEsports was removed",
            "Your submission was removed from /r/RocketLeagueEsports",
            "Your post from RocketLeagueEsports was removed",
        }:
            await conversation.load()
            if len(conversation.messages) == 1:
                return
        # if we have already marked the message as read, we can skip it in the future.
        if conversation.last_unread == None:
            return

        global_settings.rleb_log_info(
            f"[REDDIT]: Modmail - {conversation.id} adding to queue."
        )
        self.conversations.append(conversation)
        await conversation.read()

    # TODO refactor
    async def stream_modmail(self):
        """Stream modmail conversations. Async generator that yields modmail conversations."""
        self.last_modmail = datetime.now()
        backoff = StreamBackoff("stream_modmail")
        while True:
            try:
                # Within-batch deduplication (only for this single batch)
                async for conversation in self.subreddit.modmail.conversations(
                    state="new"
                ):
                    if conversation == None:
                        break
                    self.last_modmail = datetime.now()

                    await self._handle_item(backoff, conversation, self._handle_modmail)

                if datetime.now() - self.last_flair_follow_up_check >= timedelta(
                    seconds=FLAIR_FOLLOW_UP_INTERVAL_SECONDS
                ):
                    self.last_flair_follow_up_check = datetime.now()
                    await self.check_flair_follow_ups(backoff)

            except Exception as e:
                self._rebuild_modmail_stream()
                await self._back_off(backoff, e)
            else:
                backoff.reset()
                await asyncio.sleep(STREAM_POLL_SECONDS)

    async def get_meme(self, meme_subreddit: str):
        try:
            meme_sub = await self.reddit.subreddit(meme_subreddit)
            await meme_sub.load()
            if meme_sub.over18:
                return

            randomizer = random.randint(1, 10)
            count = 0

            tries = 0
            async for meme in meme_sub.top(time_filter="day"):
                if tries > 3:
                    return None
                if (
                    meme.over_18
                    or meme.is_video
                    or "gallery" in meme.url
                    or "v.reddit" in meme.url
                ):
                    tries += 1
                    continue

                # Randomly decide whether or not to take a meme. Makes the algo spicey.
                if count <= randomizer or tries > 2:
                    count += 1
                    continue

                # If meme is suitable and we hit the randomizer, send it.
                link = meme.url
                return link
        except prawcore.exceptions.TooManyRequests as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_meme() -> {str(e)}")
            await asyncio.sleep(60 * 11)
        except prawcore.exceptions.Redirect as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_meme() -> {str(e)}")
        except prawcore.exceptions.ServerError:
            await asyncio.sleep(10)  # Reddit server borked, try again
            pass
        except prawcore.exceptions.RequestException as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_meme() -> {str(e)}")
            await asyncio.sleep(60)  # timeout error, just wait awhile and try again
        except Exception as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_meme() - {str(e)}")
            global_settings.rleb_log_error(traceback.format_exc())

    async def get_flair_census(
        self,
        amount: int,
        divider=",",
    ) -> str:
        """Takes a census of all user flairs and prints to channel.

        Parameters:
            sub (praw.models.Subreddit): The subreddit to fetch user flairs for.
            amount (int): The top x flairs you want to see.
            channel (discord.TextChannel): The channel to print results to.
            divider (str): Optional, divider to put between each flair and their count in the output.
        """

        # Extend timeouts so asyncio doesn't think that is has crashed.
        global_settings.asyncio_timeout = 60 * 15

        all_flairs = {}
        async for flair in self.subreddit.flair(limit=None):
            if flair["flair_text"] != None:
                tokens = flair["flair_text"].split()
                for token in tokens:
                    if token not in all_flairs:
                        all_flairs[token] = 1
                    else:
                        all_flairs[token] += 1

        sorted_census = sorted(all_flairs.items(), key=lambda x: x[1])
        sorted_census.reverse()
        amount = min(amount, len(sorted_census))
        response = ""
        for i in range(amount):
            census_item = sorted_census[i]
            response += "{0}{1} {2}\n".format(
                census_item[0].replace(":", ""), divider, census_item[1]
            )

        # Return timeout to normal.
        global_settings.asyncio_timeout = 60 * 5

        return response

    async def handle_verified_flair_list(self) -> str:
        """Creates a list of all verified users and prints to channel.

        Parameters:
            sub (praw.models.Subreddit): The subreddit to fetch user flairs for.
            channel (discord.TextChannel): The channel to print results to.
        """

        # Extend timeouts so asyncio doesn't think that is has crashed.
        global_settings.asyncio_timeout = 60 * 15

        verified_users = []
        async for flair in self.subreddit.flair(limit=None):
            if (not flair) or ("flair_text" not in flair) or (not flair["flair_text"]):
                continue

            if global_settings.verified_needle in flair["flair_text"].strip().lower():
                verified_users.append(flair["user"])

        response = f"There are {len(verified_users)} verified users on the subreddit.\n"
        if len(verified_users) == 0:
            response = "No verified users found :("

        for i in range(len(verified_users)):
            response += f"{verified_users[i].name}\n"

        # Return timeout to normal.
        global_settings.asyncio_timeout = 60 * 5

        return response

    async def get_flair_count(self, flair_text) -> int:
        """Returns a count of users with specified flair text"""
        count = 0
        async for flair in self.subreddit.flair(limit=None):
            if flair["flair_text"] == flair_text:
                count += 1
        return count

    async def migrate_flairs(self, from_flair, to_flair):
        """Will change all users whose flair is from_flair to to_flair"""
        count = 0
        async for flair in self.subreddit.flair(limit=None):
            if flair["flair_text"] != None and from_flair in flair["flair_text"]:
                user = flair["user"]
                new_flair = flair["flair_text"].replace(from_flair, to_flair)
                global_settings.rleb_log_info(
                    f"[DISCORD]: Setting {user.name} to {new_flair} (was {flair['flair_text']})"
                )

                await self.subreddit.flair.set(user, text=new_flair, css_class="")
                count += 1
        return count

    async def update_submission(self, submission_id, text):
        """Updates a submission with new text"""
        try:
            submission = await self.reddit.submission(submission_id)
            if submission == None:
                global_settings.rleb_log_error(
                    f"[REDDIT]: Submission {submission_id} not found"
                )
                return True
            if submission.selftext == text:
                global_settings.rleb_log_info(
                    f"[REDDIT]: Submission {submission_id} is already up to date"
                )
                return True
            await submission.edit(text)
            return True
        except prawcore.exceptions.TooManyRequests as e:
            global_settings.rleb_log_error(f"[REDDIT]: update_submission() -> {str(e)}")
            await asyncio.sleep(60 * 11)
        except prawcore.exceptions.ServerError:
            await asyncio.sleep(10)  # Reddit server borked, try again
            pass
        except prawcore.exceptions.RequestException as e:
            global_settings.rleb_log_error(f"[REDDIT]: update_submission) -> {str(e)}")
            await asyncio.sleep(60)  # timeout error, just wait awhile and try again
        except Exception as e:
            global_settings.rleb_log_error(f"[REDDIT]: update_submission - {str(e)}")
            global_settings.rleb_log_error(traceback.format_exc())
            global_settings.thread_crashes["asyncio"] += 1
            global_settings.last_datetime_crashed["asyncio"] = datetime.now()

    async def process_flair_conversation(self, conversation: ModmailConversation) -> str:
        """Act on a modmail conversation whose subject is a flair request.

        Handles the first message, and also later replies from the user (for example a
        corrected request after an error), wherever the conversation was filed.

        Returns:
            "handled": answered, or nothing for the bot to do.
            "retry": Reddit error; leave it to be tried again later.
            "for_mods": not the bot's to answer, because a human mod has taken part
                in the thread, or it's a follow-up with no flairs in it.
        """
        await conversation.load()
        messages = conversation.messages
        if not messages:
            return "handled"

        requester = conversation.authors[0]
        last_message = messages[-1]

        if last_message.author == FLAIR_BOT_NAME:
            # Already answered; make sure it's out of the way.
            await conversation.archive()
            global_settings.rleb_log_info(
                f"[REDDIT] Skipping triflair conversation - {conversation.id}"
            )
            return "handled"

        if any(
            m.author != requester and m.author != FLAIR_BOT_NAME for m in messages
        ):
            # A human mod has taken part in this thread; leave it to them.
            return "for_mods"

        is_follow_up = any(m.author == FLAIR_BOT_NAME for m in messages)
        if is_follow_up and not re.findall(
            global_settings.flair_pattern, last_message.body_markdown
        ):
            return "for_mods"

        result = await self.handle_flair_request(
            requester, last_message.body_markdown
        )
        # If we got an error, leave it alone so it can be tried again later.
        if result["Message"] == "Reddit Error":
            return "retry"
        await conversation.reply(result["Message"])
        await conversation.archive()
        return "handled"

    async def check_flair_follow_ups(
        self, backoff: StreamBackoff | None = None
    ) -> None:
        """Process user replies in flair threads that are In Progress or Archived.

        Only the most recent FLAIR_FOLLOW_UP_SCAN_LIMIT threads in each folder are
        looked at, and only user replies from the last FLAIR_FOLLOW_UP_MAX_AGE.
        """
        backoff = backoff or StreamBackoff("check_flair_follow_ups")
        cutoff = datetime.now(timezone.utc) - FLAIR_FOLLOW_UP_MAX_AGE
        for state in ("inprogress", "archived"):
            async for conversation in self.subreddit.modmail.conversations(
                state=state, limit=FLAIR_FOLLOW_UP_SCAN_LIMIT
            ):
                if conversation is None:
                    break
                if not is_flair_request_subject(conversation.subject):
                    continue
                if not user_replied_last(conversation):
                    continue
                user_update = parse_reddit_time(conversation.last_user_update)
                if user_update is None or user_update < cutoff:
                    continue
                key = (conversation.id, conversation.last_user_update)
                if key in self.seen_flair_follow_ups:
                    continue

                await self._handle_item(
                    backoff, conversation, partial(self._handle_flair_follow_up, state)
                )

    async def _handle_flair_follow_up(
        self, state: str, conversation: ModmailConversation
    ) -> None:
        """Process one user reply in a flair thread outside the New folder."""
        global_settings.rleb_log_info(
            f"[REDDIT] Flair follow-up in {state} - {conversation.id}"
        )
        status = await self.process_flair_conversation(conversation)
        if status == "for_mods" and state == "archived":
            # Not the bot's to answer; bring it back so the mods see it.
            await conversation.unarchive()
        if status != "retry":
            self.seen_flair_follow_ups.add(
                (conversation.id, conversation.last_user_update)
            )

    async def handle_flair_request(
        self, user: asyncpraw.reddit.models.Redditor, body: str
    ):
        """Read, verify, and act of triflair messages.

        Args:
            user (praw.models.Redditor): Redditor requesting flair change.
            body (str): Text of user-sent message.
        """
        # mods can set it to anything so they can add text such as "moderator" to flair

        if user.name in list(map(lambda x: x.name, self.moderators)):
            status = await self.set_user_flair(user, body)
            if status == "retry":
                return {"Succeeded": False, "Message": "Reddit Error"}
            if status == "failed":
                return {"Succeeded": False, "Message": FLAIR_FAILED_MESSAGE}
            rleb_log_info(
                "REDDIT: Set mod flair for {0} to {1}".format(user.name, body)
            )
            result = {
                "Succeeded": True,
                "Message": f"I have successfully set your flairs to {body}",
            }
            return result
        else:
            triflairs = Data.singleton().read_triflairs()
            if triflairs:
                allowed = list(map(lambda x: x[0], triflairs))
            else:
                allowed = []

            # Creates a set based upon regex pattern matching.
            all_flairs = re.findall(global_settings.flair_pattern, body)
            requested_flairs = list(dict.fromkeys(all_flairs))

            # Creates a set for allowed flairs
            request_allowed = [f for f in requested_flairs if f in allowed]
            # Crease a set for flairs that are not allowed.
            request_not_allowed = [f for f in requested_flairs if f not in allowed]

            rleb_log_info(f"REDDIT: Flair request for u/{user.name}: {body}")
            rleb_log_info(f"REDDIT: Requested Flairs: {','.join(requested_flairs)}")
            rleb_log_info(f"REDDIT: Allowed Flairs: {','.join(request_allowed)}")
            rleb_log_info(
                f"REDDIT: Not allowed Flairs: {','.join(request_not_allowed)}"
            )

            result = {"Succeeded": True, "Message": ""}

            if len(requested_flairs) == 0:
                result["Succeeded"] = False
                result["Message"] = (
                    f'"{body}" wasn\'t formatted correctly!\n\nMake sure that you are using the correct format from the wiki: https://www.reddit.com/r/RocketLeagueEsports/wiki/flairs\n\nPlease send a new message after fixing the error.'
                )
            elif len(requested_flairs) > global_settings.number_of_allowed_flairs:
                result["Succeeded"] = False
                result["Message"] = (
                    f"I detected {len(requested_flairs)} flairs in this request, the current limit is {global_settings.number_of_allowed_flairs}!\n\nPlease send a new message after fixing the error."
                )
            elif len(request_not_allowed) > 0:
                result["Succeeded"] = False
                result["Message"] = (
                    f"The following flairs are not allowed: {','.join(request_not_allowed)}\n\nPlease send a new message after fixing the error.\n\nPlease note that flairs are case sensitive, so make sure you copy and paste from the wiki."
                )
            else:
                rleb_log_info(
                    f"REDDIT: Setting flair for {user.name} to {' '.join(request_allowed)}"
                )
                status = await self.set_user_flair(user, " ".join(request_allowed))
                if status == "retry":
                    result["Succeeded"] = False
                    result["Message"] = "Reddit Error"
                elif status == "failed":
                    result["Succeeded"] = False
                    result["Message"] = FLAIR_FAILED_MESSAGE
                else:
                    result["Message"] = (
                        f"I have successfully set your flairs to {','.join(request_allowed)}"
                    )

            if result["Message"] != "Reddit Error":
                result["Message"] += (
                    "\n\n(I'm a bot. Contact modmail to get in touch with a real person: https://reddit.com/message/compose?to=/r/RocketLeagueEsports"
                )

            return result

    async def set_user_flair(
        self, user: asyncpraw.reddit.models.Redditor, text: str
    ) -> str:
        """Set a user's flair, giving up after repeated or permanent errors.

        Returns:
            "ok": the flair was set.
            "retry": Reddit had a temporary problem; try the request again later.
            "failed": giving up. Either Reddit rejected the change (e.g. deleted
                account, flair text too long) or it kept failing; mods are told
                in the error log.
        """
        key = (user.name, text)
        try:
            await self.subreddit.flair.set(redditor=user, text=text, css_class="")
        except (
            prawcore.exceptions.TooManyRequests,
            prawcore.exceptions.ServerError,
            prawcore.exceptions.RequestException,
        ) as e:
            attempts = self.flair_attempts.get(key, 0) + 1
            if attempts >= FLAIR_MAX_ATTEMPTS:
                self.flair_attempts.pop(key, None)
                global_settings.rleb_log_error(
                    f"[REDDIT]: Gave up setting flair for u/{user.name} to '{text}' "
                    f"after {attempts} tries - {type(e).__name__}: {e}"
                )
                return "failed"
            self.flair_attempts[key] = attempts
            if isinstance(e, prawcore.exceptions.TooManyRequests):
                global_settings.rleb_log_error(f"[REDDIT]: set_user_flair() -> {e}")
                await asyncio.sleep(60 * 11)
            elif isinstance(e, prawcore.exceptions.ServerError):
                await asyncio.sleep(10)  # Reddit server borked, try again
            else:
                global_settings.rleb_log_error(f"[REDDIT]: set_user_flair() -> {e}")
                await asyncio.sleep(60)  # timeout error, wait awhile and try again
            return "retry"
        except Exception as e:
            # Not a temporary problem, so retrying won't help.
            self.flair_attempts.pop(key, None)
            global_settings.rleb_log_error(
                f"[REDDIT]: Couldn't set flair for u/{user.name} to '{text}' - "
                f"{type(e).__name__}: {e}"
            )
            return "failed"
        self.flair_attempts.pop(key, None)
        return "ok"

    async def get_from_modlog(self, action: str, limit: int):
        try:
            logs = []
            async for log in self.subreddit.mod.log(action=action, limit=limit):
                logs.append(log)
            return logs
        except prawcore.exceptions.TooManyRequests as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_from_modlog() -> {str(e)}")
            await asyncio.sleep(60 * 11)
        except prawcore.exceptions.ServerError:
            await asyncio.sleep(10)  # Reddit server borked, try again
            pass
        except prawcore.exceptions.RequestException as e:
            global_settings.rleb_log_error(f"[REDDIT]: get_from_modlog()) -> {str(e)}")
            await asyncio.sleep(60)  # timeout error, just wait awhile and try again
        except Exception as e:
            global_settings.rleb_log_error(f"[REDDIT]: epdate_submission - {str(e)}")
            global_settings.rleb_log_error(traceback.format_exc())
            global_settings.thread_crashes["asyncio"] += 1
            global_settings.last_datetime_crashed["asyncio"] = datetime.now()
        finally:
            return logs
