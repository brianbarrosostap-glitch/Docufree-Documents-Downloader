"""
run.py — Custom launcher for Windows compatibility.

On Windows, Python's asyncio SelectorEventLoop cannot spawn subprocesses.
Playwright needs subprocess support to launch Chromium. This launcher ensures
the ProactorEventLoop is active before uvicorn initialises anything.

Usage:
    python run.py
"""
import asyncio
import sys
import warnings

# ── Windows: force ProactorEventLoop BEFORE uvicorn touches the loop ──────────
# ProactorEventLoop supports subprocess creation; SelectorEventLoop does not.
# set_event_loop_policy is deprecated in Python 3.14 (removed in 3.16), but
# from 3.12 onward ProactorEventLoop is already the Windows default, so the
# call is only needed for Python ≤ 3.11.
if sys.platform == "win32" and sys.version_info < (3, 12):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn  # noqa: E402


if __name__ == "__main__":
    config = uvicorn.Config(
        app="main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,   # --reload spawns a watcher subprocess; keep off on Windows
        log_level="info",
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())
