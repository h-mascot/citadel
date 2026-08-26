from __future__ import annotations

import re
import subprocess
from typing import Any


def _run(cmd: list[str], timeout: int = 5) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def macos_memory_status() -> dict[str, Any]:
    """Best-effort macOS RAM/swap snapshot using stdlib subprocesses only."""
    result: dict[str, Any] = {"ok": True, "source": "macos_vm_stat_sysctl", "errors": []}
    try:
        rc, out, err = _run(["/usr/bin/vm_stat"])
        if rc != 0:
            result["errors"].append(f"vm_stat_rc={rc}: {err[-300:]}")
        page_size = 16384
        m = re.search(r"page size of (\d+) bytes", out)
        if m:
            page_size = int(m.group(1))
        pages: dict[str, int] = {}
        for line in out.splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            num = re.sub(r"[^0-9]", "", raw)
            if num:
                pages[key.strip()] = int(num)
        immediately_free_pages = pages.get("Pages free", 0) + pages.get("Pages speculative", 0)
        inactive_pages = pages.get("Pages inactive", 0)
        purgeable_pages = pages.get("Pages purgeable", 0)
        reclaimable_pages = immediately_free_pages + inactive_pages + purgeable_pages
        compressed_pages = pages.get("Pages occupied by compressor", 0)
        result["page_size"] = page_size
        result["free_gb"] = round(reclaimable_pages * page_size / 1024**3, 3)
        result["immediate_free_gb"] = round(immediately_free_pages * page_size / 1024**3, 3)
        result["inactive_gb"] = round(inactive_pages * page_size / 1024**3, 3)
        result["purgeable_gb"] = round(purgeable_pages * page_size / 1024**3, 3)
        result["compressor_gb"] = round(compressed_pages * page_size / 1024**3, 3)
    except Exception as exc:  # noqa: BLE001 - diagnostic surface
        result["ok"] = False
        result["errors"].append(f"vm_stat_error={type(exc).__name__}: {exc}")

    try:
        rc, out, err = _run(["/usr/sbin/sysctl", "vm.swapusage"])
        if rc != 0:
            result["errors"].append(f"swap_rc={rc}: {err[-300:]}")
        m = re.search(r"used = ([0-9.]+)([MG])", out)
        if m:
            value = float(m.group(1))
            result["swap_used_gb"] = round(value / 1024 if m.group(2) == "M" else value, 3)
    except Exception as exc:  # noqa: BLE001
        result["ok"] = False
        result["errors"].append(f"swap_error={type(exc).__name__}: {exc}")
    return result


def evaluate_ram_gate(metrics: dict[str, Any], gate: dict[str, float]) -> dict[str, Any]:
    min_free = float(gate.get("min_free_gb", 0) or 0)
    max_swap = float(gate.get("max_swap_used_gb", 0) or 0)
    max_compressor = float(gate.get("max_compressor_gb", 0) or 0)
    violations: list[str] = []
    free = metrics.get("free_gb")
    swap = metrics.get("swap_used_gb")
    compressor = metrics.get("compressor_gb")
    if not metrics.get("ok", True) and (min_free or max_swap or max_compressor):
        violations.append("metrics_unavailable")
    if min_free and free is not None and float(free) < min_free:
        violations.append(f"free_gb_below_min:{free}<{min_free}")
    if max_swap and swap is not None and float(swap) > max_swap:
        violations.append(f"swap_used_gb_above_max:{swap}>{max_swap}")
    if max_compressor and compressor is not None and float(compressor) > max_compressor:
        violations.append(f"compressor_gb_above_max:{compressor}>{max_compressor}")
    return {"ok": not violations, "violations": violations, "gate": gate, "metrics": metrics}
