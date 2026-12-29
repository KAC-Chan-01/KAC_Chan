import os
import subprocess
import sys
import time
from pathlib import Path

PIP_FLAGS = ["--break-system-packages"] if sys.platform != "win32" and sys.prefix == sys.base_prefix else []

try:
    import psutil
except ImportError:
    print("[INIT] 'psutil' not found. Installing...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", *PIP_FLAGS, "psutil"])
    import psutil

REPO_DIR = Path(__file__).resolve().parent
TARGET_SCRIPT = "kac_chan_pc.py"
CHECK_INTERVAL = 60  # seconds (60/hour, 1,440/day)


def run_git(*args: str) -> tuple[int, str]:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
    )
    output = (result.stdout or result.stderr).strip()
    return result.returncode, output


def get_commit(ref: str) -> str | None:
    code, output = run_git("rev-parse", ref)
    return output if code == 0 and output else None


def check_for_remote_update() -> tuple[str | None, str | None]:
    code, output = run_git("fetch", "--quiet")
    if code != 0:
        print(f"[WARN] git fetch failed: {output}")
        return None, None

    local_commit = get_commit("HEAD")
    remote_commit = get_commit("@{u}")
    if not local_commit or not remote_commit:
        print("[WARN] Could not determine local or upstream Git commit. Make sure an upstream branch is set.")
        return None, None

    return local_commit, remote_commit


def pull_latest(old_commit: str, new_commit: str) -> bool:
    code, output = run_git("pull", "--ff-only")
    if code != 0:
        print(f"[ERROR] git pull failed:\n{output}")
        return False

    print(f"[UPDATE] Pulled latest changes:\n{output}")

    # Reinstall packages only if requirements.txt changed in this update
    diff_code, changed_files = run_git("diff", "--name-only", old_commit, new_commit)
    if diff_code == 0 and "requirements.txt" in changed_files.splitlines():
        print("[UPDATE] requirements.txt changed. Installing updated dependencies...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", *PIP_FLAGS, "-r", str(REPO_DIR / "requirements.txt")],
            cwd=REPO_DIR,
        )
    return True


def kill_bot_processes(process: subprocess.Popen | None = None):
    targets: list[psutil.Process] = []
    my_pid = os.getpid()

    # 1. Include the tracked process and any child processes
    if process is not None and process.poll() is None:
        try:
            parent = psutil.Process(process.pid)
            targets.extend(parent.children(recursive=True))
            targets.append(parent)
        except psutil.NoSuchProcess:
            pass

    # 2. Catch any stray processes running TARGET_SCRIPT
    seen_pids = {p.pid for p in targets}
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            if proc.pid == my_pid or proc.pid in seen_pids:
                continue
            cmdline = proc.info.get("cmdline") or []
            if any(TARGET_SCRIPT in arg for arg in cmdline):
                targets.append(proc)
                seen_pids.add(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not targets:
        return

    # Ask politely first, then force-kill anything still alive after 5 seconds
    for proc in targets:
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            pass

    _, alive = psutil.wait_procs(targets, timeout=5)
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass


def start_bot() -> subprocess.Popen:
    print(f"[START] Launching {TARGET_SCRIPT}...")
    env = os.environ.copy()
    if sys.platform != "win32":
        env.setdefault("MALLOC_ARENA_MAX", "2")
    return subprocess.Popen([sys.executable, str(REPO_DIR / TARGET_SCRIPT)], cwd=REPO_DIR, env=env)


def main():
    kill_bot_processes()  # Clean up any leftover instance before starting
    process = start_bot()
    print(f"[INIT] Watching GitHub repo every {CHECK_INTERVAL}s...")

    try:
        while True:
            time.sleep(CHECK_INTERVAL)

            local_commit, remote_commit = check_for_remote_update()
            if local_commit and remote_commit and local_commit != remote_commit:
                print(f"[UPDATE] New commit detected: {local_commit[:7]} -> {remote_commit[:7]}")
                print("[UPDATE] Stopping bot processes...")
                kill_bot_processes(process)

                if pull_latest(local_commit, remote_commit):
                    process = start_bot()
                else:
                    print("[WARN] Restarting previous version after failed pull...")
                    process = start_bot()
                continue

            # Auto-restart if the bot crashed unexpectedly
            if process.poll() is not None:
                print(f"[WARN] {TARGET_SCRIPT} exited with code {process.returncode}. Restarting...")
                process = start_bot()

    except KeyboardInterrupt:
        print("\n[EXIT] Shutting down launcher and stopping bot...")
        kill_bot_processes(process)


if __name__ == "__main__":
    main()
