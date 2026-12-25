"""
openrouter.py — Shared OpenRouter HTTP client and JSON extraction helpers.

All OpenRouter API calls run strictly on the backend so API keys are never
exposed to browser clients.
"""

from typing import Any, List
import json
import os
import re

from dotenv import load_dotenv
from fastapi import HTTPException
import httpx

load_dotenv()

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


def get_openrouter_config() -> tuple[str, str]:
    """Reads OpenRouter API key and model name from environment variables."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    model = os.getenv("OPENROUTER_MODEL", "openrouter/auto").strip() or "openrouter/auto"
    return api_key, model


async def chat_completion(
    messages: List[dict],
    *,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    timeout: float = 60.0,
) -> str:
    """Sends a chat completion request to OpenRouter and returns the text content."""
    api_key, model = get_openrouter_config()
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="OpenRouter API key is not configured on the server.",
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://assessiq.app",
        "X-Title": "AssessIQ",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(OPENROUTER_URL, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"AI service request failed: {str(exc)}",
        ) from exc

    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"AI service error: {response.status_code} — {response.text[:200]}",
        )

    data = response.json()
    try:
        return data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Unexpected response format from AI service.",
        ) from exc


def extract_json_payload(content: str, expected_type: type) -> Any:
    """Strips markdown fences and parses JSON matching `expected_type` (list or dict)."""
    cleaned = content.strip()
    if cleaned.startswith("```"):
        parts = cleaned.split("```")
        if len(parts) >= 2:
            cleaned = parts[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        pattern = r"\[[\s\S]*\]" if expected_type is list else r"\{[\s\S]*\}"
        match = re.search(pattern, cleaned)
        if not match:
            raise HTTPException(
                status_code=502,
                detail="AI returned invalid JSON. Please try again.",
            )
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"AI returned invalid JSON. Try again. Error: {str(exc)}",
            ) from exc

    if not isinstance(parsed, expected_type):
        raise HTTPException(
            status_code=502,
            detail=f"AI returned unexpected JSON structure (expected {expected_type.__name__}).",
        )
    return parsed
