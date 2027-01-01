"""Lightweight 60-second GitHub auto-updater for KAC Chan systemd services.

Runs under kac-chan-updater.service. Watches the Git upstream branch, pulls
fast-forward updates, installs updated Python dependencies if requirements.txt
changed, and selectively restarts only the affected systemd service(s):
  - kac-chan-bot.service     (kac_chan_bot.py, bot_functions/, shared_functions/, requirements.txt)
  - kac-chan-web.service     (kac_chan_web.py, web_client/, shared_functions/, requirements.txt)
  - kac-chan-updater.service (run.py)
"""

import subprocess
import sys
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
CHECK_INTERVAL = 60  # seconds

BOT_SERVICE = "kac-chan-bot.service"
WEB_SERVICE = "kac-chan-web.service"
UPDATER_SERVICE = "kac-chan-updater.service"

PIP_FLAGS = ["--break-system-packages"] if sys.platform != "win32" and sys.prefix == sys.base_prefix else []


def run_cmd(*args: str, cwd: Path | None = None, timeout: int = 120) -> tuple[int, str]:
    try:
        result = subprocess.run(
            list(args),
            cwd=cwd or REPO_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = (result.stdout or result.stderr).strip()
        return result.returncode, output
    except subprocess.TimeoutExpired:
        return 124, f"Command timed out after {timeout}s: {' '.join(args)}"


def get_commit(ref: str) -> str | None:
    code, output = run_cmd("git", "rev-parse", ref)
    return output if code == 0 and output else None


def check_for_remote_update() -> tuple[str | None, str | None]:
    code, output = run_cmd("git", "fetch", "--quiet")
    if code != 0:
        print(f"[UPDATER] git fetch failed: {output}")
        return None, None

    local_commit = get_commit("HEAD")
    remote_commit = get_commit("@{u}")
    if not local_commit or not remote_commit:
        print("[UPDATER] Could not determine local or upstream Git commit. Ensure an upstream branch is set.")
        return None, None

    return local_commit, remote_commit


def restart_service(service_name: str) -> None:
    if sys.platform == "win32":
        print(f"[UPDATER] (Windows dev) Skipping systemctl restart {service_name}")
        return
    code, output = run_cmd("systemctl", "restart", service_name)
    if code == 0:
        print(f"[UPDATER] Restarted {service_name}")
    else:
        print(f"[UPDATER] Failed to restart {service_name}: {output}")


def determine_affected_services(changed_files: list[str]) -> tuple[bool, bool, bool]:
    """Return (restart_bot, restart_web, restart_updater) based on changed repo paths."""
    restart_bot = False
    restart_web = False
    restart_updater = False

    for path in changed_files:
        norm = path.strip().replace("\\", "/")
        if not norm:
            continue
        if norm == "requirements.txt" or norm.startswith("shared_functions/"):
            restart_bot = True
            restart_web = True
        elif norm == "kac_chan_bot.py" or norm.startswith("bot_functions/"):
            restart_bot = True
        elif norm == "kac_chan_web.py" or norm.startswith("web_client/"):
            restart_web = True
        elif norm == "run.py":
            restart_updater = True

    return restart_bot, restart_web, restart_updater


def apply_update(old_commit: str, new_commit: str) -> None:
    code, output = run_cmd("git", "pull", "--ff-only")
    if code != 0:
        print(f"[UPDATER] git pull --ff-only failed:\n{output}")
        return

    print(f"[UPDATER] Pulled {old_commit[:7]} -> {new_commit[:7]}:\n{output}")

    diff_code, diff_out = run_cmd("git", "diff", "--name-only", old_commit, new_commit)
    changed_files = diff_out.splitlines() if diff_code == 0 else []

    if "requirements.txt" in changed_files:
        print("[UPDATER] requirements.txt changed. Installing dependencies...")
        pip_code, pip_out = run_cmd(
            sys.executable, "-m", "pip", "install", *PIP_FLAGS, "-r", str(REPO_DIR / "requirements.txt")
        )
        if pip_code != 0:
            print(f"[UPDATER] pip install failed (exit {pip_code}) — aborting restart and rolling back:\n{pip_out}")
            rb_code, rb_out = run_cmd("git", "reset", "--hard", old_commit)
            if rb_code != 0:
                print(f"[UPDATER] Rollback to {old_commit[:7]} failed:\n{rb_out}")
            return

    restart_bot, restart_web, restart_updater = determine_affected_services(changed_files)

    if restart_bot:
        restart_service(BOT_SERVICE)
    if restart_web:
        restart_service(WEB_SERVICE)
    if not (restart_bot or restart_web or restart_updater):
        print("[UPDATER] Only docs/non-runtime files changed — no service restart needed.")
    if restart_updater:
        print("[UPDATER] run.py changed — restarting updater service...")
        restart_service(UPDATER_SERVICE)


def main():
    print(f"[UPDATER] Watching GitHub repo every {CHECK_INTERVAL}s (selective systemd restarts)...")
    try:
        while True:
            time.sleep(CHECK_INTERVAL)
            local_commit, remote_commit = check_for_remote_update()
            if local_commit and remote_commit and local_commit != remote_commit:
                print(f"[UPDATER] New commit detected: {local_commit[:7]} -> {remote_commit[:7]}")
                apply_update(local_commit, remote_commit)
    except KeyboardInterrupt:
        print("\n[UPDATER] Shutting down updater.")


if __name__ == "__main__":
    main()
