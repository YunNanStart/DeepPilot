# -*- coding: utf-8 -*-
"""Deterministic pytest runner: no PowerShell stderr wrapping, exact exit code, bounded time."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")


def main() -> int:
    args = [PY, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", *sys.argv[1:]]
    timeout = 600
    if "--timeout-s" in args:
        idx = args.index("--timeout-s")
        timeout = int(args[idx + 1])
        del args[idx : idx + 2]
    p = subprocess.run(args, cwd=str(ROOT), timeout=timeout)
    print(f"PT_EXIT={p.returncode}", flush=True)
    return p.returncode


if __name__ == "__main__":
    sys.exit(main())
