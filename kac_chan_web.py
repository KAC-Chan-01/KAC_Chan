"""Placeholder entry point for kac-chan-web.service.

Keeps the systemd service cleanly active while the FastAPI + HTMX web client
is being built (an empty 0-byte script would exit immediately and trigger
systemd restart loops).
"""

import signal
import sys
import time


def _handle_stop(signum, _frame):
    print(f"[WEB] Received signal {signum}. Stopping placeholder web service...")
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    print("[WEB] kac_chan_web.py placeholder running — waiting for FastAPI web client.")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
