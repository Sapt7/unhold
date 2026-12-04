"""Configuration for Google ADK agents and Gemini Live API."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

ADK_APP_NAME = "unstop_voice_agents"
ADK_TEXT_MODEL = os.getenv("ADK_TEXT_MODEL", "gemini-3.5-flash-lite")
ADK_LIVE_MODEL = os.getenv(
    "ADK_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-09-2025"
)


def get_gemini_api_key() -> str | None:
    key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if key and not os.getenv("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = key
    return key or None


def has_gemini_api_key() -> bool:
    return bool(get_gemini_api_key())
