import time

import global_settings
import aiohttp

# Best free model on OpenRouter, with fallbacks in case it is rate-limited or retired.
# `openrouter/free` routes to any currently available free model as a last resort.
MODEL_ID = "nvidia/nemotron-3-ultra-550b-a55b:free"
FALLBACK_MODEL_IDS = ["google/gemma-4-31b-it:free", "openrouter/free"]

# How many past exchanges (question + answer) to remember per conversation.
MAX_HISTORY_EXCHANGES = 10
# Forget a conversation after this long with no new messages.
HISTORY_IDLE_SECONDS = 30 * 60

SYSTEM_PROMPT = (
    "You are RLEB, a bot in the r/RocketLeagueEsports Discord server. "
    "Several people may talk to you in the same conversation; each of their "
    "messages starts with their name, like 'name: message'."
)

# conversation id -> (last activity time, [message dicts, oldest first])
_histories: dict[object, tuple[float, list[dict[str, str]]]] = {}


def get_history(conversation_id: object) -> list[dict[str, str]]:
    """Return the remembered messages for a conversation, dropping it if idle."""
    entry = _histories.get(conversation_id)
    if entry is None:
        return []
    last_activity, messages = entry
    if time.monotonic() - last_activity > HISTORY_IDLE_SECONDS:
        del _histories[conversation_id]
        return []
    return list(messages)


def reset_history(conversation_id: object) -> None:
    """Forget a conversation."""
    _histories.pop(conversation_id, None)


def _remember(conversation_id: object, user_turn: dict, assistant_turn: dict) -> None:
    messages = get_history(conversation_id) + [user_turn, assistant_turn]
    _histories[conversation_id] = (
        time.monotonic(),
        messages[-2 * MAX_HISTORY_EXCHANGES :],
    )


async def ask_claude(
    message: str, conversation_id: object = None, author: str | None = None
) -> str:
    """
    Send a message to a free OpenRouter model and return the response text.
    Args:
        message (str): The user's question or prompt.
        conversation_id: Key for the conversation to continue (e.g. a Discord
            channel id). None means a one-off question with no history.
        author (str): Name of the person asking, so the model can tell people apart.
    Returns:
        str: The model's response.
    """
    api_key = getattr(global_settings, "OPENROUTER_API_KEY", None)
    if not api_key or api_key == "None":
        raise RuntimeError(
            "OpenRouter API key not found in global_settings.OPENROUTER_API_KEY"
        )

    user_turn = {
        "role": "user",
        "content": f"{author}: {message}" if author else message,
    }
    history = get_history(conversation_id) if conversation_id is not None else []

    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "models": [MODEL_ID, *FALLBACK_MODEL_IDS],
        "max_tokens": 1024,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            *history,
            user_turn,
        ],
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"OpenRouter API error: {resp.status} {text}")
            data = await resp.json()
            if "error" in data:
                raise RuntimeError(f"OpenRouter API error: {data['error']}")
            content = (data["choices"][0]["message"].get("content") or "").strip()

    # Only remember exchanges that got an answer.
    if conversation_id is not None and content:
        _remember(
            conversation_id, user_turn, {"role": "assistant", "content": content}
        )
    return content
