# Utilities file. Houses methods that are used throughout rleb.
import configparser
import threading
import time
from typing import Dict, Any, Optional
import json
from datetime import datetime
from threading import Lock, Timer
import os
from typing import TYPE_CHECKING
from sys import platform
import discord

from data_bridge import AutoUpdate, Data, Remindme

config = configparser.ConfigParser(interpolation=None)
if os.path.exists("rleb_secrets.ini"):
    config.read("rleb_secrets.ini")
else:
    config.read("rleb_secrets_sample.ini")

# OS
ENVIRONMENT_DICT = {
    "aix": "aix",
    "linux": "linux",
    "win32": "windows",
    "cygwin": "cygwin",
    "darwin": "mac",
}

RUNNING_ENVIRONMENT = ENVIRONMENT_DICT[platform]

RUNNING_MODE = os.environ.get("RUNNING_MODE") or config["General"]["RUNNING_MODE"]

# CORE
health_enabled = True
task_alerts_enabled = True
health_check_startup_latency = 10  # seconds to wait before health thread starts
task_alerts_startup_latency = 10  # seconds to wait before task alert thread starts
queues: dict[str, Any] = {}  # Global queue dictionary for various things in RLEB.
asyncio_health_check_enabled = True
thread_health_check_enabled = True
task_alert_check_enabled = True

# Mapping of each asyncio task to the last time it sent a heartbeat out. Used to determine if an asyncio task has crashed.
asyncio_threads_heartbeats = {
    "submissions": datetime.now(),
    "modmail": datetime.now(),
    "verified_comments": datetime.now(),
    "modqueue": datetime.now(),
    "inbox": datetime.now(),
    "auto_update": datetime.now(),
    "remindme": datetime.now(),
    "health": datetime.now(),
    "task_alerts": datetime.now(),
}

# List of threads to check for heartbeat in health check.
# All monitoring is now asyncio, so no threads to check
threads_to_check: set[str] = set()

# Mapping of each thread to the last time it sent a heartbeat out. Used to determine if a thread has crashed.
threads_heartbeats: dict[str, datetime] = {}

# seconds until an asyncio_thread is considered timed-out.
asyncio_timeout = 60 * 5
thread_timeout = 60 * 15

# The number of times a thread or asyncio thread crashed and had to be restarted.
thread_crashes = {"asyncio": 0, "thread": 0}

# The last time a thread or asyncio thread crashed and had to be restarted. Used for logging.
last_datetime_crashed: Dict[str, datetime | None] = {"asyncio": None, "thread": None}

# Discord client reference for direct communication (set by discord_bridge on startup)
discord_client: Optional[discord.Client] = None

# Type checking for RedditBridge to avoid circular imports
if TYPE_CHECKING:
    from reddit_bridge import RedditBridge
# Reddit bridge reference for direct communication (set by discord_bridge on startup)
reddit_bridge: Optional["RedditBridge"] = None

# Mapping of auto_update_ids to autoupdates.
auto_updates: Dict[int, AutoUpdate] = {}

# The number of times the auto update thread didn't find anything to autoupdate.
auto_update_empties = 0

# Caches reddit markdown for liqui url -> markdown.
auto_update_markdown: Dict[str, str] = {}


def refresh_remindmes() -> None:
    """No-op: Remindmes are now checked by the check_remindmes() asyncio loop in discord_bridge.py."""
    pass


def refresh_autoupdates() -> bool:
    """
    Loads !autoupdate tasks from db.

    Returns True if any autoupdates were found.
    """
    # Delete old auto updates.
    auto_updates.clear()

    # Create fresh auto updates from db.
    autoupdates = Data.singleton().read_all_auto_updates()
    for autoupdate in autoupdates:
        auto_updates[autoupdate.auto_update_id] = autoupdate

    return len(autoupdates) > 0


# REDDIT
reddit_enabled = True
target_sub = "rocketleagueesports" if RUNNING_MODE == "production" else "rlcsnewstest"

read_new_submissions_enabled = True
read_new_verified_comments_enabled = True
monitor_subreddit_enabled = True
monitor_modmail_enabled = True
monitor_modlog_enabled = True
filtered_mod_log = [
    "tweet_widget"
]  # list of mods who shouldn't show up in discord #mod-log channel
allowed_mod_actions = [
    "approvecomment",
    "removecomment",
    "approvelink",
    "removelink",
    "create_scheduled_post",
    "edit_scheduled_post",
]  # list of mod actions which should show up in discord #mod-log channgel

flair_pattern = r"\:\w+\:"
number_of_allowed_flairs = 3  # the number of allowed user flairs on the sub

modmail_polling_interval_seconds = 10
thread_restart_interval_seconds = 30

# MODQUEUE MONITORING
MODQUEUE_ALERT_THRESHOLD = 6  # number of items in modqueue before alerting
MODQUEUE_CHECK_INTERVAL = 60  # seconds between modqueue checks (1 minute)
MODQUEUE_ALERT_COOLDOWN = 2 * 60 * 60  # seconds before re-alerting (2 hours)

