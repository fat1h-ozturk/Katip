# -*- mode: python ; coding: utf-8 -*-
import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import copy_metadata

block_cipher = None
project_root = Path(os.path.abspath(".")).resolve()
sys.path.insert(0, str(project_root))
from katip import __version__

windows_icon = project_root / "assets" / "katip.ico"
macos_icon = project_root / "assets" / "katip.icns"

# Collect assets
datas = [
    (str(project_root / "assets"), "assets"),
]

datas += copy_metadata("soxr") + copy_metadata("numpy") + copy_metadata("keyring", recursive=True)

hiddenimports = [
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "pyaudio",
    "webrtcvad",
    "requests",
    "ctypes",
    "soxr",
    "numpy",
    "PySide6.QtNetwork",
]

if sys.platform.startswith("win"):
    hiddenimports += [
        "pynput", "pynput.keyboard", "pynput.mouse",
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "winsound",
        "keyring.backends.Windows",
        "ctypes.wintypes",
    ]
elif sys.platform == "darwin":
    hiddenimports += [
        "pynput", "pynput.keyboard", "pynput.mouse",
        "keyring.backends.macOS",
        "pynput.keyboard._darwin",
        "pynput.mouse._darwin",
    ]
elif sys.platform.startswith("linux"):
    hiddenimports += [
        "evdev",
        "dbus_next",
        "keyring.backends.SecretService",
        "secretstorage",
        "jeepney",
    ]

