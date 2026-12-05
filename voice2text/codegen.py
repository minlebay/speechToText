"""Генерация кода по голосовой инструкции для режима кода.

Gemini принимает аудио напрямую: модель слышит инструкцию и сразу генерирует
код. Остальные провайдеры работают только с текстом, поэтому приложение
сначала распознаёт инструкцию текущим движком, а затем отправляет транскрипт
выбранной модели.
"""

import json
import logging
import urllib.error
import urllib.request

from voice2text.secrets import (
    ANTHROPIC_API_KEY,
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    OPENAI_API_KEY,
)

log = logging.getLogger(__name__)

CODE_PROVIDERS = ("gemini", "openai", "anthropic", "deepseek")

PROVIDER_LABELS = {
    "gemini": "Gemini",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "deepseek": "DeepSeek",
}

PROVIDER_DEFAULT_MODELS = {
    "gemini": "gemini-3.8-flash",
    "openai": "gpt-5.5",
    "anthropic": "claude-sonnet-5-5",
    "deepseek": "deepseek-v4-pro",
}

PROVIDER_MODELS = {
    "gemini": [
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-1.5-flash",
        "gemini-1.5-pro",
    ],
    "openai": [
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.1",
        "gpt-5",
        "gpt-4.1",
        "gpt-4o",
    ],
    "anthropic": [
        "claude-sonnet-5-5",
        "claude-opus-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-1",
    ],
    "deepseek": [
        "deepseek-v4-pro",
        "deepseek-flash",
        "deepseek-chat",
        "deepseek-reasoner",
    ],
}

PROVIDER_KEY_SECRETS = {
    "gemini": GEMINI_API_KEY,
    "openai": OPENAI_API_KEY,
    "anthropic": ANTHROPIC_API_KEY,
    "deepseek": DEEPSEEK_API_KEY,
}

CODE_SYSTEM_PROMPT = (
    "You are a coding assistant. The user dictates a coding instruction out loud. "
    "Identify the target programming language or SQL dialect from the instruction. "
    "If none is stated explicitly, infer the most fitting one from context "
    "(for example, SQL for database queries). "
    "Generate only the code that implements what was asked, in that language. "
    "Output raw code only: no markdown code fences, no explanations, and no comments "
    "about which language was used."
)


def default_model(provider):
    return PROVIDER_DEFAULT_MODELS.get(provider, PROVIDER_DEFAULT_MODELS["gemini"])


def strip_code_fences(text):
    """Убирает markdown-обёртку, если модель всё-таки добавила её."""
    text = (text or "").strip()
    if text.startswith("```"):
        newline = text.find("\n")
        text = "" if newline < 0 else text[newline + 1:]
    stripped = text.rstrip()
    if stripped.endswith("```"):
        text = stripped[:-3]
    return text.strip()


def _context_block(context_code):
    if not context_code.strip():
        return ""
    return (
        "The user currently has the following text/code selected in their editor. "
        "It is the context the spoken instruction refers to (for example, a variable "
        "or collection name, or a code snippet to refactor). Reuse its exact names, "
        "types and style where relevant; incorporate it into the generated code as "
        "implied by the instruction, but do not repeat it verbatim unless the "
        "instruction asks for that.\n"
        f"Selected context:\n{context_code.strip()}\n\n"
    )


def _audio_prompt(context_code):
    return (
        f"{_context_block(context_code)}"
        "The audio is a spoken coding instruction, usually in English and possibly "
        "mixed with technical terms from other languages. "
        f"{CODE_SYSTEM_PROMPT}"
    )


def _text_prompt(instruction, context_code):
    return (
        f"{_context_block(context_code)}"
        "Spoken instruction transcript:\n"
        f"{instruction.strip()}"
    )


def _post_json(url, payload, headers, timeout=90):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Не удалось подключиться: {e.reason}") from e


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict)
        )
    return str(content or "")


def _finish(result, label):
    result = strip_code_fences(result)
    if not result:
        raise RuntimeError(f"{label} вернул пустой ответ")
    log.info("%s: код сгенерирован (%d символов)", label, len(result))
    return result