# GOOGLE
GOOGLE_CALENDAR_ID = os.environ.get("CALENDAR_ID") or config["Google"]["CALENDAR_ID"]
GOOGLE_CREDENTIALS_JSON = (
    os.environ.get("GOOGLE_CREDENTIALS_JSON")
    or config.get("Google", "GOOGLE_CREDENTIALS_JSON", raw=True)
).replace("\\\\n", "\\n")
SHEETS_ID = os.environ.get("SHEETS_ID") or config["Google"]["SHEETS_ID"]

weekly_schedule_sheets_range = (
    "Current Week!5:11" if RUNNING_MODE == "production" else "Dev!5:11"
)

# DISCORD
discord_enabled = True
discord_check_new_submission_enabled = True
discord_check_new_modmail_enabled = True
discord_check_new_alerts_enabled = True
discord_check_direct_messages_enabled = True
discord_check_new_thread_creation_enabled = True
discord_check_new_verified_comments_enabled = True

TOKEN = os.environ.get("DISCORD_TOKEN") or config["Discord"]["DISCORD_TOKEN"]
NEW_POSTS_CHANNEL_ID = int(
    os.environ.get("NEW_POSTS_CHANNEL_ID") or config["Discord"]["NEW_POSTS_CHANNEL_ID"]  # type: ignore
)
MODMAIL_CHANNEL_ID = int(
    os.environ.get("MODMAIL_CHANNEL_ID") or config["Discord"]["MODMAIL_CHANNEL_ID"]  # type: ignore
)
BOT_COMMANDS_CHANNEL_ID = int(
    os.environ.get("BOT_COMMANDS_CHANNEL_ID")
    or config["Discord"]["BOT_COMMANDS_CHANNEL_ID"]  # type: ignore
)
SCHEDULE_CHAT_CHANNEL_ID = int(
    os.environ.get("SCHEDULE_CHAT_CHANNEL_ID")
    or config["Discord"]["SCHEDULE_CHAT_CHANNEL_ID"]  # type: ignore
)
ROSTER_NEWS_CHANNEL_ID = int(
    os.environ.get("ROSTER_NEWS_CHANNEL_ID")
    or config["Discord"]["ROSTER_NEWS_CHANNEL_ID"]  # type: ignore
)
MODLOG_CHANNEL_ID = int(
    os.environ.get("MODLOG_CHANNEL_ID") or config["Discord"]["MODLOG_CHANNEL_ID"]  # type: ignore
)
THREAD_CREATION_CHANNEL_ID = int(
    os.environ.get("THREAD_CREATION_CHANNEL_ID")
    or config["Discord"]["THREAD_CREATION_CHANNEL_ID"]  # type: ignore
)
VERIFIED_COMMENTS_CHANNEL_ID = int(
    os.environ.get("VERIFIED_COMMENTS_CHANNEL_ID")
    or config["Discord"]["VERIFIED_COMMENTS_CHANNEL_ID"]  # type: ignore
)
MODERATION_CHANNEL_ID = int(
    os.environ.get("MODERATION_CHANNEL_ID")
    or config["Discord"]["MODERATION_CHANNEL_ID"]  # type: ignore
)
BOT_LOGS_CHANNEL_ID = int(
    os.environ.get("BOT_LOGS_CHANNEL_ID") or config["Discord"]["BOT_LOGS_CHANNEL_ID"]  # type: ignore
)
MODQUEUE_CHANNEL_ID = int(
    os.environ.get("MODQUEUE_CHANNEL_ID")
    or config.get("Discord", "MODQUEUE_CHANNEL_ID", fallback=MODERATION_CHANNEL_ID)  # type: ignore
)
MODQUEUE_PING_ROLE_ID = int(
    os.environ.get("MODQUE_PING_ROLE_ID")
    or config.get("Discord", "MODQUE_PING_ROLE_ID", fallback=1465484624678617269)  # type: ignore
)
MODQUEUE_OFFLINE_PING_ROLE_ID = int(
    os.environ.get("MOQUE_OFFLINE_PING_ROLE_ID")
    or config.get("Discord", "MOQUE_OFFLINE_PING_ROLE_ID", fallback=1531763699013128399)  # type: ignore
)

verified_needle = "verified"

# reroute testing pings to bot_commands
if RUNNING_MODE == "local":
    SCHEDULE_CHAT_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    THREAD_CREATION_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    MODMAIL_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    NEW_POSTS_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    MODLOG_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    MODERATION_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    MODQUEUE_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    ROSTER_NEWS_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID
    # BOT_LOGS_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID


