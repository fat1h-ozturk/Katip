"""
Main Application Coordinator for Katip.
Connects Audio, AI Services, Text Injector, System Tray, Floating Pill, and Hotkeys.
"""

from __future__ import annotations

import ctypes
import gc
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Optional
from PySide6.QtCore import QIODevice, QObject, QSaveFile, Signal, QTimer, Qt
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                              QPushButton, QSystemTrayIcon, QTabWidget, QTextEdit, QVBoxLayout)

from .application.session import JobEvent, SessionController, State
from .domain.models import CAPABILITIES, DictationResult
from .domain.errors import ProviderError
from .diagnostics import Diagnostics, diagnostic_logger, install_crash_reporting, record_app_start
from .audio import AudioRecorder
from .config import ConfigManager, DEFAULT_GEMINI_MODEL
from .hotkey import HotkeyManager
from .injector import TextInjector
from .sound import SoundPlayer
from .ui.overlay_controller import LayerOverlayController
from .ui.pill import FloatingPill
from .ui.tray import TrayIcon

if TYPE_CHECKING:
    from .services.antigravity import AntigravityService
    from .services.claude import ClaudeService
    from .services.codex import CodexService
    from .services.gemini import GeminiService
    from .services.groq import GroqService
    from .services.openai import OpenAIService
    from .ui.settings import SettingsDialog

class WorkerSignals(QObject):
    """Thread-safe signals for background transcription, injection, and IPC events."""
    trigger_received = Signal(str, str)
    hotkey_health = Signal(str)
    work_event = Signal(object)
    level_changed = Signal(float)
    processing_done = Signal(str, float)
    processing_error = Signal(str)
    processing_ready = Signal(str)
    reformat_done = Signal(object, object)
    capture_error = Signal(str, str)
    toggle_received = Signal()
    start_received = Signal()
    stop_received = Signal()
    notify_received = Signal()
    settings_received = Signal()
    update_available = Signal(str, str)
    update_check_status = Signal(str)
    notice = Signal(str)

