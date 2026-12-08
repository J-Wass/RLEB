import global_settings
import aiohttp
import asyncio

# Best free model on OpenRouter, with fallbacks in case it is rate-limited or retired.
# `openrouter/free` routes to any currently available free model as a last resort.
MODEL_ID = "nvidia/nemotron-3-ultra-550b-a55b:free"
FALLBACK_MODEL_IDS = ["google/gemma-4-31b-it:free", "openrouter/free"]


async def ask_claude(message: str) -> str:
    """
    Send a message to a free OpenRouter model and return the response text.
    Args:
        message (str): The user's question or prompt.
    Returns:
        str: The model's response.
    """
    api_key = getattr(global_settings, "OPENROUTER_API_KEY", None)
    if not api_key or api_key == "None":
        raise RuntimeError(
            "OpenRouter API key not found in global_settings.OPENROUTER_API_KEY"
        )

    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "models": [MODEL_ID, *FALLBACK_MODEL_IDS],
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": message}],
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"OpenRouter API error: {resp.status} {text}")
            data = await resp.json()
            if "error" in data:
                raise RuntimeError(f"OpenRouter API error: {data['error']}")
            content = data["choices"][0]["message"].get("content") or ""
            return content.strip()