colors = [
    0x2644CE,
    0x000000,
    0xDC143C,
    0xFFFFFF,
    0x6FFF79,
    0xFF8C69,
    0xFE59C2,
    0x32CD32,
]
developer_name = "Voices"
developer_discriminator = "6380"
hooks = [
    "Hot and ready",
    "Fresh outa the oven",
    "This one was made with love",
    "Enjoy",
    "Congrats, you won a prize",
    "This is my greatest work yet",
    "I promise this isn't a virus",
    "This message will self distruct in 2 minutes",
    "I made this one without even trying",
]
greetings = ["Incoming!", "Why hello there.", "Hola, amigo", "Bonjour, mon ami"]
success_emojis = ["🥳", "💪", "✅", "🔥", "🚀", "💯", "🌟", "🏆", "🆒"]
verified_moderators = json.loads(
    os.environ.get("VERIFIED_MODERATORS")
    or config.get("Discord", "VERIFIED_MODERATORS", raw=True)  # type: ignore
)
moderator_emails = json.loads(
    os.environ.get("MODERATOR_EMAILS")
    or config.get("Discord", "MODERATOR_EMAILS", raw=True)  # type: ignore
)

# Mapping of discord staff usernames to their ids
user_names_to_ids: dict[str, int] = {}


def refresh_discord_username_id_mapping(channel: discord.TextChannel) -> None:
    """Refreshes user_names_to_ids mapping.

    Args:
        channel (discord.channel.TextChannel): Discord channel to make mapping from.
    """
    user_mappings: dict[str, int] = {}
    for m in channel.members:
        user_mappings[m.name.lower() + "#" + m.discriminator] = m.id
    user_names_to_ids = user_mappings


def is_discord_mod(user: discord.Member) -> bool:
    """Returns true if the discord user is a verified moderator."""
    if user.discriminator == "0":
        username = user.name.lower()
    else:
        username = user.name.lower() + "#" + user.discriminator
    return username in verified_moderators


discord_async_interval_seconds = 20

# MONITORING

enable_direct_channel_messages = (
    True  # whether rleb_stdout should send messages directly to channels
)

logging_enabled = True


def flush_memory_log() -> None:
    """Write all logs from memory to db."""
    if RUNNING_MODE == "local":
        return
    Data.singleton().write_to_logs(memory_log)
    memory_log.clear()


# list of tuples (datetime, message)
memory_log: list[tuple[datetime, str]] = []

# Queue for error messages to send to Discord #bot-logs channel
error_log_queue: list[str] = []


def _rleb_log(message: str, should_flush: bool = False) -> None:
    """Log a message to memory. If `should_flush` is True or memory is too full, the logs will be sent to db."""
    print(f"{datetime.now()} - {message}")
    if not logging_enabled:
        return
    memory_log.append((datetime.now(), message))
    if len(memory_log) > 10 or should_flush:
        flush_memory_log()


def rleb_log_info(message: str, should_flush: bool = False) -> None:
    """Log an informative message. If `should_flush` is True or memory is too full, the logs will be sent to db."""
    _rleb_log("INFO: {0}".format(message), should_flush=should_flush)


def rleb_log_warning(message: str) -> None:
    """Log a warning. Unlike errors, warnings aren't sent to Discord."""
    _rleb_log("WARNING: {0}".format(message))


def rleb_log_error(message: str) -> None:
    """Log an error message."""
    _rleb_log("ERROR: {0}".format(message), should_flush=True)
    # Queue error for Discord #bot-logs channel
    error_log_queue.append(message)


# DATES
MONTHS = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sept",
    "Oct",
    "Nov",
    "Dec",
]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def calculateTime(start: datetime, level: int = 3) -> str:
    duration = datetime.now() - start
    seconds = duration.total_seconds()
    hours = round(seconds // 3600)
    minutes = round((seconds % 3600) // 60)
    seconds = round(seconds % 60)
    if level == 1:
        return f"{seconds:02d}"
    elif level == 2:
        return f"{minutes:02d}:{seconds:02d}"
    else:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


# PASTEBIN
PASTEBIN_API_KEY = (
    os.environ.get("PASTEBIN_API_KEY") or config["Pastebin"]["PASTEBIN_API_KEY"]
)
PASTEBIN_API_USER_KEY = (
    os.environ.get("PASTEBIN_API_USER_KEY")
    or config["Pastebin"]["PASTEBIN_API_USER_KEY"]
)
PASTEBIN_USER_NAME = (
    os.environ.get("PASTEBIN_USER_NAME") or config["Pastebin"]["PASTEBIN_USER_NAME"]
)
PASTEBIN_USER_PASS = (
    os.environ.get("PASTEBIN_USER_PASS") or config["Pastebin"]["PASTEBIN_USER_PASS"]
)
PASTEEE_APP_KEY = (
    os.environ.get("PASTEEE_APP_KEY") or config["Pastebin"]["PASTEEE_APP_KEY"]
)

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY") or config.get(
    "LLM", "OPENROUTER_API_KEY", fallback="None"
)
