"""Each web entry point serves its own files and public runtime settings."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.test_telegram_processes import free_port

SERVICES = Path(__file__).resolve().parents[1] / "services"


@pytest.mark.parametrize(("role", "chat"), [("pwa", "/"), ("widget", "/chat")])
def test_isolated_web_package(tmp_path, role, chat):
    folder = shutil.copytree(SERVICES / role, tmp_path / role,
                             ignore=shutil.ignore_patterns(".env", "*.local.toml", "__pycache__"))
    port = free_port()
    api_url = "http://127.0.0.1:8100"
    env = dict(os.environ, PORT=str(port), VIAPOL_API_URL=api_url, VIAPOL_BIND="127.0.0.1")
    env.pop("PYTHONPATH", None)
    with subprocess.Popen([sys.executable, str(folder / "main.py")], cwd=tmp_path, env=env) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=1, trust_env=False) as client:
                for _ in range(60):
                    try:
                        r = client.get("/runtime.json")
                        break
                    except httpx.ConnectError:
                        time.sleep(0.05)
                else:
                    pytest.fail(f"{role} failed to start from its own directory")
                assert json.loads(r.content) == {"api": api_url, "role": role}
                assert "виаполь" in client.get(chat).raise_for_status().text.casefold()
                for asset in ("/app.js", "/style.css"):
                    client.get(asset).raise_for_status()
                assert client.get("/config/defaults.toml").status_code == 404
        finally:
            process.terminate()
