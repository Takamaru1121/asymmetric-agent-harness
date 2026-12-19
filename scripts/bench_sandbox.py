#!/usr/bin/env python3
import shlex
import shutil
import statistics
import subprocess
import time

IMAGE = "asymmetric-agent-harness-sandbox"
RUNS = 5

PROFILES = [
    {
        "name": "1. Baseline (runc / no-hardening)",
        "cmd": f"docker run --rm {IMAGE} python3 -c \"print('ok')\"",
        "requires_runsc": False,
    },
    {
        "name": "2. Hardened (runc + read_only + cap_drop + net=none)",
        "cmd": f"docker run --rm --read-only --cap-drop=ALL --network=none --user 10001 {IMAGE} python3 -c \"print('ok')\"",
        "requires_runsc": False,
    },
    {
        "name": "3. gVisor (runsc user-space kernel + Hardened)",
        "cmd": f"docker run --rm --runtime=runsc --read-only --cap-drop=ALL --network=none --user 10001 {IMAGE} python3 -c \"print('ok')\"",
        "requires_runsc": True,
    },
]

def has_runsc() -> bool:
    if shutil.which("runsc") is not None:
        return True
    res = subprocess.run(["docker", "info", "--format", "{{.Runtimes}}"], capture_output=True, text=True)
    return "runsc" in res.stdout

def measure(cmd_str: str, runs: int) -> list[float]:
    cmd = shlex.split(cmd_str)
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    latencies = []
    for _ in range(runs):
        t0 = time.perf_counter()
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        latencies.append((time.perf_counter() - t0) * 1000.0)
    return latencies

def main():
    runsc_available = has_runsc()
    print(f"=== Sandbox Isolation & Cold-Start Benchmark (Runs={RUNS}, Image={IMAGE}) ===")
    print(f"gVisor (runsc) detected: {runsc_available}\n")
    print(f"{'Profile':<52} | {'Avg (ms)':>9} | {'Min (ms)':>9} | {'Max (ms)':>9}")
    print("-" * 88)

    base_avg = None
    for p in PROFILES:
        if p["requires_runsc"] and not runsc_available:
            print(f"{p['name']:<52} | {'SKIP (install runsc to benchmark)':>33}")
            continue
        lats = measure(p["cmd"], RUNS)
        avg_ms = statistics.mean(lats)
        if base_avg is None:
            base_avg = avg_ms
        diff = f" ({avg_ms - base_avg:+.1f}ms)" if avg_ms != base_avg else ""
        print(f"{p['name']:<52} | {avg_ms:>8.1f} | {min(lats):>8.1f} | {max(lats):>8.1f}{diff}")

if __name__ == "__main__":
    main()
