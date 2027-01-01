#!/usr/bin/env python3
"""One bounded read-only Linux sample. Pass the four JVM PIDs in guest order.
Run inside the same PID namespace as the voters. Reads procfs counters only.
"""
import argparse
import json
from pathlib import Path
import time


def worker(pid):
    matches = [task for task in (Path("/proc") / str(pid) / "task").iterdir()
               if (task / "comm").read_text().strip() == "common-retired-"]
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one Common retired WAL worker for PID {pid}")
    return matches[0]


def snapshot(pids):
    rows = {}
    for name, pid in zip(("order_a", "order_b", "trade_a", "trade_b"), pids):
        thread = worker(pid)
        # Field 22 follows the closing parenthesis of the process name.
        started = (thread / "stat").read_text().rsplit(")", 1)[1].split()[19]
        counters = dict(line.split(": ") for line in (thread / "io").read_text().splitlines())
        rows[name] = (thread.name, started, {k: int(counters[k]) for k in ("rchar", "read_bytes", "syscr")})
    pressure = next(line for line in Path("/proc/pressure/io").read_text().splitlines() if line.startswith("full "))
    return time.monotonic(), int(pressure.split("total=")[1]), rows


def compare(first, last):
    start, before, old = first
    end, after, new = last
    if end <= start or after < before:
        raise RuntimeError("Invalid pressure sample")
    delta = {}
    for name, (tid, started, row) in old.items():
        if new[name][:2] != (tid, started):
            raise RuntimeError(f"Worker changed during measurement: {name}")
        delta[name] = {k: new[name][2][k] - row[k] for k in row}
        if min(delta[name].values()) < 0:
            raise RuntimeError("I/O counter reset")
    total = {key: sum(row[key] for row in delta.values()) for key in next(iter(delta.values()))}
    return {"elapsed_s": round(end - start, 3), "workers": delta, "total": total,
            "guest_io_full_pct": round((after - before) / (end - start) / 10000, 3)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seconds", type=int)
    parser.add_argument("pids", nargs=4, type=int, help="Order A, Order B, Trade A, Trade B")
    args = parser.parse_args()
    if not 1 <= args.seconds <= 3600 or min(args.pids) <= 0 or len(set(args.pids)) != 4:
        parser.error("Provide 1–3600 seconds and four distinct positive PIDs")
    baseline = snapshot(args.pids)
    time.sleep(args.seconds)
    print(json.dumps(compare(baseline, snapshot(args.pids)), sort_keys=True))