a = Analysis(
    [str(project_root / "run_katip.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(project_root / "pyinstaller_hooks")],
    hooksconfig={},
    runtime_hooks=[],
    # Runtime dependencies use importlib.metadata on supported Python versions.
    # Exclude webrtcvad's Python < 3.8 fallback: it otherwise pulls in the
    # pkg_resources runtime hook, which fails with setuptools >= 81.
    # Also exclude unused PySide6 modules (Katip only imports QtCore, QtGui,
    # QtWidgets, QtNetwork, and QtDBus).
    excludes=[
        "tkinter",
        "matplotlib",
        "scipy",
        "pandas",
        "pkg_resources",
        "setuptools",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuick3D",
        "PySide6.QtQuickControls2",
        "PySide6.QtQuickWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineQuick",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebChannel",
        "PySide6.QtWebSockets",
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DExtras",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtGraphs",
        "PySide6.QtGraphsWidgets",
        "PySide6.QtSql",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtDesigner",
        "PySide6.QtHelp",
        "PySide6.QtTest",
        "PySide6.QtSensors",
        "PySide6.QtPositioning",
        "PySide6.QtLocation",
        "PySide6.QtBluetooth",
        "PySide6.QtNfc",
        "PySide6.QtSerialPort",
        "PySide6.QtRemoteObjects",
        "PySide6.QtScxml",
        "PySide6.QtStateMachine",
        "PySide6.QtSpatialAudio",
        "PySide6.QtHttpServer",
        "PySide6.QtTextToSpeech",
        "PySide6.QtPrintSupport",
        "PySide6.QtOpenGL",
        "PySide6.QtOpenGLWidgets",
        "PySide6.QtSvg",
        "PySide6.QtSvgWidgets",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Drop unused Qt plugins and their exclusive shared libraries that PyInstaller's
# PySide6.QtGui hook collects unconditionally (for example, QtVirtualKeyboard
# pulls in Qt6Quick/Qt6Qml, and the PDF imageformat plugin pulls in Qt6Pdf).
# Keep Wayland/X11/offscreen/minimal platforms, GTK3/XDG portal platformthemes,
# SVG icon/image plugins (for katip.svg), and Qt6OpenGL (needed by Wayland EGL).
_EXCLUDED_QT_BINARY_SUBSTRINGS = (
    "platforminputcontexts/libqtvirtualkeyboardplugin",
    "platforminputcontexts/qtvirtualkeyboardplugin",
    "imageformats/libqpdf",
    "imageformats/qpdf",
    "imageformats/libqtiff",
    "imageformats/qtiff",
    "imageformats/libqwebp",
    "imageformats/qwebp",
    "imageformats/libqtga",
    "imageformats/qtga",
    "imageformats/libqwbmp",
    "imageformats/qwbmp",
    "platforms/libqlinuxfb",
    "platforms/libqeglfs",
    "platforms/libqminimalegl",
    "platforms/libqvkkhrdisplay",
    "platforms/libqvnc",
    "plugins/egldeviceintegrations/",
    "plugins/qmltooling/",
    "plugins/sqldrivers/",
    "plugins/multimedia/",
    "plugins/printsupport/",
    "plugins/position/",
    "plugins/sensors/",
    "plugins/texttospeech/",
    "plugins/geoservices/",
    "qt6quick",
    "qt6qml",
    "qt6virtualkeyboard",
    "qt6pdf",
    "qt6webengine",
    "qt6webchannel",
    "qt6websockets",
    "qt6multimedia",
    "qt6spatialaudio",
    "qt6sql",
    "qt63d",
    "qt6charts",
    "qt6datavisualization",
    "qt6graphs",
    "qt6designer",
    "qt6help",
    "qt6test",
    "qt6sensors",
    "qt6positioning",
    "qt6location",
    "qt6bluetooth",
    "qt6nfc",
    "qt6serialport",
    "qt6remoteobjects",
    "qt6scxml",
    "qt6statemachine",
    "qt6httpserver",
    "qt6texttospeech",
    "qt6printsupport",
    "qt6eglfs",
    "qtquick.framework",
    "qtqml.framework",
    "qtqmlmodels.framework",
    "qtqmlmeta.framework",
    "qtqmlworkerscript.framework",
    "qtpdf.framework",
    "qtvirtualkeyboard.framework",
    "qtvirtualkeyboardqml.framework",
)


def _is_excluded_qt_binary(path_str):
    normalized = path_str.replace("\\", "/").lower()
    return any(pattern in normalized for pattern in _EXCLUDED_QT_BINARY_SUBSTRINGS)


_removed_binary_paths = set()
_filtered_binaries = []
for _dest, _src, _kind in a.binaries:
    if _is_excluded_qt_binary(_dest):
        _removed_binary_paths.add(_dest.replace("\\", "/"))
    else:
        _filtered_binaries.append((_dest, _src, _kind))
a.binaries = _filtered_binaries


def _keep_data_entry(entry):
    dest, src, kind = entry
    norm_dest = dest.replace("\\", "/")
    norm_src = (src or "").replace("\\", "/")
    # Drop top-level symlinks whose target binary was filtered out above.
    if kind == "SYMLINK" and (
        norm_src in _removed_binary_paths
        or _is_excluded_qt_binary(norm_dest)
        or _is_excluded_qt_binary(norm_src)
    ):
        return False
    low_dest = norm_dest.lower()
    # Keep only English and Turkish Qt base translations; drop QtHelp and unused locales.
    if low_dest.startswith("pyside6/") and "/translations/" in low_dest and low_dest.endswith(".qm"):
        base_name = os.path.basename(low_dest)
        if base_name.startswith("qt_help_"):
            return False
        if not (base_name.endswith("_en.qm") or base_name.endswith("_tr.qm")):
            return False
    return True


a.datas = [entry for entry in a.datas if _keep_data_entry(entry)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if sys.platform.startswith("linux"):
    # Use onedir on Linux so installed packages run directly from /usr/lib/katip
    # without extracting ~200+ MiB into RAM-backed /tmp tmpfs on every launch.
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="Katip",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="Katip",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="Katip",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=(
            str(windows_icon) if sys.platform.startswith("win") and windows_icon.exists()
            else str(macos_icon) if sys.platform == "darwin" and macos_icon.exists()
            else None
        ),
    )

    if sys.platform == "darwin":
        app = BUNDLE(
            exe,
            name="Katip.app",
            icon=str(macos_icon) if macos_icon.exists() else None,
            bundle_identifier="com.talktowrite.katip",
            version=__version__,
            info_plist={
                "CFBundleDisplayName": "Kâtip",
                "LSUIElement": True,
                "NSPrincipalClass": "NSApplication",
                "NSMicrophoneUsageDescription": (
                    "Kâtip records audio when you start dictation."
                ),
                "NSAppleEventsUsageDescription": (
                    "Kâtip uses a paste shortcut to insert dictated text into the active app."
                ),
            },
        )
