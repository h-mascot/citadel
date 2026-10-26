#!/usr/bin/env python3
"""Measure a Codex echo frame; success requires an exact answer and trace ID.

Use --dry-run for local size checks. Live use needs a separately authorized
service URL; credentials are optional via CITADEL_API_KEY, never printed.
"""
import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid

EXPECTED_ANSWER = "FRAME_CANARY_OK"
FRAME_LIMIT = 4 * 1024 * 1024
ENVELOPE_RESERVE = 1024


def build_request(size_kib, model="citadel/gpt61-sol"):
    if type(size_kib) is not int or not 1 <= size_kib <= 4096:
        raise ValueError("size_kib must be between 1 and 4096")
    blob_bytes = size_kib * 1024
    # token_hex(n) emits 2*n ASCII bytes, not n KiB.
    blob = secrets.token_hex(blob_bytes // 2)
    assert len(blob.encode("utf-8")) == blob_bytes
    content = (f"Reply with exactly {EXPECTED_ANSWER}, with no other text. Do not quote the blob.\n"
               f"<blob>\n{blob}\n</blob>\nReply with exactly {EXPECTED_ANSWER}.")
    body = {"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": 32}
    encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
    serialized_input = json.dumps([{"type": "text", "text": "user: " + content}], separators=(",", ":")).encode("utf-8")
    assert len(encoded) > blob_bytes
    return encoded, {
        "requested_kib": size_kib,
        "blob_bytes": blob_bytes,
        "user_message_bytes": len(content.encode("utf-8")),
        "http_body_bytes": len(encoded),
        "estimated_echo_bytes_with_reserve": len(serialized_input) + ENVELOPE_RESERVE + 258,
    }, blob[:64]


def validate_response(status, headers, data, measurements, blob_prefix):
    choice = data.get("choices", [{}])[0]
    content = choice.get("message", {}).get("content")
    trace_id = headers.get("X-Citadel-Trace-Id", "")
    try:
        uuid.UUID(trace_id)
        valid_trace = True
    except (ValueError, TypeError, AttributeError):
        valid_trace = False
    try:
        frame_bytes = int(headers.get("X-Citadel-Codex-Frame-Bytes", "0"))
    except (ValueError, TypeError):
        frame_bytes = 0
    quoted = isinstance(content, str) and blob_prefix in content
    exact_answer = content == EXPECTED_ANSWER
    terminal_completed = choice.get("finish_reason") == "stop"
    measured_large_frame = 1_048_576 < frame_bytes < FRAME_LIMIT and frame_bytes >= measurements["blob_bytes"]
    return {
        **measurements, "status": status, "trace_id": trace_id if valid_trace else None,
        "actual_frame_bytes": frame_bytes, "exact_answer": exact_answer,
        "terminal_completed": terminal_completed, "quoted_blob": quoted,
        "ok": status == 200 and valid_trace and exact_answer and terminal_completed and measured_large_frame and not quoted,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("size_kib", type=int, nargs="?", default=1600)
    parser.add_argument("--url", help="Explicit live /v1/chat/completions URL")
    parser.add_argument("--model", default="citadel/gpt61-sol")
    parser.add_argument("--timeout", type=float, default=3905)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    encoded, measurements, prefix = build_request(args.size_kib, args.model)
    fits = measurements["estimated_echo_bytes_with_reserve"] < FRAME_LIMIT
    if args.dry_run:
        print(json.dumps({**measurements, "fits_frame_contract": fits, "live_acceptance": False}, sort_keys=True))
        return 0 if fits else 1
    if not fits:
        parser.error("serialized input and envelope exceed the frame contract")
    if not args.url:
        parser.error("--url is required for a live canary")
    headers = {"Content-Type": "application/json", "X-Citadel-Caller": "frame-canary"}
    key = os.environ.get("CITADEL_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(args.url, data=encoded, headers=headers, method="POST")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            receipt = validate_response(response.status, response.headers, json.loads(response.read()), measurements, prefix)
    except Exception as error:
        # Never print raw response bodies or exception messages containing input.
        receipt = {**measurements, "ok": False, "error_type": type(error).__name__, "status": getattr(error, "code", None)}
    receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
    print(json.dumps(receipt, sort_keys=True))
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
