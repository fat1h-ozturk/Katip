"""Groq speech recognition and recoverable, structured text formatting."""

import json
import math
import re
import time
from collections import Counter
from dataclasses import replace

import requests
from ..infrastructure.http_transport import HttpSession, current_job

from .common import publish_transcript, formatting_stage, http_status_message
from .groq_rate_limit import rate_limit_headers, retry_delay
from ..domain.models import DictationResult
from ..domain.errors import ProviderError, ConfigurationError
from ..diagnostics import Diagnostics
from ..config import normalize_vocabulary_aliases
from ..prompts import build_groq_formatter_prompt, build_whisper_prompt

GROQ_AUDIO_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
_MODEL_CAPABILITIES = {
    "qwen/qwen3.8-27b": (131072, True),
    "llama-3.3-70b-versatile": (131072, False),
}
_FAILURE_WARNING = "Metin düzenlenemedi; eksiksiz ham transkript korundu."


# Backwards-compatible name; all providers now share this result contract.
GroqResult = DictationResult

_LITERAL_RE = re.compile(
    r"```[^`]*(?:`(?!``)[^`]*)*```|`[^`\n]+`|https?://[^\s<>\"`]+"
    r"|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
    r"|\b[A-Z]{2,10}-[0-9]{2,12}\b", re.UNICODE
)


def compare_literals(raw: str, formatted: str) -> tuple[str, ...]:
    """Informational differences only; omission can be a valid correction/summary."""
    def extract(text):
        return Counter(match.group().rstrip(".,;!?") for match in _LITERAL_RE.finditer(text))
    before, after = extract(raw), extract(formatted)
    return tuple(f"{literal}: {before[literal]} → {after[literal]}"
                 for literal in sorted(before.keys() | after.keys())
                 if before[literal] != after[literal])


_WHISPER_PHANTOM_PHRASES = frozenset({
    "thank you",
    "thank you for watching",
    "thanks for watching",
    "thank you very much",
    "please subscribe",
    "subscribe",
    "subtitles by",
    "izlediginiz icin tesekkurler",
    "izlediğiniz için teşekkürler",
    "abone olmayı unutmayın",
    "altyazı m k",
    "you",
    "bye",
})


_TRAILING_SUBTITLE_RE = re.compile(
    r"(?:\s+|^)(?:altyazı\s+m\.?\s*k\.?|subtitles\s+by\s+[^\n.!?]+)[.!?]*\s*$",
    re.IGNORECASE | re.UNICODE,
)


def _strip_trailing_whisper_phantom(raw_text: str, segments: tuple[dict, ...]) -> str:
    """Strip common trailing YouTube subtitle stamps appended by Whisper on trailing silence."""
    text = (raw_text or "").strip()
    if not text:
        return text
    # 1. Strip trailing low-confidence phantom segment when real speech precedes it
    if len(segments) >= 2:
        last_seg = segments[-1]
        last_text = (last_seg.get("text") or "").strip()
        prob = last_seg.get("no_speech_prob")
        if (
            last_text
            and isinstance(prob, (int, float))
            and prob >= 0.45
            and _normalize_phrase(last_text) in _WHISPER_PHANTOM_PHRASES
            and text.endswith(last_text)
        ):
            trimmed = text[:-len(last_text)].rstrip()
            if trimmed:
                text = trimmed
    # 2. Strip unambiguous trailing subtitle credit stamp (e.g. "Altyazı M.K.")
    cleaned = _TRAILING_SUBTITLE_RE.sub("", text).strip()
    return cleaned if cleaned else text


