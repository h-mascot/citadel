#!/usr/bin/env python3
"""Measure a Codex echo frame; success requires an exact answer and trace ID.

Use --dry-run for character and byte counts. The default UTF-8 blob exercises
a >1 MiB frame within Codex 0.159.2's aggregate 1,048,576-character limit.
Live use needs a separately authorized service URL; credentials are optional
via CITADEL_API_KEY, never printed.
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
# Pinned 0.159.2 protocol evidence: aggregate Unicode scalar count, not bytes
# or a per-item limit. This canary budget is not a provider-side input rewrite.
INPUT_CHARACTER_LIMIT = 1_048_576


def build_request(size_kib, model="citadel/gpt61-sol", *, blob_kind="utf8"):
    if type(size_kib) is not int or not 1 <= size_kib <= 4096:
        raise ValueError("size_kib must be between 1 and 4096")
    blob_bytes = size_kib * 1024
    if blob_kind not in {"ascii", "utf8"}:
        raise ValueError("blob_kind must be ascii or utf8")
    # A two-byte scalar separates characters from bytes without extra turns.
    # token_hex(n) emits 2*n ASCII bytes, not n KiB.
    blob = "é" * (blob_bytes // 2) if blob_kind == "utf8" else secrets.token_hex(blob_bytes // 2)
    assert len(blob.encode("utf-8")) == blob_bytes
    content = (f"Reply with exactly {EXPECTED_ANSWER}, with no other text. Do not quote the blob.\n"
               f"<blob>\n{blob}\n</blob>\nReply with exactly {EXPECTED_ANSWER}.")
    body = {"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": 32}
    encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    turn_text = "user: " + content
    # Match the provider's conservative escaped-JSON guard, not the HTTP body
    # or a claimed measured incoming frame. The server supplies that separately.
    serialized_input = json.dumps([{"type": "text", "text": turn_text}], separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    estimated_echo_bytes = len(serialized_input) + ENVELOPE_RESERVE + 258
    assert len(encoded) > blob_bytes
    return encoded, {
        "requested_kib": size_kib,
        "blob_kind": blob_kind,
        "blob_characters": len(blob),
        "blob_bytes": blob_bytes,
        "user_message_characters": len(content),
        "user_message_bytes": len(content.encode("utf-8")),
        "turn_input_characters": len(turn_text),
        "turn_input_utf8_bytes": len(turn_text.encode("utf-8")),
        "http_body_bytes": len(encoded),
        "serialized_input_bytes": len(serialized_input),
        "estimated_echo_bytes_with_reserve": estimated_echo_bytes,
        "fits_frame_contract": estimated_echo_bytes <= FRAME_LIMIT,
        "fits_cli_character_contract": len(turn_text) <= INPUT_CHARACTER_LIMIT,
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
        "ok": status == 200 and valid_trace and exact_answer and terminal_completed and measured_large_frame and not quoted
              and measurements["fits_frame_contract"] and measurements["fits_cli_character_contract"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("size_kib", type=int, nargs="?", default=1152, help="blob UTF-8 bytes in KiB (default: 1152)")
    parser.add_argument("--blob-kind", choices=("utf8", "ascii"), default="utf8")
    parser.add_argument("--url", help="Explicit live /v1/chat/completions URL")
    parser.add_argument("--model", default="citadel/gpt61-sol")
    parser.add_argument("--timeout", type=float, default=3905)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    encoded, measurements, prefix = build_request(args.size_kib, args.model, blob_kind=args.blob_kind)
    fits = measurements["fits_frame_contract"] and measurements["fits_cli_character_contract"]
    if args.dry_run:
        print(json.dumps({**measurements, "actual_frame_bytes": None, "live_acceptance": False}, sort_keys=True))
        return 0 if fits else 1
    if not fits:
        parser.error("input exceeds the pinned CLI character budget or serialized frame budget; inspect --dry-run counts")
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
