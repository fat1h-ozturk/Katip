"""Version/status entry points must not start the GUI or touch production state."""
import os
import subprocess
import sys


def test_version_does_not_import_gui_or_audio_engines(tmp_path):
    code = '''import sys, runpy
class Block:
 def find_spec(self, fullname, path=None, target=None):
  if fullname in ('katip.app', 'pyaudio', 'PySide6'):
   raise AssertionError('GUI engine loaded for --version')
sys.meta_path.insert(0, Block())
sys.argv = ['katip', '--version']
runpy.run_module('katip', run_name='__main__')
'''
    env = dict(os.environ, KATIP_PROFILE='ci-smoke', XDG_CONFIG_HOME=str(tmp_path))
    result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith('Katip ')
    assert not list(tmp_path.iterdir())


def test_candidate_status_cannot_control_production_instance(tmp_path):
    env = dict(os.environ, KATIP_PROFILE='ci-smoke', XDG_CONFIG_HOME=str(tmp_path))
    result = subprocess.run([sys.executable, '-m', 'katip', '--status'], env=env, capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0
    assert 'Kapalı' in result.stdout
    assert not list(tmp_path.iterdir())


def test_configure_glibc_allocator_safety(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock
    import katip.__main__ as main_module

    # Linux with working glibc mallopt
    monkeypatch.setattr(main_module.sys, 'platform', 'linux')
    fake_libc = SimpleNamespace(mallopt=Mock(return_value=1))
    cdll = Mock(return_value=fake_libc)
    monkeypatch.setattr(ctypes, 'CDLL', cdll)
    main_module._configure_glibc_allocator()
    cdll.assert_called_once_with('libc.so.6')
    fake_libc.mallopt.assert_called_once_with(-8, 2)

    # Linux where libc.so.6 is unavailable (e.g. musl)
    monkeypatch.setattr(ctypes, 'CDLL', Mock(side_effect=OSError('no glibc')))
    main_module._configure_glibc_allocator()

    # Non-Linux skips libc lookup entirely
    monkeypatch.setattr(main_module.sys, 'platform', 'darwin')
    monkeypatch.setattr(ctypes, 'CDLL', Mock(side_effect=AssertionError('must not call CDLL')))
    main_module._configure_glibc_allocator()


def test_select_window_icon_prefers_png_over_svg(tmp_path):
    from katip.__main__ import _select_window_icon

    assert _select_window_icon(tmp_path) is None

    svg = tmp_path / 'katip.svg'
    svg.write_bytes(b'<svg/>')
    assert _select_window_icon(tmp_path) == svg

    png = tmp_path / 'katip-256.png'
    png.write_bytes(b'\x89PNG')
    assert _select_window_icon(tmp_path) == png
