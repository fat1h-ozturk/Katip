"""
AI Service providers for STT and LLM post-processing.
"""

_EXPORTS = {
    "GeminiService": (".gemini", "GeminiService"),
    "GroqService": (".groq", "GroqService"),
    "GroqResult": (".groq", "GroqResult"),
    "OpenAIService": (".openai", "OpenAIService"),
    "OpenAIResult": (".openai", "OpenAIResult"),
    "ClaudeService": (".claude", "ClaudeService"),
    "ClaudeResult": (".claude", "ClaudeResult"),
    "CodexService": (".codex", "CodexService"),
    "CodexResult": (".codex", "CodexResult"),
    "AntigravityService": (".antigravity", "AntigravityService"),
    "AntigravityResult": (".antigravity", "AntigravityResult"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    if name in _EXPORTS:
        import importlib
        mod_name, attr_name = _EXPORTS[name]
        module = importlib.import_module(mod_name, __name__)
        return getattr(module, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
