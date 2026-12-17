"""Which chat model the agent uses - chosen by LLM_MODEL in .env / the k8s Secret.

    LLM_MODEL=anthropic:claude-haiku-5-5    (default, all 4 scenarios tested with it; needs ANTHROPIC_API_KEY)
    LLM_MODEL=anthropic:claude-sonnet-5-5   (stronger)
    LLM_MODEL=anthropic:claude-opus-5-5     (strongest)
    LLM_MODEL=openai:<model>                (needs OPENAI_API_KEY)
    LLM_MODEL=litellm:<alias>               (the course's AI gateway from lesson 7,
                                             LITELLM_BASE_URL + LITELLM_API_KEY)
    LLM_MODEL=local:qwen3:14b               (local model in Ollama on this PC, OpenAI-compatible
                                             API at LOCAL_LLM_BASE_URL, default http://localhost:11434/v1)

Keys are only ever read from the environment - never written in code.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

load_dotenv()

DEFAULT_MODEL = "anthropic:claude-haiku-5-5"


def model_name() -> str:
    return os.environ.get("LLM_MODEL", DEFAULT_MODEL)


def get_model() -> BaseChatModel:
    name = model_name()
    if name.startswith("local:"):
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=name.split(":", 1)[1],
            base_url=os.environ.get("LOCAL_LLM_BASE_URL", "http://localhost:11434/v1"),
            api_key="ollama",  # Ollama ignores the key; not a secret
            max_tokens=16000,
            timeout=900,
        )
    if name.startswith("litellm:"):
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=name.split(":", 1)[1],
            base_url=os.environ.get("LITELLM_BASE_URL", "http://localhost:24000/v1"),
            api_key=os.environ.get("LITELLM_API_KEY", ""),
            timeout=600,
        )
    # max_tokens: room for one long draft_order call (30+ lines with reasons).
    return init_chat_model(name, max_tokens=16000, timeout=300, max_retries=3)
