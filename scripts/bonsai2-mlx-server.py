#!/usr/bin/env python3
"""OpenAI-compatible server for Bonsai 2 MLX packs (prism_hadamard_qwen35).

Stock mlx_lm/mlx_vlm servers CANNOT serve these packs: the weights are stored in
a rotated (Hadamard) basis and only the loader bundled in the pack applies the
matching activation transform. Serving through a stock loader returns wrong
output with no error. This server loads via the pack's own runtime/ loader
(vision_artifact.load_vl_model) and generates via mlx_vlm.

CLI mimics rapid-mlx (`serve <model_dir> --served-model-name ... --host ...
--port ... --max-tokens ... --default-temperature ... --default-top-p ...`)
so the standard rapidmlx-leased-server.py lease wrapper can parent it unchanged.
rapid-mlx-specific flags (--reasoning-parser, --tool-call-parser,
--enable-auto-tool-choice, --log-level) are accepted and ignored.
--no-thinking appends an empty <think></think> block (demo-recommended path).

Endpoints: GET /health, GET /v1/models, POST /v1/chat/completions (non-streaming).
Thinking output is split into reasoning_content, mirroring llama.cpp's qwen3
reasoning parser, so the benchmark runner sees the same shape as the GGUF lane.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MANIFEST_CANDIDATES = [
    Path("/Users/enterprise/Code/Bonsai-demo/scripts/bonsai2-runtime.sha256"),
]

THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def verify_runtime(runtime: Path) -> None:
    """Refuse to import pack loader code that is not the pinned revision."""
    if os.environ.get("BONSAI_SKIP_RUNTIME_CHECK") == "1":
        return
    manifest = next((m for m in MANIFEST_CANDIDATES if m.is_file()), None)
    if manifest is None:
        sys.exit("bonsai2 runtime manifest missing; cannot verify pack loader.")
    expected: dict[str, str] = {}
    for line in manifest.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            digest, name = line.split(None, 1)
            expected[name.strip()] = digest
    found = {f.name for f in runtime.glob("*.py")}
    problems = []
    for name in sorted(set(expected) | found):
        if name not in expected:
            problems.append(f"  {name}: not in manifest")
        elif name not in found:
            problems.append(f"  {name}: in manifest but missing")
        else:
            digest = hashlib.sha256((runtime / name).read_bytes()).hexdigest()
            if digest != expected[name]:
                problems.append(f"  {name}: {digest} != {expected[name]}")
    if problems:
        sys.exit("Pack loader failed manifest verification:\n" + "\n".join(problems))


class Engine:
    def __init__(self, model_dir: str, model_id: str, max_tokens: int,
                 temperature: float, top_p: float, top_k: int, no_thinking: bool):
        pack = Path(model_dir).resolve()
        cfg = json.loads((pack / "config.json").read_text())
        if cfg.get("model_type") != "prism_hadamard_qwen35":
            sys.exit(f"not a Bonsai 2 MLX pack: model_type={cfg.get('model_type')!r}")
        verify_runtime(pack / "runtime")
        sys.path.insert(0, str(pack / "runtime"))
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

        import mlx.core as mx
        mx.set_default_device(mx.gpu)
        self._mx = mx  # thread-local RNG: reseed per request (see chat())
        from vision_artifact import load_vl_model, chat_config  # noqa: E402
        from mlx_vlm.prompt_utils import apply_chat_template  # noqa: E402
        global generate_mod
        from mlx_vlm import generate as _generate  # noqa: E402
        globals()["_generate"] = _generate

        self._apply_chat_template = apply_chat_template
        started = time.time()
        self.model, self.processor, self.config = load_vl_model(str(pack))
        self.chat_config = chat_config(self.config)
        print(f"[bonsai2-mlx] loaded {pack.name} in {time.time()-started:.0f}s", flush=True)

        self.model_id = model_id
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.no_thinking = no_thinking
        self.lock = threading.Lock()
        self.tokenizer = getattr(self.processor, "tokenizer", self.processor)

    def _count(self, text: str) -> int:
        try:
            return len(self.tokenizer.encode(text, add_special_tokens=False))
        except TypeError:
            try:
                return len(self.tokenizer.encode(text))
            except Exception:
                return max(1, len(text) // 4)

    def chat(self, body: dict) -> dict:
        messages = body.get("messages") or []
        prompt_text = "\n".join(
            str(m.get("content", "")) for m in messages if m.get("role") != "system"
        ) or "\n".join(str(m.get("content", "")) for m in messages)
        prompt = self._apply_chat_template(
            self.processor, self.chat_config, prompt_text, num_images=0
        )
        if self.no_thinking:
            prompt += "<think>\n\n</think>\n\n"

        max_tokens = int(body.get("max_tokens") or self.max_tokens)
        temperature = float(body.get("temperature", self.temperature))
        top_p = float(body.get("top_p", self.top_p))

        # MLX RNG is thread-local and every fresh thread starts from the SAME
        # default state, so without reseeding every request samples identically.
        self._mx.random.seed(int.from_bytes(os.urandom(4), "little"))

        with self.lock:
            started = time.time()
            out = _generate(
                self.model, self.processor, prompt, [],
                max_tokens=max_tokens, temperature=temperature,
                top_p=top_p, top_k=self.top_k, verbose=False,
            )
            full = out if isinstance(out, str) else getattr(out, "text", str(out))
            wall = time.time() - started

        m = THINK_RE.search(full)
        if m:
            reasoning, content = m.group(1).strip(), THINK_RE.sub("", full, count=1).strip()
        else:
            idx = full.find("</think>")
            if idx >= 0:
                reasoning = full[:idx].replace("<think>", "").strip()
                content = full[idx + len("</think>"):].strip()
            else:
                reasoning, content = "", full.strip()

        message: dict = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        return {
            "id": f"chatcmpl-bonsai2-{int(time.time()*1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.model_id,
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": self._count(prompt),
                "completion_tokens": self._count(full),
                "total_tokens": self._count(prompt) + self._count(full),
            },
            "_wall_seconds": round(wall, 1),
        }


ENGINE: Engine | None = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print(f"[bonsai2-mlx] {self.command} {self.path}", flush=True)

    def _send(self, code: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        elif self.path == "/v1/models":
            self._send(200, {"object": "list",
                             "data": [{"id": ENGINE.model_id, "object": "model"}]})
        else:
            self._send(404, {"error": {"message": f"no route {self.path}"}})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"message": f"no route {self.path}"}})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            self._send(200, ENGINE.chat(body))
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": {"message": f"{type(exc).__name__}: {exc}"}})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("serve_cmd")
    p.add_argument("model_dir")
    p.add_argument("--served-model-name", dest="model_id", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--max-tokens", type=int, default=16000)
    p.add_argument("--default-temperature", dest="temperature", default="0.7")
    p.add_argument("--default-top-p", dest="top_p", default="0.8")
    p.add_argument("--default-top-k", dest="top_k", type=int, default=20)
    p.add_argument("--no-thinking", action="store_true", default=True)
    args, _unknown = p.parse_known_args()

    global ENGINE
    ENGINE = Engine(args.model_dir, args.model_id, args.max_tokens,
                    float(args.temperature), float(args.top_p),
                    args.top_k, args.no_thinking)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[bonsai2-mlx] serving {args.model_id} on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
