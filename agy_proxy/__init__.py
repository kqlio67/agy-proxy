"""
Antigravity Proxy - A versatile proxy for Google Antigravity / Gemini Code Assist.
"""

__version__ = "2.4.0"

import os as _os
import sys as _sys


def _install_clean_interrupt_hook() -> None:
    """Suppresses raw tracebacks on Ctrl+C (KeyboardInterrupt) for CLI invocations."""
    if "pytest" in _sys.modules or _os.environ.get("PYTEST_CURRENT_TEST"):
        return
    orig_hook = _sys.excepthook
    if getattr(orig_hook, "__name__", "") == "_clean_interrupt_excepthook":
        return

    def _clean_interrupt_excepthook(exc_type, exc_value, exc_tb):
        if isinstance(exc_type, type) and issubclass(exc_type, KeyboardInterrupt):
            try:
                _sys.stderr.write("\n[Antigravity Proxy] Operation cancelled by user.\n")
                _sys.stderr.flush()
            except Exception:
                pass
            return
        orig_hook(exc_type, exc_value, exc_tb)

    _sys.excepthook = _clean_interrupt_excepthook


_install_clean_interrupt_hook()

try:
    from agy_proxy.dns_fallback import install_dns_fallback
    install_dns_fallback()
except Exception:
    pass

from agy_proxy.patcher import Patcher

__all__ = ["Patcher"]