def _normalize_phrase(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", (text or "").lower(), flags=re.UNICODE)
    return " ".join(cleaned.split())


def _is_whisper_hallucination(
    raw_text: str,
    segments: tuple[dict, ...],
    custom_vocabulary=(),
    vocabulary_aliases=None,
) -> bool:
    """Detect Whisper silence hallucinations using segment confidence and prompt-echo checks."""
    norm = _normalize_phrase(raw_text)
    if not norm:
        return True
    probs = [seg["no_speech_prob"] for seg in segments if isinstance(seg.get("no_speech_prob"), (int, float))]
    if not probs:
        return False
    # All segments overwhelmingly marked as non-speech
    if all(p >= 0.70 for p in probs):
        return True
    logprobs = [seg["avg_logprob"] for seg in segments if isinstance(seg.get("avg_logprob"), (int, float))]
    if logprobs and all(lp <= -1.0 for lp in logprobs) and all(p >= 0.25 for p in probs):
        return True
    if all(p >= 0.50 for p in probs) and logprobs and all(lp <= -0.85 for lp in logprobs):
        return True
    if all(p >= 0.25 for p in probs) and norm in _WHISPER_PHANTOM_PHRASES:
        return True
    if all(p >= 0.40 for p in probs):
        vocab_words = set()
        for term in list(custom_vocabulary or ()) + list((vocabulary_aliases or {}).values()):
            vocab_words.update(_normalize_phrase(term).split())
        words = norm.split()
        if words and vocab_words and all(word in vocab_words for word in words):
            return True
    return False


def _segments(value) -> tuple[dict, ...]:
    if not isinstance(value, list):
        return ()
    result = []
    for item in value:
        if not isinstance(item, dict):
            continue
        cleaned = {}
        for key in ("start", "end", "avg_logprob", "no_speech_prob", "compression_ratio"):
            number = item.get(key)
            if type(number) in (int, float):
                try:
                    if math.isfinite(number):
                        cleaned[key] = number
                except OverflowError:
                    pass
        if isinstance(item.get("text"), str):
            cleaned["text"] = item["text"]
        if cleaned:
            result.append(cleaned)
    return tuple(result)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_output(content):
    # ASVS 2.2.1: accept exactly the expected structure, including unique keys.
    if not isinstance(content, str):
        raise ValueError("invalid content")
    value = json.loads(content, object_pairs_hook=_unique_object)
    if not isinstance(value, dict) or set(value) != {"text"}:
        raise ValueError("invalid schema")
    if not isinstance(value["text"], str) or not value["text"].strip():
        raise ValueError("empty or invalid text")
    return value["text"]


class GroqService:
    def __init__(self, api_key: str, stt_model: str = "whisper-large-v3-turbo",
                 llm_model: str = "qwen/qwen3.8-27b"):
        self.diagnostics = Diagnostics()
        self.last_warning = ""
        self.api_key = api_key.strip() if api_key else ""
        self.stt_model = stt_model or "whisper-large-v3-turbo"
        self.llm_model = llm_model or "qwen/qwen3.8-27b"
        self._session = HttpSession()
        self._session.headers.update({"Authorization": f"Bearer {self.api_key}"})

    def _post(self, url, *, stage, **kwargs):
        # Only an explicit rejection (429) is safe to retry automatically.
        for attempt in range(2):
            response = self._session.post(url, **kwargs)
            if response.status_code != 429:
                return response
            headers = rate_limit_headers(getattr(response, "headers", {}))
            self.diagnostics.event("rate_limited", stage=stage, http_status=429, **headers)
            if attempt == 1:
                return response
            delay = retry_delay(headers)
            job = current_job()
            if job:
                job.check()
                if job.publish:
                    job.publish("rate_limit_wait", math.ceil(delay))
                # Keep cancellation/deadline responsive while waiting off the GUI thread.
                remaining = delay
                while remaining > 0:
                    interval = min(.1, remaining)
                    job.cancelled.wait(interval)
                    job.check()
                    remaining -= interval
            else:
                time.sleep(delay)

    def transcribe_and_format(self, audio_bytes: bytes, mode="dictation", custom_vocabulary=None,
                              language="tr", timeout=90, vocabulary_aliases=None) -> GroqResult:
        self.last_warning = ""
        if not self.api_key:
            raise ConfigurationError("Groq API anahtarı bulunamadı! Lütfen Ayarlar'dan API anahtarınızı girin.")
        start = time.monotonic()
        aliases = normalize_vocabulary_aliases(vocabulary_aliases or {})
        vocabulary = tuple(custom_vocabulary or ())
        prompt, omitted = build_whisper_prompt(vocabulary, aliases)
        data = {"model": self.stt_model, "response_format": "verbose_json", "temperature": "0.0"}
        lang = (language or "").strip().lower()
        if lang and lang != "auto":
            data["language"] = lang
        if prompt:
            data["prompt"] = prompt
        self.diagnostics.event("stt_started", stage="stt", audio_bytes=len(audio_bytes))
        try:
            response = self._post(GROQ_AUDIO_URL, stage="stt",
                files={"file": ("audio.wav", audio_bytes, "audio/wav")}, data=data, timeout=timeout)
        except requests.exceptions.Timeout:
            self.diagnostics.event("failed", stage="stt", code="NETWORK_TIMEOUT")
            raise ProviderError("NETWORK_TIMEOUT", "stt", "Ses tanıma zaman aşımı; kayıt korunuyor. Yeniden deneyebilir veya sesi kaydedebilirsiniz.") from None
        except requests.exceptions.RequestException:
            self.diagnostics.event("failed", stage="stt", code="NETWORK_CONNECTION")
            # ASVS 16.5.1: never expose raw exceptions containing keys or transcripts.
            raise ProviderError("NETWORK_CONNECTION", "stt", "Groq Whisper bağlantı hatası. Lütfen tekrar deneyin.") from None
        if response.status_code != 200:
            if response.status_code == 401:
                raise ProviderError("HTTP_ERROR", "stt", "Groq API anahtarı geçersiz veya iptal edilmiş (401). Ayarlar'dan güncelleyin.")
            if response.status_code == 413:
                raise ProviderError("HTTP_ERROR", "stt", "Ses dosyası Groq yükleme sınırını aşıyor (HTTP 413); kayıt korunuyor. Sesi kaydedebilirsiniz.")
            if response.status_code == 429:
                raise ProviderError("HTTP_ERROR", "stt", http_status_message("Groq Whisper", response))
            raise ProviderError("HTTP_ERROR", "stt", f"Groq Whisper Hatası (HTTP {response.status_code}). Lütfen tekrar deneyin.")
        try:
            body = response.json()
            raw = body["text"]
            if not isinstance(raw, str):
                raise ValueError("invalid text")
        except (ValueError, TypeError, KeyError):
            raise ProviderError("OUTPUT_INVALID", "stt", "Groq Whisper yanıtı ayrıştırılamadı.") from None
        segments = _segments(body.get("segments"))
        if _is_whisper_hallucination(raw, segments, vocabulary, aliases):
            self.diagnostics.event("failed", stage="stt", code="NO_SPEECH")
            raise ProviderError("NO_SPEECH", "stt", "Konuşma algılanamadı (sessizlik veya ortam gürültüsü).")

        # On low-confidence turbo transcripts, retry once with whisper-large-v3 if time permits.
        if self.stt_model == "whisper-large-v3-turbo":
            raw, segments = self._maybe_upgrade_low_confidence(
                audio_bytes, data, raw, segments, vocabulary, aliases, timeout
            )

        raw = _strip_trailing_whisper_phantom(raw, segments)
        publish_transcript(self, raw, mode, vocabulary, language, aliases)
        result = self.format_transcript(raw, mode, vocabulary, language, aliases, timeout,
                                        segments, omitted)
        return replace(result, latency=round(time.monotonic() - start, 2))

    @staticmethod
    def _mean_logprob(segments: tuple[dict, ...]):
        logprobs = [seg["avg_logprob"] for seg in segments if isinstance(seg.get("avg_logprob"), (int, float))]
        return (sum(logprobs) / len(logprobs)) if logprobs else None

    def _maybe_upgrade_low_confidence(
        self,
        audio_bytes: bytes,
        base_data: dict,
        raw: str,
        segments: tuple[dict, ...],
        vocabulary: tuple[str, ...],
        aliases: dict,
        timeout: int,
    ) -> tuple[str, tuple[dict, ...]]:
        base_lp = self._mean_logprob(segments)
        if base_lp is None or base_lp >= -0.65:
            return raw, segments
        job = current_job()
        if job and job.deadline and (job.deadline - time.monotonic()) < 15:
            return raw, segments
        upgrade_data = dict(base_data, model="whisper-large-v3")
        try:
            resp = self._post(
                GROQ_AUDIO_URL,
                stage="stt",
                files={"file": ("audio.wav", audio_bytes, "audio/wav")},
                data=upgrade_data,
                timeout=min(timeout, 30),
            )
            if resp.status_code != 200:
                return raw, segments
            up_body = resp.json()
            up_raw = up_body.get("text")
            if not isinstance(up_raw, str) or not up_raw.strip():
                return raw, segments
            up_segments = _segments(up_body.get("segments"))
            if _is_whisper_hallucination(up_raw, up_segments, vocabulary, aliases):
                return raw, segments
            up_lp = self._mean_logprob(up_segments)
            if up_lp is None or up_lp > base_lp:
                self.diagnostics.event("stt_upgraded", stage="stt", model="whisper-large-v3")
                return up_raw, up_segments
        except Exception:
            pass
        return raw, segments

    @formatting_stage
    def format_transcript(self, raw_transcript, mode="dictation", custom_vocabulary=None,
                          language="tr", vocabulary_aliases=None, timeout=90,
                          segments=(), omitted_stt_terms=0) -> GroqResult:
        start = time.monotonic()
        self.last_warning = ""
        aliases = normalize_vocabulary_aliases(vocabulary_aliases or {})
        vocabulary = tuple(custom_vocabulary or ())
        base = GroqResult(raw_transcript, None, 0, segments=_segments(list(segments)), mode=mode,
            language=language, custom_vocabulary=vocabulary, vocabulary_aliases=tuple(aliases.items()),
            llm_model=self.llm_model, stt_model=self.stt_model, omitted_stt_terms=omitted_stt_terms)
        omitted = 0
        failure_detail = ""
        try:
            if not self.api_key or not raw_transcript.strip():
                raise ValueError("empty input or key")
            budget = min(8192, max(2048, math.ceil(len(raw_transcript.encode("utf-8")) *
                         (1.25 if mode in ("email", "prompt") else 1)) + 128))
            context, strict = _MODEL_CAPABILITIES.get(self.llm_model, (32768, False))
            system = build_groq_formatter_prompt(mode)
            user = {"transcript": raw_transcript, "language": language,
                    "custom_vocabulary": list(vocabulary), "vocabulary_aliases": dict(aliases)}
            while True:
                serialized = json.dumps(user, ensure_ascii=False)
                # Byte estimate is deliberately conservative, not a tokenizer count.
                if len(system.encode("utf-8")) + len(serialized.encode("utf-8")) + budget + 512 <= context:
                    break
                if user["vocabulary_aliases"]:
                    user["vocabulary_aliases"].popitem()
                elif user["custom_vocabulary"]:
                    user["custom_vocabulary"].pop()
                else:
                    raise ValueError("context budget exceeded")
                omitted += 1
            response_format = {"type": "json_object"}
            if strict:
                response_format = {"type": "json_schema", "json_schema": {
                    "name": "formatted_transcript", "strict": True, "schema": {
                        "type": "object", "properties": {"text": {"type": "string"}},
                        "required": ["text"], "additionalProperties": False}}}
            payload = {"model": self.llm_model, "messages": [
                {"role": "system", "content": system}, {"role": "user", "content": serialized}],
                "temperature": 0.1, "max_tokens": budget, "response_format": response_format}
            if self.llm_model == "qwen/qwen3.8-27b":
                payload.update(reasoning_format="hidden", reasoning_effort="none")
            failure_detail = "Groq metin hizmetine bağlantı kurulamadı veya istek zaman aşımına uğradı."
            response = self._post(GROQ_CHAT_URL, stage="formatter", json=payload,
                timeout=min(90, timeout))
            if response.status_code != 200:
                # ASVS 16.5.1: report actionable status, never the private response body.
                failure_detail = {
                    401: "Groq API anahtarı geçersiz (HTTP 401).",
                    403: "Seçili metin modeline erişim reddedildi (HTTP 403).",
                    404: "Seçili metin modeli bulunamadı veya erişilemiyor (HTTP 404). Ayarlar'dan erişilebilir bir metin modeli seçin.",
                    429: "Groq metin isteği kullanım sınırına takıldı (HTTP 429). Daha sonra yeniden deneyin.",
                }.get(response.status_code, f"Groq metin isteği başarısız (HTTP {response.status_code}).")
                if response.status_code == 429:
                    failure_detail = http_status_message("Groq metin", response)
                raise ValueError("formatter HTTP error")
            failure_detail = "Groq metin yanıtının biçimi doğrulanamadı."
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") != "stop":
                failure_detail = "Groq metin yanıtı tamamlanmadan sona erdi."
                raise ValueError("incomplete formatter response")
            text = _parse_output(choice["message"]["content"])
            return replace(base, formatted_text=text, latency=round(time.monotonic() - start, 2),
                           omitted_formatter_terms=omitted, literal_changes=compare_literals(raw_transcript, text))
        except ProviderError:
            raise  # Cancellation and the job deadline are not formatter output failures.
        except Exception:
            # ASVS 16.5.2: preserve complete input without logging private response data.
            self.last_warning = f"{failure_detail} {_FAILURE_WARNING}".strip()
            return replace(base, latency=round(time.monotonic() - start, 2), warning=self.last_warning,
                           omitted_formatter_terms=omitted)
