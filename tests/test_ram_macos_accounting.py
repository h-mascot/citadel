from __future__ import annotations

from unittest import mock

from lmo.ram import macos_memory_status


def test_macos_memory_status_counts_reclaimable_pages_for_free_gb():
    vm_stat = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                              100.
Pages active:                           2000.
Pages inactive:                         1000.
Pages speculative:                        50.
Pages wired down:                        500.
Pages purgeable:                         200.
Pages occupied by compressor:             10.
"""

    def fake_run(cmd: list[str], timeout: int = 5) -> tuple[int, str, str]:
        if cmd == ["/usr/bin/vm_stat"]:
            return 0, vm_stat, ""
        if cmd == ["/usr/sbin/sysctl", "vm.swapusage"]:
            return 0, "vm.swapusage: total = 2048.00M  used = 512.00M  free = 1536.00M", ""
        raise AssertionError(f"unexpected command: {cmd!r}")

    with mock.patch("lmo.ram._run", side_effect=fake_run):
        status = macos_memory_status()

    page_size = 16_384
    expected_reclaimable_gb = (100 + 50 + 1000 + 200) * page_size / 1024**3
    expected_immediate_gb = (100 + 50) * page_size / 1024**3

    assert status["ok"] is True
    assert status["source"] == "macos_vm_stat_sysctl"
    assert status["free_gb"] == round(expected_reclaimable_gb, 3)
    assert status["immediate_free_gb"] == round(expected_immediate_gb, 3)
    assert status["inactive_gb"] == round(1000 * page_size / 1024**3, 3)
    assert status["purgeable_gb"] == round(200 * page_size / 1024**3, 3)
    assert status["swap_used_gb"] == 0.5
