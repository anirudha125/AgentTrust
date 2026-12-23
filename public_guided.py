"""Fixed guided-only entry point for the published Docker demo."""

import os

import uvicorn

from api import create_app


if __name__ == "__main__":
    host = os.environ.get("AGENTTRUST_BROWSER_HOST", "127.0.0.1")
    port = os.environ.get("AGENTTRUST_PORT", "8502")
    uvicorn.run(create_app(published_authority=f"{host}:{port}"), host="0.0.0.0", port=8501,
                workers=1, proxy_headers=False, limit_concurrency=64, timeout_keep_alive=5)
