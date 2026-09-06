"""Isolated primary-503 -> real Enterprise Qwen smoke. Never touches production state."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import urllib.error
import urllib.request

from lmo.catalog import ModelRecord
from lmo.config import load_config
from lmo.server import LMOHTTPServer
from lmo.state import StateStore


class FailedPrimary(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(503)
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"isolated primary failure"}}')

    def log_message(self, *_args):
        pass


def main():
    primary = ThreadingHTTPServer(("127.0.0.1", 0), FailedPrimary)
    threading.Thread(target=primary.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(prefix="citadel-local-smoke-") as directory:
        root = Path(directory)
        config = load_config(Path(__file__).resolve().parents[1] / "config/enterprise.example.json")
        wanted = {"daystrom-dspark-ablit", "dflash2-qwen38"}
        config = replace(config, state_path=root / "state.sqlite", proxy_api_key_env=None)
        config.endpoints[:] = [replace(e, base_url=f"http://127.0.0.1:{primary.server_port}/v1") if e.name == "daystrom-dspark-ablit" else e for e in config.endpoints if e.name in wanted]
        store = StateStore(config.state_path)
        store.save_catalog([ModelRecord(id=f"{e.name}/{e.static_models[0]}", provider=e.name, endpoint=e.base_url, route_model=e.static_models[0], configured=True, routeable=True, healthy=True, loaded=True, state="ready", benchmark_eligible=False, expose_to_openclaw=False, failure_domain=e.failure_domain) for e in config.endpoints])
        server = LMOHTTPServer(("127.0.0.1", 0), config, store)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/deepseek", "messages": [{"role": "user", "content": "Reply exactly: LOCAL_FALLBACK_OK"}], "max_tokens": 512}).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=125) as response:
                payload = json.loads(response.read())
            print(json.dumps({"status": response.status, "content": payload["choices"][0]["message"].get("content"), "citadel": payload.get("citadel")}, indent=2))
            assert payload["citadel"]["fallback_used"] is True
            assert payload["citadel"]["cloud_fallback_used"] is False
            assert payload["citadel"]["final_model"] == "dflash2-qwen38/Qwen3.8-27B-4bit"
            assert "LOCAL_FALLBACK_OK" in payload["choices"][0]["message"].get("content", "")
        finally:
            server.shutdown()
            server.server_close()
            store.close()
            primary.shutdown()
            primary.server_close()


if __name__ == "__main__":
    main()
