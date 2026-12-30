"""Entry point for kac-chan-web.service — serves the KAC Chan FastAPI dashboard on 127.0.0.1:8080."""

import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
env_file = BASE_DIR / ".env" if (BASE_DIR / ".env").exists() else BASE_DIR / "token.env"
load_dotenv(env_file)

WEB_HOST = os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))


def main() -> None:
    print(f"[WEB] Starting KAC Chan Web Dashboard on http://{WEB_HOST}:{WEB_PORT} (Cloudflare Tunnel target)")
    uvicorn.run(
        "web_client.app:app",
        host=WEB_HOST,
        port=WEB_PORT,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_graceful_shutdown=3,
    )


if __name__ == "__main__":
    main()