def generate_code_from_audio(audio_wav, api_key, model, context_code=""):
    """Gemini: аудио уходит в модель напрямую, без промежуточной транскрипции."""
    try:
        from google import genai
        from google.genai import types

        log.info(
            "Gemini code-mode: %d байт, модель=%s, контекст=%d символов",
            len(audio_wav), model, len(context_code),
        )
        client = genai.Client(api_key=api_key)
        audio_part = types.Part.from_bytes(data=audio_wav, mime_type="audio/wav")

        gen_config = None
        if "2.5" in model or "3.5" in model:
            gen_config = types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            )

        response = client.models.generate_content(
            model=model,
            contents=[_audio_prompt(context_code), audio_part],
            config=gen_config,
        )
        return _finish(response.text or "", "Gemini")
    except Exception as e:
        log.error("Ошибка Gemini code-mode: %s", e)
        raise RuntimeError(f"Ошибка генерации кода: {e}") from e


def generate_code_from_text(instruction, provider, api_key, model, context_code=""):
    """Генерирует код по уже распознанной инструкции."""
    instruction = (instruction or "").strip()
    if not instruction:
        raise RuntimeError("Пустая инструкция: не удалось распознать речь")

    if provider == "gemini":
        return _gemini_text(instruction, api_key, model, context_code)
    if provider == "openai":
        return _openai_responses(instruction, api_key, model, context_code)
    if provider == "deepseek":
        return _openai_compatible(
            instruction, api_key, model, context_code,
            url="https://api.deepseek.com/chat/completions",
            label="DeepSeek",
        )
    if provider == "anthropic":
        return _anthropic(instruction, api_key, model, context_code)
    raise ValueError(f"Неизвестный провайдер режима кода: {provider}")


def _gemini_text(instruction, api_key, model, context_code):
    try:
        from google import genai

        log.info("Gemini code-mode (текст): модель=%s", model)
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model,
            contents=[CODE_SYSTEM_PROMPT, _text_prompt(instruction, context_code)],
        )
        return _finish(response.text or "", "Gemini")
    except Exception as e:
        log.error("Ошибка Gemini code-mode: %s", e)
        raise RuntimeError(f"Ошибка генерации кода: {e}") from e


def _openai_responses(instruction, api_key, model, context_code):
    payload = {
        "model": model,
        "instructions": CODE_SYSTEM_PROMPT,
        "input": _text_prompt(instruction, context_code),
        "max_output_tokens": 8192,
    }
    log.info("OpenAI code-mode: модель=%s", model)
    data = _post_json(
        "https://api.openai.com/v1/responses",
        payload,
        {"Authorization": f"Bearer {api_key}"},
    )

    if isinstance(data.get("output_text"), str):
        return _finish(data["output_text"], "OpenAI")

    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                parts.append(block.get("text", ""))
    return _finish("".join(parts), "OpenAI")


def _openai_compatible(instruction, api_key, model, context_code, url, label):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": CODE_SYSTEM_PROMPT},
            {"role": "user", "content": _text_prompt(instruction, context_code)},
        ],
        "max_tokens": 8192,
        "stream": False,
    }
    log.info("%s code-mode: модель=%s", label, model)
    data = _post_json(url, payload, {"Authorization": f"Bearer {api_key}"})
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"{label}: неожиданный ответ API: {str(data)[:300]}") from e
    return _finish(_content_text(content), label)


def _anthropic(instruction, api_key, model, context_code):
    payload = {
        "model": model,
        "max_tokens": 8192,
        "system": CODE_SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": _text_prompt(instruction, context_code)},
        ],
    }
    log.info("Anthropic code-mode: модель=%s", model)
    data = _post_json(
        "https://api.anthropic.com/v1/messages",
        payload,
        {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
    )
    blocks = data.get("content") or []
    result = "".join(
        block.get("text", "")
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
    return _finish(result, "Anthropic")
