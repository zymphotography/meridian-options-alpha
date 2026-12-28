"""Sandbox entrypoint for predicted-options-all-week-01.

Locates PREDICTED.json next to this script (falling back to the current working
directory) and copies it byte-for-byte to /output/PREDICTED.json atomically
with file mode 0644. Exits non-zero if PREDICTED.json cannot be found.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import uuid

DEFAULT_OUTPUT_PATH: Path = Path("/output/PREDICTED.json")


def find_predicted_json() -> Path | None:
    """Return PREDICTED.json adjacent to this file, or in the current working directory."""
    candidates = (
        Path(__file__).resolve().parent / "PREDICTED.json",
        Path.cwd() / "PREDICTED.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def atomic_copy_bytes(src: Path, dst: Path, mode: int = 0o644) -> int:
    """Copy src to dst byte-for-byte via an atomic temp file swap with mode 0644."""
    raw_bytes = src.read_bytes()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
        os.chmod(dst, mode)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return len(raw_bytes)


def main(output_path: Path = DEFAULT_OUTPUT_PATH) -> int:
    """Copy PREDICTED.json atomically to output_path or exit non-zero if missing."""
    src = find_predicted_json()
    if src is None:
        print(
            "Error: PREDICTED.json not found next to main.py or in current working directory.",
            file=sys.stderr,
        )
        return 1

    byte_count = atomic_copy_bytes(src, output_path, mode=0o644)
    print(f"Copied {src} -> {output_path} ({byte_count} bytes, mode 0644)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
