import json
import os
import tomllib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


def settings():
    with (ROOT / "config/defaults.toml").open("rb") as source:
        values = tomllib.load(source)
    local = ROOT / "config/server.local.toml"
    if local.is_file():
        with local.open("rb") as source:
            values.update(tomllib.load(source))
    return values


class WebServer(ThreadingHTTPServer):
    api_url: str


class Assets(SimpleHTTPRequestHandler):
    server: WebServer

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "static"), **kwargs)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/runtime.json":
            body = json.dumps({"api": self.server.api_url, "role": "pwa"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def translate_path(self, path):
        if urlsplit(path).path in {"/", "/chat"}:
            return str(ROOT / "static/chat.html")
        return super().translate_path(path)

    def list_directory(self, path):
        self.send_error(404)


if __name__ == "__main__":
    config = settings()
    server = WebServer(
        (os.environ.get("VIAPOL_BIND", config["bind"]),
         int(os.environ.get("PORT", config["port"]))), Assets,
    )
    server.api_url = os.environ.get("VIAPOL_API_URL", config["api_url"]).rstrip("/")
    with server:
        server.serve_forever()
