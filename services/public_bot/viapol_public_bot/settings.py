import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Bootstrap:
    api_url: str
    service_token: str
    bot_token: str
    timeout: float
    retry: float


def load() -> Bootstrap:
    directory = Path(__file__).resolve().parents[1] / "config"
    with (directory / "bootstrap.toml").open("rb") as stream:
        config = tomllib.load(stream)["bootstrap"]
    override = directory / "bootstrap.local.toml"
    if override.is_file():
        with override.open("rb") as stream:
            config.update(tomllib.load(stream)["bootstrap"])
    credentials = []
    for key in ("service_token_env", "bot_token_env"):
        name = config[key]
        secret = os.environ.get(name)
        if not secret:
            raise SystemExit(f"Missing required environment variable: {name}")
        credentials.append(secret)
    url = os.environ.get("VIAPOL_API_URL") or config["api_url"]
    service_token, bot_token = credentials
    return Bootstrap(url.rstrip("/"), service_token, bot_token, float(config["request_timeout_seconds"]), float(config["retry_seconds"]))
