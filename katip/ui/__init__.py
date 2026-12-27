"""
UI components for Katip (Floating Pill, System Tray, Settings).
"""

__all__ = ["FloatingPill", "TrayIcon", "SettingsDialog"]


def __getattr__(name: str):
    if name == "FloatingPill":
        from .pill import FloatingPill
        return FloatingPill
    if name == "TrayIcon":
        from .tray import TrayIcon
        return TrayIcon
    if name == "SettingsDialog":
        from .settings import SettingsDialog
        return SettingsDialog
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
