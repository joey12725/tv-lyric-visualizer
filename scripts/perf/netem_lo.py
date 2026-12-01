"""Shape only one TCP port on the loopback device.

Other loopback traffic (including a browser's debugging port) is left alone.
The qdisc is removed by ``clear``; ``lo`` is expected to start and end as
``noqueue``.
"""

from __future__ import annotations

import subprocess


def _run(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sudo", "-n", *args], check=check, text=True, capture_output=True)


def show() -> str:
    proc = subprocess.run(["tc", "qdisc", "show", "dev", "lo"], check=True, text=True, capture_output=True)
    return proc.stdout.strip()


def clear() -> None:
    """Remove a root qdisc we added. A plain ``noqueue`` device is left as it is."""
    current = show()
    if current.startswith("qdisc noqueue"):
        return
    if "qdisc prio 1:" not in current:
        raise RuntimeError(f"refusing to delete an unexpected lo qdisc: {current}")
    _run(["tc", "qdisc", "del", "dev", "lo", "root"])


def apply(port: int, rate: str, delay_ms: int = 30, jitter_ms: int = 10, loss_pct: float = 0.7) -> None:
    """Limit both directions of ``port`` on lo. ``rate`` is a tc rate such as ``8mbit``."""
    clear()
    # priomap all zeros: unmatched packets stay on band 0 (a normal fifo).
    _run(["tc", "qdisc", "add", "dev", "lo", "root", "handle", "1:", "prio", "bands", "4",
          "priomap", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0"])
    try:
        _run(["tc", "qdisc", "add", "dev", "lo", "parent", "1:4", "handle", "40:", "netem",
              "rate", rate, "delay", f"{int(delay_ms)}ms", f"{int(jitter_ms)}ms", "loss", f"{loss_pct}%"])
        for field in ("sport", "dport"):
            _run(["tc", "filter", "add", "dev", "lo", "protocol", "ip", "parent", "1:", "prio", "1",
                  "u32", "match", "ip", field, str(port), "0xffff", "flowid", "1:4"])
    except Exception:
        clear()
        raise


def change(rate: str, delay_ms: int = 30, jitter_ms: int = 10, loss_pct: float = 0.7) -> None:
    _run(["tc", "qdisc", "change", "dev", "lo", "parent", "1:4", "handle", "40:", "netem",
          "rate", rate, "delay", f"{int(delay_ms)}ms", f"{int(jitter_ms)}ms", "loss", f"{loss_pct}%"])