class KatipApp:
    """The central Katip application."""

    def __init__(self, q_app: QApplication, config=None):
        self.q_app = q_app
        from .config import CONFIG_FILE
        from .infrastructure.secrets import SecretStore
        self.config = config if config is not None else ConfigManager(
            secret_store=SecretStore(CONFIG_FILE),
            lazy_secrets=True,
        )
        self.session = SessionController()
        from . import __version__
        log_directory = self.config.config_file.parent
        self.diagnostics = Diagnostics(logger=diagnostic_logger(log_directory))
        self._capture_job_id = None
        self._target = None
        self.pending_audio = b""
        self.last_text = ""
        self.last_groq_result: Optional[DictationResult] = None
        self.last_error = ""
        self._processing_thread = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="katip-job")

        # Thread-safe Qt signal bridge
        self.signals = WorkerSignals()
        self.signals.work_event.connect(self._on_work_event)
        self.signals.trigger_received.connect(self._handle_trigger)
        self.signals.hotkey_health.connect(self._on_hotkey_health)
        self.signals.level_changed.connect(self._on_audio_level)
        self.signals.processing_done.connect(self._on_processing_success)
        self.signals.processing_error.connect(self._on_processing_error)
        self.signals.processing_ready.connect(self._on_processing_ready)
        self.signals.reformat_done.connect(self._on_reformat_done)
        self.signals.capture_error.connect(self._on_capture_error)
        self.signals.toggle_received.connect(self.toggle_recording)
        self.signals.start_received.connect(self.start_recording)
        self.signals.stop_received.connect(self.stop_recording_and_process)
        self.signals.notify_received.connect(self._on_notify_running)
        self.signals.settings_received.connect(self.open_settings)
        self.signals.update_available.connect(self._on_update_available)
        self.signals.update_check_status.connect(self._on_update_check_status)
        self.signals.notice.connect(self._notify_recovery)
        self.update_toast = None
        self._update_toast_token = 0
        self._notified_secret_error = ""
        self._pending_update_click_url: Optional[str] = None
        self._notified_update_version: Optional[str] = None
        self._update_check_in_progress = False

        # Core Engines
        self.sound = SoundPlayer(enabled=self.config.get("sound_effects", True))
        self.injector = TextInjector(
            restore_clipboard=self.config.get("restore_clipboard", False),
            terminal_paste_mode=self.config.get("terminal_paste_mode", False)
        )
        self.recorder = self._new_recorder()

        # The Qt indicator is always available; optional layer-shell starts only
        # through its checked helper protocol and falls back to Qt.
        self.pill = LayerOverlayController(fallback=FloatingPill())
        self.pill.clicked.connect(self.toggle_recording)
        self.pill.set_mode(self.config.get("mode", "dictation"))

        self.tray = TrayIcon()
        self.tray.set_active_mode(self.config.get("mode", "dictation"))
        self.tray.mode_changed.connect(self._on_mode_changed)
        self.tray.toggle_requested.connect(lambda: self.toggle_recording("tray"))
        self.tray.settings_requested.connect(self.open_settings)
        self.tray.quit_requested.connect(self.quit)
        self.tray.cancel_requested.connect(self.cancel_processing)
        self.tray.result_requested.connect(self.show_last_result)
        self.tray.update_check_requested.connect(lambda: self._check_for_updates(manual=True))
        self.tray.messageClicked.connect(self._on_tray_message_clicked)
        self.tray.show()

        self.settings_dialog: Optional[SettingsDialog] = None

        # Hotkey & IPC listener
        self.hotkey_mgr = HotkeyManager(
            hotkey_str=self.config.get("hotkey", "Ctrl+Alt+Space"),
            trigger_mode=self.config.get("trigger_mode", "toggle"),
            on_toggle=lambda: self.signals.toggle_received.emit(),
            on_press=lambda: self.signals.start_received.emit(),
            on_release=lambda: self.signals.stop_received.emit(),
            on_notify_running=lambda: self.signals.notify_received.emit(),
            on_open_settings=lambda: self.signals.settings_received.emit(),
            on_trigger=lambda kind, source: self.signals.trigger_received.emit(kind, source),
            on_status=lambda status: self.signals.hotkey_health.emit(status)
        )
        if not self.hotkey_mgr.start():
            self.recorder.terminate()
            self.pill.close()
            self.tray.hide()
            raise RuntimeError("Kâtip zaten çalışıyor veya uygulama iletişim kanalı açılamadı.")
        # Only the instance that owns the IPC channel marks a run; a refused second start is not a crash.
        self.app_diagnostics = record_app_start(log_directory, self.diagnostics._logger, __version__)
        install_crash_reporting(log_directory, self.app_diagnostics)
        self._app_stopped = False
        # A desktop logout ends the event loop without the tray's quit action.
        q_app.aboutToQuit.connect(self._record_app_stopped)

        # Lazy-initialized AI service singletons (avoids re-creating per request)
        self._gemini_service: Optional[GeminiService] = None
        self._groq_service: Optional[GroqService] = None
        self._openai_service: Optional[OpenAIService] = None
        self._claude_service: Optional[ClaudeService] = None
        self._codex_service: Optional[CodexService] = None
        self._agy_service: Optional[AntigravityService] = None

        # Guide user: if API key is not configured yet, open Settings on first run
        has_api_key = (
            self.config.has_configured_api_key()
            if hasattr(self.config, "has_configured_api_key")
            else bool(self.config.get_api_key())
        )
        if not has_api_key:
            QTimer.singleShot(400, self.open_settings)

        if self.config.secret_error:
            QTimer.singleShot(600, self._notify_secret_error_if_needed)

        # Check for updates in background shortly after launch and every 4 hours
        QTimer.singleShot(2500, self._check_for_updates)
        QTimer.singleShot(4000, self._trim_memory)
        self._update_timer = QTimer()
        self._update_timer.setInterval(4 * 60 * 60 * 1000)
        self._update_timer.timeout.connect(self._check_for_updates)
        self._update_timer.start()

    @staticmethod
    def _trim_memory(*_args) -> None:
        """Reclaim Python cycles and return unused glibc heap pages to the OS."""
        try:
            gc.collect()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                malloc_trim = libc.malloc_trim
                malloc_trim.argtypes = [ctypes.c_size_t]
                malloc_trim.restype = ctypes.c_int
                malloc_trim(0)
            except Exception:
                pass

    def _new_recorder(self) -> AudioRecorder:
        return AudioRecorder(
            on_level_callback=lambda level: self.signals.level_changed.emit(level),
            on_error_callback=lambda error: None,
            on_notice_callback=lambda message: self.signals.notice.emit(message),
            device_index=self.config.get("input_device_index", -1),
            device_name=self.config.get("input_device_name", ""),
            vad_mode=self.config.get("vad_mode", 2),
        )

    def _recorder_outdated(self) -> bool:
        return (getattr(self.recorder, "device_index", -1), getattr(self.recorder, "device_name", ""),
                getattr(self.recorder, "vad_mode", 2)) != (
            self.config.get("input_device_index", -1), self.config.get("input_device_name", ""),
            self.config.get("vad_mode", 2))

    def _get_gemini_service(self) -> GeminiService:
        """Returns a cached GeminiService, recreating only if config changed."""
        api_key = self.config.get("gemini_api_key", "")
        model = self.config.get("gemini_model", DEFAULT_GEMINI_MODEL)
        if self._gemini_service is None or \
           self._gemini_service.api_key != api_key.strip() or \
           self._gemini_service.model != model:
            from .services.gemini import GeminiService
            self._gemini_service = GeminiService(api_key=api_key, model=model)
        return self._gemini_service

    def _get_groq_service(self, stt_model: Optional[str] = None,
                          llm_model: Optional[str] = None) -> GroqService:
        """Returns a cached GroqService, recreating only if config changed."""
        api_key = self.config.get("groq_api_key", "")
        stt_model = stt_model or self.config.get("groq_stt_model", "whisper-large-v3-turbo")
        llm_model = llm_model or self.config.get("groq_llm_model", "qwen/qwen3.8-27b")
        if self._groq_service is None or \
           self._groq_service.api_key != api_key.strip() or \
           self._groq_service.stt_model != stt_model or \
           self._groq_service.llm_model != llm_model:
            if self._groq_service is not None:
                self._groq_service._session.close()
            from .services.groq import GroqService
            self._groq_service = GroqService(api_key=api_key, stt_model=stt_model, llm_model=llm_model)
        return self._groq_service

    def _get_openai_service(self) -> OpenAIService:
        api_key = self.config.get("openai_api_key", "")
        stt_model = self.config.get("openai_stt_model", "whisper-1")
        llm_model = self.config.get("openai_llm_model", "gpt-5-mini")
        if self._openai_service is None or \
           self._openai_service.api_key != api_key.strip() or \
           self._openai_service.stt_model != stt_model or \
           self._openai_service.llm_model != llm_model:
            if self._openai_service is not None:
                self._openai_service._session.close()
            from .services.openai import OpenAIService
            self._openai_service = OpenAIService(api_key=api_key, stt_model=stt_model, llm_model=llm_model)
        return self._openai_service

    def _get_claude_service(self) -> ClaudeService:
        api_key = self.config.get("anthropic_api_key", "")
        llm_model = self.config.get("claude_llm_model", "claude-5-sonnet")
        
        groq_key = self.config.get("groq_api_key", "")
        openai_key = self.config.get("openai_api_key", "")
        
        preferred_stt = self.config.get("stt_provider", "auto")
        if groq_key and preferred_stt != "openai":
            stt_provider = "groq"
            stt_api_key = groq_key
            stt_model = self.config.get("groq_stt_model", "whisper-large-v3-turbo")
        elif openai_key and preferred_stt != "groq":
            stt_provider = "openai"
            stt_api_key = openai_key
            stt_model = self.config.get("openai_stt_model", "whisper-1")
        else:
            stt_provider = ""
            stt_api_key = ""
            stt_model = ""

        if self._claude_service is None or \
           self._claude_service.api_key != api_key.strip() or \
           self._claude_service.llm_model != llm_model or \
           self._claude_service.stt_provider != stt_provider or \
           self._claude_service.stt_api_key != stt_api_key.strip() or \
           self._claude_service.stt_model != stt_model:
            if self._claude_service is not None:
                self._claude_service._session.close()
            from .services.claude import ClaudeService
            self._claude_service = ClaudeService(api_key=api_key, llm_model=llm_model,
                                                 stt_provider=stt_provider, stt_api_key=stt_api_key, stt_model=stt_model)
        return self._claude_service

    def _get_codex_service(self) -> CodexService:
        codex_model = self.config.get("codex_model", "")
        
        groq_key = self.config.get("groq_api_key", "")
        openai_key = self.config.get("openai_api_key", "")
        
        preferred_stt = self.config.get("stt_provider", "auto")
        if groq_key and preferred_stt != "openai":
            stt_provider = "groq"
            stt_api_key = groq_key
            stt_model = self.config.get("groq_stt_model", "whisper-large-v3-turbo")
        elif openai_key and preferred_stt != "groq":
            stt_provider = "openai"
            stt_api_key = openai_key
            stt_model = self.config.get("openai_stt_model", "whisper-1")
        else:
            stt_provider = ""
            stt_api_key = ""
            stt_model = ""

        if self._codex_service is None or \
           self._codex_service.codex_model != codex_model or \
           self._codex_service.stt_provider != stt_provider or \
           self._codex_service.stt_api_key != stt_api_key.strip() or \
           self._codex_service.stt_model != stt_model:
            from .services.codex import CodexService
            self._codex_service = CodexService(codex_model=codex_model,
                                               stt_provider=stt_provider, stt_api_key=stt_api_key, stt_model=stt_model)
        return self._codex_service

    def _get_agy_service(self) -> AntigravityService:
        agy_model = self.config.get("agy_model", "")
        
        groq_key = self.config.get("groq_api_key", "")
        openai_key = self.config.get("openai_api_key", "")
        
        preferred_stt = self.config.get("stt_provider", "auto")
        if groq_key and preferred_stt != "openai":
            stt_provider = "groq"
            stt_api_key = groq_key
            stt_model = self.config.get("groq_stt_model", "whisper-large-v3-turbo")
        elif openai_key and preferred_stt != "groq":
            stt_provider = "openai"
            stt_api_key = openai_key
            stt_model = self.config.get("openai_stt_model", "whisper-1")
        else:
            stt_provider = ""
            stt_api_key = ""
            stt_model = ""

        if self._agy_service is None or \
           self._agy_service.agy_model != agy_model or \
           self._agy_service.stt_provider != stt_provider or \
           self._agy_service.stt_api_key != stt_api_key.strip() or \
           self._agy_service.stt_model != stt_model:
            from .services.antigravity import AntigravityService
            self._agy_service = AntigravityService(agy_model=agy_model,
                                               stt_provider=stt_provider, stt_api_key=stt_api_key, stt_model=stt_model)
        return self._agy_service

    @property
    def is_busy_processing(self):
        return self.session.busy

    def _emit(self, job, kind, value=None):
        self.signals.work_event.emit(JobEvent(job.id, job.attempt, kind, value))

    def _spawn(self, target, *args):
        self._processing_thread = self._pool.submit(target, *args)

    def _service(self, provider):
        return {"gemini": self._get_gemini_service, "groq": self._get_groq_service,
                "openai": self._get_openai_service, "claude": self._get_claude_service,
                "codex": self._get_codex_service, "agy": self._get_agy_service}[provider]()

    def start_recording(self) -> None:
        if (
            self.is_busy_processing
            or self.session.state in (State.RECORDING, State.SHUTTING_DOWN)
            or self.recorder.is_recording
            or self.recorder.is_capturing
        ):
            return
        if self.pending_audio or self.recorder.has_pending_audio:
            self._notify_recovery("Önceki kayıt korunuyor. Son Sonuç menüsünden yeniden işleyin veya kaydedin.")
            self.show_last_result()
            return
        if self.q_app.activeModalWidget() is not None:
            return
        if self.settings_dialog and self.settings_dialog.isVisible():
            self._notify_recovery("Dikteyi başlatmadan önce ayarlar penceresini kapatın.")
            return
        if self._recorder_outdated():
            self.recorder.terminate()
            self.recorder = self._new_recorder()
        from .platform.target import capture_target
        self._target = capture_target()
        job = self.session.begin(self.config.data)
        job.target = self._target
        self.diagnostics = Diagnostics(logger=getattr(self.diagnostics, "_logger", None))
        self.diagnostics.job_id = job.id
        job.diagnostics = self.diagnostics
        self.diagnostics.event("recording_requested", stage="capture",
                               provider=str(job.settings.get("provider", "gemini")))
        job.service = self._service(job.settings.get("provider", "gemini"))
        self._notify_secret_error_if_needed()
        self._capture_job_id = job.id
        self.recorder.diagnostics = self.diagnostics
        self.recorder.on_error_callback = lambda error, token=job.id: self.signals.capture_error.emit(token, error)
        try:
            self.recorder.start_recording()
        except RuntimeError as error:
            self._on_processing_error(str(error))
            return
        self.last_text = ""
        self.last_groq_result = None
        self.last_error = ""
        self.sound.play("start")
        self.pill.show_recording(mode=job.settings.get("mode", "dictation"))
        self.tray.set_recording(True)
        self._set_recording_active(True)

    def _set_recording_active(self, active: bool) -> None:
        mgr = getattr(self, "hotkey_mgr", None)
        if mgr is not None and hasattr(mgr, "set_recording_active"):
            mgr.set_recording_active(active)

    def stop_recording_and_process(self, source="hotkey") -> None:
        if not self.recorder.is_recording:
            return
        self._set_recording_active(False)
        self.session.transition(State.DRAINING)
        self.diagnostics.event("stop_requested", stage="capture", source=source)
        self.sound.play("stop")
        self.pill.show_processing()
        self.tray.set_recording(False)
        self._spawn(self._drain_worker, self.session.job)

    def abort_recording(self, source="escape") -> None:
        """Immediately cancel active recording, discard audio, and skip STT/pasting."""
        if not self.recorder.is_recording:
            return
        self._set_recording_active(False)
        self.session.transition(State.DRAINING)
        self.diagnostics.event("recording_cancelled", stage="capture", source=source)
        self.pill.hide_pill()
        self.tray.set_recording(False)
        self._spawn(self._abort_worker, self.session.job)

    def _abort_worker(self, job):
        try:
            self.recorder.abort_recording()
        except Exception:
            pass
        self._emit(job, "aborted")

    def _drain_worker(self, job):
        try:
            self._emit(job, "phase", State.PREPROCESSING)
            audio = self.recorder.stop_recording()
            self._emit(job, "captured", (audio, self.recorder.last_error))
        except Exception as error:
            self._emit(job, "error", self._safe_error(error))

    @staticmethod
    def _safe_error(error):
        # Only our explicit safe errors may reach the desktop or log.
        from .domain.errors import ProviderError, ConfigurationError
        if isinstance(error, (ProviderError, ConfigurationError)):
            return str(error)
        return "[UNEXPECTED_ERROR] İşlem tamamlanamadı; alınan ses ve önceki sonuç korunuyor."

    def _start_processing(self, audio_bytes: bytes, auto_paste: bool = True) -> None:
        self.pending_audio = audio_bytes
        if not self.session.job:
            self.session.begin(self.config.data)
        job = self.session.job
        job.publish = lambda kind, value: self._emit(job, kind, value)
        job.diagnostics = self.diagnostics
        import time
        job.deadline = time.monotonic() + 180
        self.last_error = ""
        self.session.transition(State.TRANSCRIBING)
        self.pill.show_processing()
        service = job.service or self._service(job.settings.get("provider", "gemini"))
        job.service = service
        self._spawn(self._process_audio_worker, audio_bytes, auto_paste, job, service)

    def _on_hotkey_health(self, status):
        if status in ("ipc_only", "portal_denied"):
            self._notify_recovery("Genel kısayol kullanılamıyor. Sistem kısayollarına 'katip --toggle' komutunu atayabilirsiniz.")
        elif status == "portal_unbound":
            hotkey = self.config.get("hotkey", "Ctrl+Alt+Space")
            self._notify_recovery(
                f"Kısayol çakışması: {hotkey} başka bir uygulama tarafından kullanılıyor. "
                "Ayarlardan farklı bir kısayol seçin veya Sistem Ayarları -> Kısayollar'dan Kâtip'e atayın."
            )

    def _handle_trigger(self, kind, source):
        if kind == "toggle":
            self.toggle_recording(source)
        elif kind == "start":
            self.start_recording()
        elif kind == "stop":
            self.stop_recording_and_process(source)
        elif kind == "cancel":
            self.abort_recording(source)

    def toggle_recording(self, source="hotkey") -> None:
        if self.is_busy_processing:
            return
        if self.recorder.is_recording:
            self.stop_recording_and_process(source)
        else:
            self.start_recording()

    def _process_audio_worker(self, audio_bytes, auto_paste=True, job=None, service=None):
        job = job or self.session.job
        settings = job.settings
        provider = settings.get("provider", "gemini")
        try:
            job.check()
            service = service or self._service(provider)
            service.diagnostics = self.diagnostics
            kwargs = {
                "mode": settings.get("mode", "dictation"),
                "custom_vocabulary": list(settings.get("custom_vocabulary", [])),
                "language": settings.get("language", "auto"),
                "vocabulary_aliases": dict(settings.get("vocabulary_aliases", {})),
            }
            from .infrastructure.http_transport import execution_scope
            with execution_scope(job):
                result = service.transcribe_and_format(audio_bytes, **kwargs)
            job.check()
            if not result.text.strip():
                raise ProviderError("EMPTY_OUTPUT", "stt", "Boş yanıt veya ses anlaşılmadı; kayıt korunuyor.")
            from dataclasses import replace
            result = replace(result, job_id=job.id)
            self._emit(job, "processed", (result, auto_paste))
        except Exception as error:
            self._emit(job, "error", self._safe_error(error))

    def _on_work_event(self, event):
        if not self.session.accepts(event):
            return
        try:
            self._apply_work_event(event)
        except Exception as error:
            # A defect here must not leave the session busy forever and every hotkey ignored.
            self.diagnostics.event("unhandled_exception", stage=self.session.state.value, code="UNEXPECTED_ERROR",
                                   exception_type=type(error).__name__, source=str(event.kind))
            self.session.state = State.ERROR
            self.last_error = self._safe_error(error)
            self.tray.set_recording(False)
            self.pill.show_error(self.last_error)
            self._notify_recovery(self.last_error)

    def _apply_work_event(self, event):
        job = self.session.job
        if event.kind == "phase":
            self.session.transition(event.value)
        elif event.kind == "rate_limit_wait":
            self.tray.showMessage("Kâtip", f"Hız sınırı, {event.value} sn sonra yeniden deneniyor",
                                  QSystemTrayIcon.MessageIcon.Information, max(1000, event.value * 1000))
        elif event.kind == "retry_audio":
            self.pending_audio = event.value
            self._start_processing(event.value, auto_paste=False)
        elif event.kind == "error":
            # The session state names the stage that was running when the job failed.
            self.diagnostics.event("failed", stage=self.session.state.value,
                                   code=str(event.value).split("]")[0].lstrip("["))
            if str(event.value).startswith("[NO_SPEECH]") and job is not None and job.attempt == 0:
                self._on_no_speech()
            else:
                self._on_processing_error(event.value)
        elif event.kind == "transcript":
            self.last_groq_result = event.value
            self.last_text = event.value.text
            self.session.transition(State.FORMATTING)
        elif event.kind == "aborted":
            self.session.transition(State.ERROR)
            self.pending_audio = b""
            self.last_error = ""
            self.pill.hide_pill()
            self.tray.set_recording(False)
            self._trim_memory()
        elif event.kind == "captured":
            audio, error = event.value
            self.pending_audio = audio
            if error:
                self._on_processing_error(error)
            elif not audio or len(audio) < 3200:
                self._on_no_speech()
            else:
                self._start_processing(audio)
        elif event.kind == "processed":
            result, auto_paste = event.value
            self.last_groq_result = result
            self.last_text = result.text
            if result.warning:
                self._on_processing_error(result.warning + " Son Sonuç menüsünden metni alın.")
            elif not auto_paste:
                self._on_processing_ready(result.text)
            else:
                self.session.transition(State.DELIVERING)
                self._spawn(self._deliver_worker, job, result)
        elif event.kind == "clipboard_fallback":
            copied, reason = event.value
            if copied:
                # The text is safely on the clipboard; holding the audio would block the next dictation.
                self.recorder.discard_audio()
                self.pending_audio = b""
                self._on_processing_ready(self.last_text, f"{reason} Metin panoya kopyalandı; Ctrl+V ile yapıştırın.")
            else:
                self._on_processing_ready(self.last_text, f"{reason} Metin hazır; Son Sonuç menüsünden kopyalayın.")
        elif event.kind == "delivered":
            success, error, warning = event.value
            if success:
                self._on_processing_success(self.last_text, self.last_groq_result.latency)
                if warning:
                    self._notify_recovery(warning)
            else:
                self._on_processing_error(error)
        elif event.kind == "reformatted":
            original, candidate = event.value
            self._on_reformat_done(original, candidate)

    def _deliver_worker(self, job, result):
        try:
            job.check()
            from .platform.target import target_unchanged
            # An unverifiable target (e.g. Wayland) is the window focused now; a known target must still match.
            if job.target is not None and not target_unchanged(job.target):
                self.diagnostics.event("delivery_finished", stage="delivery", code="TARGET_CHANGED")
                self._clipboard_fallback(job, result, "Hedef pencere değiştiği için otomatik yapıştırılmadı.")
                return
            self.diagnostics.event("delivery_started", stage="delivery",
                                   code="TARGET_VERIFIED" if job.target is not None else "TARGET_UNVERIFIED")
            def check_delivery():
                job.check()
                if job.target is not None and not target_unchanged(job.target):
                    raise ProviderError("TARGET_CHANGED", "delivery", "Hedef pencere değişti; metin Son Sonuç menüsünde korunuyor.")
            try:
                success = self.injector.inject_text(result.text, before_paste=check_delivery)
            except ProviderError as error:
                if error.code != "TARGET_CHANGED":
                    raise
                self.diagnostics.event("delivery_finished", stage="delivery", code="TARGET_CHANGED")
                self._clipboard_fallback(job, result, "Hedef pencere değiştiği için otomatik yapıştırılmadı.")
                return
            self.diagnostics.event("delivery_finished", stage="delivery", code="INPUT_SENT" if success else "DELIVERY_FAILED")
            if success:
                self._emit(job, "delivered", (True, "", getattr(self.injector, "last_warning", "")))
            else:
                self._clipboard_fallback(job, result, self.injector.last_error or "Otomatik yapıştırma yapılamadı.")
        except Exception as error:
            self._emit(job, "error", self._safe_error(error))

    def _clipboard_fallback(self, job, result, reason):
        """Never paste blind into the wrong window; leave the text one Ctrl+V away instead."""
        job.check()
        copied = not self.injector.restore_clipboard and self.injector.set_clipboard(result.text)
        self.diagnostics.event("clipboard_fallback", stage="delivery", code="COPIED" if copied else "NOT_COPIED")
        self._emit(job, "clipboard_fallback", (copied, reason))

    def cancel_processing(self):
        if not self.is_busy_processing:
            return
        self.session.cancel()
        self.diagnostics.event("failed", code="CANCELLED", source="user")
        self._on_processing_error("[CANCELLED] İşlem iptal edildi; alınan ses ve metin korunuyor.")

    def _on_audio_level(self, level: float) -> None:
        if self.recorder.is_recording:
            self.pill.set_audio_level(level)

    def _on_processing_success(self, text: str, latency: float) -> None:
        self.session.transition(State.COMPLETED)
        self.recorder.discard_audio()
        self.pending_audio = b""
        self.last_error = ""
        self.sound.play("success")
        self.pill.show_success(latency=latency)
        self._trim_memory()

    def _on_no_speech(self) -> None:
        """Silently discard empty/ambient-only recordings so the next hotkey starts cleanly."""
        self._set_recording_active(False)
        self.session.transition(State.ERROR)
        self.recorder.discard_audio()
        self.pending_audio = b""
        self.last_error = ""
        self.tray.set_recording(False)
        self.pill.hide_pill()
        self._trim_memory()

    def _on_processing_error(self, error_message: str) -> None:
        self._set_recording_active(False)
        self.session.transition(State.ERROR)
        self.last_error = error_message
        self.tray.set_recording(False)
        self.sound.play("error")
        self.pill.show_error(error_message)
        self._notify_recovery(error_message)
        self._trim_memory()

    def _on_capture_error(self, job_id: str, error_message: str) -> None:
        # Capture callbacks are attached to the session that owns that device.
        if job_id != getattr(self.session.job, "id", None):
            return
        if self.is_busy_processing or self.pending_audio:
            self._notify_recovery(error_message)
            return
        self._set_recording_active(False)
        self.diagnostics.event("stop_requested", stage="capture", source="capture_error")
        self.session.transition(State.DRAINING)
        self._spawn(self._drain_worker, self.session.job)

    def _on_processing_ready(self, text: str, message=None) -> None:
        self.session.transition(State.READY)
        self.last_text = text
        self.last_error = message or "Metin hazır. Son Sonuç menüsünden kopyalayabilirsiniz."
        self.pill.hide_pill()
        self.sound.play("success")
        self.tray.showMessage("Kâtip", self.last_error, QSystemTrayIcon.MessageIcon.Information, 6000)

    def _notify_recovery(self, message: str) -> None:
        self._pending_update_click_url = None
        self.tray.showMessage("Kâtip", message, QSystemTrayIcon.MessageIcon.Warning, 6000)

    def _notify_secret_error_if_needed(self) -> None:
        error = getattr(self.config, "secret_error", "")
        if not error:
            self._notified_secret_error = ""
            return
        if error != getattr(self, "_notified_secret_error", ""):
            self._notified_secret_error = error
            self._notify_recovery(error)

    def _on_update_check_status(self, message: str) -> None:
        self._pending_update_click_url = None
        self.tray.showMessage("Kâtip", message, QSystemTrayIcon.MessageIcon.Information, 5000)

    def _on_tray_message_clicked(self) -> None:
        url = getattr(self, "_pending_update_click_url", None)
        if not url:
            return
        self._pending_update_click_url = None
        try:
            from .desktop import open_url
            open_url(url)
        except Exception:
            pass

    def _check_for_updates(self, manual: bool = False) -> None:
        """Launches background thread to check for latest release."""
        if getattr(self, "_update_check_in_progress", False):
            return
        self._update_check_in_progress = True
        threading.Thread(target=self._update_checker_worker, args=(manual,), daemon=True).start()

    def _update_checker_worker(self, manual: bool = False) -> None:
        import re
        import requests
        from . import __version__
        app_diag = getattr(self, "app_diagnostics", None)
        status_signal = getattr(self.signals, "update_check_status", None)
        try:
            resp = requests.get(
                "https://api.github.com/repos/fat1h-ozturk/Katip/releases/latest",
                headers={"User-Agent": "Katip-App"},
                timeout=6,
            )
            if resp.status_code == 200:
                data = resp.json()
                latest_tag = data.get("tag_name", "").strip()
                release_url = data.get("html_url", "https://github.com/fat1h-ozturk/Katip/releases/latest")

                def parse_v(v: str):
                    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", v)
                    return tuple(map(int, match.groups())) if match else (0, 0, 0)

                if latest_tag and parse_v(latest_tag) > parse_v(__version__):
                    if manual or getattr(self, "_notified_update_version", None) != latest_tag:
                        self._notified_update_version = latest_tag
                        self.signals.update_available.emit(latest_tag, release_url)
                elif manual and status_signal is not None:
                    status_signal.emit(f"Kâtip güncel (v{__version__}).")
            else:
                if app_diag is not None:
                    app_diag.event("update_check_failed", status=resp.status_code)
                if manual and status_signal is not None:
                    status_signal.emit(f"Güncelleme denetlenemedi (HTTP {resp.status_code}).")
        except Exception as exc:
            if app_diag is not None:
                app_diag.event("update_check_failed", error=type(exc).__name__)
            if manual and status_signal is not None:
                status_signal.emit("Güncelleme denetlenemedi. İnternet bağlantınızı kontrol edin.")
        finally:
            self._update_check_in_progress = False

    def _on_update_available(self, new_version: str, release_url: str) -> None:
        """Triggered on GUI thread when a new version is detected."""
        # Native OS system tray notification
        self._pending_update_click_url = release_url
        self.tray.showMessage(
            f"⚡ Yeni Güncelleme: {new_version}",
            "Güncellemek için yeni sürümü kurun. Ayrıntılar için tıklayın.",
            QSystemTrayIcon.MessageIcon.Information,
            12000,
        )

        # Floating toast notification in top-right corner
        try:
            from .ui.toast import UpdateNotificationToast
            if self.update_toast is not None:
                try:
                    self.update_toast.close()
                except RuntimeError:
                    pass
                self.update_toast = None
            toast = UpdateNotificationToast(new_version, release_url)
            toast.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            token = getattr(self, "_update_toast_token", 0) + 1
            self._update_toast_token = token
            toast.destroyed.connect(lambda _obj=None, t=token: self._on_update_toast_destroyed(t))
            self.update_toast = toast
            toast.show()
        except Exception as error:
            print(f"[Update] Toast notification could not be shown: {error}")

    def _on_update_toast_destroyed(self, token: int) -> None:
        if getattr(self, "_update_toast_token", None) == token:
            self.update_toast = None
        self._trim_memory()

    def retry_last_audio(self, filtered=True) -> None:
        if self.is_busy_processing or self.recorder.is_recording or self.q_app.activeModalWidget() is not None:
            return
        if not self.session.job:
            self.session.begin(self.config.data)
            self.session.transition(State.ERROR)
        self.session.retry(settings=self.config.data)
        self.session.transition(State.PREPROCESSING)
        self.pill.show_processing()
        self._spawn(self._retry_worker, self.session.job, filtered)

    def _retry_worker(self, job, filtered):
        try:
            audio = self.pending_audio if filtered and not self.recorder.has_pending_audio else b""
            if not audio:
                audio = self.recorder.retry_audio(filtered=filtered)
            if not audio:
                raise ProviderError("NO_SPEECH", "preprocessing", "Filtre konuşma bulamadı. Filtresiz yeniden deneyebilir veya ham sesi kaydedebilirsiniz.")
            # Retry is always review-only; never paste into the recovery dialog.
            self._emit(job, "retry_audio", audio)
        except Exception as error:
            self._emit(job, "error", self._safe_error(error))

    def show_last_result(self) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            self._notify_recovery("Son sonucu açmadan önce kayıt ve işleme tamamlanmalıdır.")
            return
        if self.q_app.activeModalWidget() is not None:
            return
        dialog = self._build_result_dialog()
        if hasattr(dialog, "destroyed"):
            dialog.destroyed.connect(self._trim_memory)
        try:
            dialog.exec()
        finally:
            if hasattr(dialog, "deleteLater"):
                try:
                    dialog.deleteLater()
                except RuntimeError:
                    pass

    def _build_result_dialog(self) -> QDialog:
        """Build the existing recovery window without starting a nested event loop."""
        from .ui.styles import MINIMAL_DARK_STYLE
        dialog = QDialog()
        dialog.setWindowTitle("Kâtip — Son Sonuç")
        dialog.resize(700, 480)
        dialog.setStyleSheet(MINIMAL_DARK_STYLE)
        layout = QVBoxLayout(dialog)
        label = QLabel(self.last_error or "Son kayıt yalnız uygulama açıkken bellekte tutulur.")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        result = self.last_groq_result
        tabs = QTabWidget()
        tabs.setObjectName("resultTabs")
        contents = [("Son Metin", self.last_text, "lastText")]
        if result is not None:
            contents = [
                ("Ham Metin", result.raw_transcript or "", "rawTranscript"),
                ("Düzenlenmiş Metin", result.formatted_text or "", "formattedTranscript"),
            ]
        for title, content, name in contents:
            text = QTextEdit()
            text.setObjectName(name)
            text.setReadOnly(True)
            text.setPlainText(content)
            text.setPlaceholderText("Henüz doğrulanmış düzenlenmiş metin yok.")
            tabs.addTab(text, title)
        if result is not None:
            details = QTextEdit()
            details.setObjectName("resultDetails")
            details.setReadOnly(True)
            
            literal_changes = getattr(result, "literal_changes", [])
            changes = "\n".join(literal_changes) or "Belirgin literal farkı bulunmadı. Bu, anlamın korunduğunu kanıtlamaz."
            mode = getattr(result, "mode", "dictation")
            language = getattr(result, "language", "auto")
            stt_model = getattr(result, "stt_model", "Bilinmiyor")
            llm_model = getattr(result, "llm_model", "Bilinmiyor")
            omitted_stt = getattr(result, "omitted_stt_terms", 0)
            omitted_fmt = getattr(result, "omitted_formatter_terms", 0)
            segments = getattr(result, "segments", [])
            
            details.setPlainText(
                f"Mod: {mode}\nDil: {language}\n"
                f"STT: {stt_model}\nMetin modeli: {llm_model}\n\n"
                f"STT bağlamına sığmayan terim: {omitted_stt}\n"
                f"Formatter bağlamına sığmayan ipucu: {omitted_fmt}\n\n"
                "İnceleme bilgisi (öz düzeltme ve özetleme bu farkları açıklayabilir):\n"
                f"{changes}\n\nSegment bilgisi (kelime güveni veya doğruluk yüzdesi değildir):\n"
                + json.dumps(segments, ensure_ascii=False, indent=2)
                + "\n\nTeşhis (ses ve metin içermez):\n"
                + json.dumps(self.diagnostics.snapshot(), ensure_ascii=False, indent=2)
            )
            tabs.addTab(details, "Ayrıntılar")
            tabs.setCurrentIndex(1 if result.formatted_text is not None else 0)
        else:
            details = QTextEdit()
            details.setReadOnly(True)
            details.setPlainText(json.dumps(self.diagnostics.snapshot(), ensure_ascii=False, indent=2))
            tabs.addTab(details, "Teşhis")
        layout.addWidget(tabs)
        copy_button = QPushButton("Gösterilen Metni Kopyala")
        copy_button.setEnabled(bool(tabs.currentWidget().toPlainText()))
        tabs.currentChanged.connect(lambda _: copy_button.setEnabled(bool(tabs.currentWidget().toPlainText())))
        copy_button.clicked.connect(lambda: self._copy_text(tabs.currentWidget().toPlainText()))
        layout.addWidget(copy_button)
        if result is not None:
            current_settings = QCheckBox("Güncel mod ve sözlüğü kullan")
            current_settings.setObjectName("useCurrentFormattingSettings")
            layout.addWidget(current_settings)
            reformat = QPushButton("Metni Yeniden Düzenle")
            reformat.setEnabled(bool(result.raw_transcript) and CAPABILITIES[result.provider].reformat)
            reformat.clicked.connect(lambda: (dialog.accept(), self.reformat_last_text(current_settings.isChecked())))
            layout.addWidget(reformat)
        buttons = QHBoxLayout()
        for title, action, enabled in (
            ("Sesi Yeniden İşle", self.retry_last_audio, bool(self.pending_audio or self.recorder.has_pending_audio)),
            ("Filtresiz Yeniden İşle", lambda: self.retry_last_audio(filtered=False), bool(self.recorder.has_pending_audio)),
            ("Sesi Kaydet", self._save_last_audio, bool(self.pending_audio or self.recorder.has_pending_audio)),
            ("Kaydı Temizle", self._discard_last_audio, bool(self.last_text or result or self.pending_audio or self.recorder.has_pending_audio)),
        ):
            button = QPushButton(title)
            button.setEnabled(enabled)
            button.clicked.connect(lambda checked=False, fn=action: (dialog.accept(), fn()))
            buttons.addWidget(button)
        layout.addLayout(buttons)
        dialog.finished.connect(self._trim_memory)
        return dialog

    def reformat_last_text(self, use_current_settings: bool = False) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            return
        if self.q_app.activeModalWidget() is not None:
            return
        original = self.last_groq_result
        if original is None or not original.raw_transcript:
            return
        mode = self.config.get("mode", "dictation") if use_current_settings else getattr(original, "mode", self.config.get("mode", "dictation"))
        vocabulary = list(self.config.get("custom_vocabulary", [])) if use_current_settings else list(getattr(original, "custom_vocabulary", self.config.get("custom_vocabulary", [])))
        aliases = dict(self.config.get("vocabulary_aliases", {})) if use_current_settings else dict(getattr(original, "vocabulary_aliases", self.config.get("vocabulary_aliases", {})))
        
        if not CAPABILITIES[original.provider].reformat:
            self._notify_recovery("Bu sağlayıcı metni yeniden düzenlemeyi desteklemiyor.")
            return
        if original.provider == "groq":
            service = self._get_groq_service(stt_model=original.stt_model, llm_model=original.llm_model)
        else:
            service = self._service(original.provider)
            # Reformat with the original formatter, rather than silently switching providers/models.
            if hasattr(service, "llm_model"):
                service.llm_model = original.llm_model
            elif original.provider == "codex":
                service.codex_model = original.llm_model
            elif original.provider == "agy":
                service.agy_model = original.llm_model
        self.session.retry()
        self.session.transition(State.FORMATTING)
        self.last_error = ""
        self.pill.show_processing()
        self._spawn(self._reformat_text_worker, original, service, mode, vocabulary, aliases, self.session.job)

    def _reformat_text_worker(self, original, service, mode, vocabulary, aliases, job=None):
        job = job or self.session.job
        service.diagnostics = self.diagnostics
        try:
            from .infrastructure.http_transport import execution_scope
            with execution_scope(job):
                candidate = service.format_transcript(original.raw_transcript, mode=mode,
                    custom_vocabulary=vocabulary, language=original.language,
                    vocabulary_aliases=aliases, segments=original.segments,
                    omitted_stt_terms=original.omitted_stt_terms)
            job.check()
            from dataclasses import replace
            candidate = replace(candidate, stt_model=original.stt_model, segments=original.segments,
                                omitted_stt_terms=original.omitted_stt_terms)
            self._emit(job, "reformatted", (original, candidate))
        except Exception as error:
            self._emit(job, "error", self._safe_error(error))

    def _on_reformat_done(self, original: DictationResult, candidate: DictationResult) -> None:
        # ASVS 15.4.1: commit a complete candidate only on the GUI thread, for the same record.
        if self.last_groq_result is not original:
            return
        if candidate.warning or candidate.formatted_text is None:
            self._on_processing_error(candidate.warning or "Metin düzenlenemedi; önceki sonuç korundu.")
            return
        self.last_groq_result = candidate
        self._on_processing_ready(candidate.text)

    def _copy_last_text(self) -> None:
        self._copy_text(self.last_text)

    def _copy_text(self, text: str) -> None:
        if not self.injector.set_clipboard(text):
            self._notify_recovery("Metin panoya kopyalanamadı; Son Sonuç menüsünde korunuyor.")
            return
        # An explicit copy of the recovered text acknowledges this recording.
        if text and (text == self.last_text or (self.last_groq_result and text == self.last_groq_result.raw_transcript)):
            try:
                self.recorder.discard_audio()
                self.pending_audio = b""
            except RuntimeError as error:
                self._notify_recovery(str(error))

    def _save_last_audio(self) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            return
        try:
            raw = self.recorder.raw_wav() or self.pending_audio
            path, _ = QFileDialog.getSaveFileName(None, "Ses Kaydını Kaydet", "katip-kayit.wav", "WAV (*.wav)")
            if path and raw:
                file = QSaveFile(path)
                if not file.open(QIODevice.OpenModeFlag.WriteOnly):
                    raise RuntimeError("Dosya açılamadı.")
                if file.write(raw) != len(raw) or not file.commit():
                    raise RuntimeError("Ses kaydı dosyaya yazılamadı.")
                self.recorder.discard_audio()
                self.pending_audio = b""
                self.last_error = ""
        except RuntimeError as error:
            self._notify_recovery(str(error))

    def _discard_last_audio(self) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            return
        try:
            self.recorder.discard_audio()
        except RuntimeError as error:
            self._notify_recovery(str(error))
            return
        self.pending_audio = b""
        self.last_error = ""
        self.last_text = ""
        self.last_groq_result = None

    def _on_mode_changed(self, new_mode: str) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            self.tray.set_active_mode(self.config.get("mode", "dictation"))
            return
        try:
            self.config.set("mode", new_mode)
        except RuntimeError as error:
            self.tray.set_active_mode(self.config.get("mode", "dictation"))
            self._notify_recovery(str(error))
            return
        self.pill.set_mode(new_mode)

    def _on_notify_running(self) -> None:
        hotkey = self.config.get("hotkey", "Ctrl+Alt+Space")
        self.tray.showMessage(
            "Kâtip",
            f"Uygulama zaten arka planda çalışıyor.\n🎙️ Dikte Kısayolu: {hotkey}",
            QSystemTrayIcon.MessageIcon.Information,
            3500
        )
        self.open_settings()

    def open_settings(self) -> None:
        if self.is_busy_processing or self.recorder.is_recording:
            self._notify_recovery("Ayarları açmadan önce kayıt ve işleme tamamlanmalıdır.")
            return
        if not self.settings_dialog:
            from .ui.settings import SettingsDialog
            self.settings_dialog = SettingsDialog(self.config, can_edit=self._can_edit_settings)
            self.settings_dialog.config_updated.connect(self._on_config_updated)
            self.settings_dialog.finished.connect(self._on_settings_finished)
            if hasattr(self.settings_dialog, "destroyed"):
                self.settings_dialog.destroyed.connect(self._trim_memory)
        elif not self.settings_dialog.isVisible():
            self.settings_dialog._load_values()
        self._notify_secret_error_if_needed()
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    def _on_settings_finished(self, *_args) -> None:
        """Destroy the closed Settings dialog so Wayland SHM buffers and widget memory are reclaimed."""
        dialog = self.settings_dialog
        self.settings_dialog = None
        if dialog is not None and hasattr(dialog, "deleteLater"):
            try:
                dialog.deleteLater()
            except RuntimeError:
                pass
        self._trim_memory()

    def _on_config_updated(self) -> None:
        if not self._can_edit_settings():
            return
        self._notify_secret_error_if_needed()
        self.sound.enabled = self.config.get("sound_effects", True)
        self.injector.restore_clipboard = self.config.get("restore_clipboard", False)
        
        # Re-initialize injector if terminal paste mode changed
        new_term_mode = self.config.get("terminal_paste_mode", False)
        if getattr(self.injector._backend, "terminal_paste", False) != new_term_mode:
            self.injector = TextInjector(
                restore_clipboard=self.config.get("restore_clipboard", False),
                terminal_paste_mode=new_term_mode
            )

        # Update audio input device if changed
        if not self.recorder.has_pending_audio and self._recorder_outdated():
            self.recorder.terminate()
            self.recorder = self._new_recorder()
        # Invalidate cached services so they pick up new config on next use
        for service in (self._gemini_service, self._groq_service, self._openai_service, self._claude_service):
            if service is not None:
                service._session.close()
        self._gemini_service = None
        self._groq_service = None
        self._openai_service = None
        self._claude_service = None
        self._codex_service = None
        self._agy_service = None
        # Refresh hotkey manager
        old_hotkey = getattr(self.hotkey_mgr, "hotkey_str", "")
        new_hotkey = self.config.get("hotkey", "Ctrl+Alt+Space")
        if old_hotkey and new_hotkey != old_hotkey:
            from .platform.shortcuts import sync_kde_shortcut
            if sync_kde_shortcut(new_hotkey) is False:
                self._notify_recovery(
                    f"Kısayol çakışması: {new_hotkey} başka bir uygulama tarafından kullanılıyor. "
                    "Farklı bir kısayol seçin veya Sistem Ayarları -> Kısayollar'dan atayın."
                )
        self.hotkey_mgr.stop()
        self.hotkey_mgr = HotkeyManager(
            hotkey_str=new_hotkey,
            trigger_mode=self.config.get("trigger_mode", "toggle"),
            on_toggle=lambda: self.signals.toggle_received.emit(),
            on_press=lambda: self.signals.start_received.emit(),
            on_release=lambda: self.signals.stop_received.emit(),
            on_notify_running=lambda: self.signals.notify_received.emit(),
            on_open_settings=lambda: self.signals.settings_received.emit(),
            on_trigger=lambda kind, source: self.signals.trigger_received.emit(kind, source),
            on_status=lambda status: self.signals.hotkey_health.emit(status)
        )
        if not self.hotkey_mgr.start():
            self._notify_recovery("Kısayol iletişimi başlatılamadı. Kâtip'i yeniden açın.")

    def _can_edit_settings(self) -> bool:
        return not (self.is_busy_processing or self.recorder.is_recording or self.recorder.is_capturing)

    def quit(self) -> None:
        if self.is_busy_processing:
            self.cancel_processing()
            self._notify_recovery("İşlem iptal ediliyor; kayıt Son Sonuç menüsünde korunuyor.")
            return
        if self.recorder.is_recording:
            try:
                self.stop_recording_and_process(source="quit")
                return
            except RuntimeError as error:
                self._on_processing_error(str(error))
                return
            self.tray.set_recording(False)
        if self.pending_audio or self.recorder.has_pending_audio:
            self._notify_recovery("Çıkmadan önce Son Sonuç menüsünden kaydı kaydedin veya temizleyin.")
            self.show_last_result()
            return
        self.session.transition(State.SHUTTING_DOWN)
        if getattr(self, "_update_timer", None) is not None:
            self._update_timer.stop()
        if getattr(self, "update_toast", None) is not None:
            try:
                self.update_toast.close()
            except RuntimeError:
                pass
            self.update_toast = None
        self.hotkey_mgr.stop()
        if hasattr(self.pill, "close"):
            self.pill.close()
        self.recorder.terminate()
        self._pool.shutdown(wait=False, cancel_futures=True)
        for service in (self._gemini_service, self._groq_service, self._openai_service, self._claude_service):
            if service is not None:
                service._session.close()
        self.last_text = ""
        self.last_groq_result = None
        self._record_app_stopped()
        self.q_app.quit()

    def _record_app_stopped(self) -> None:
        if not getattr(self, "_app_stopped", True):
            self._app_stopped = True
            self.app_diagnostics.event("app_stopped")
