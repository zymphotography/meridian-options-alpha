"""Sandbox entrypoint for Meridian Options Alpha (predicted-options-all-week-01).

Copies ``PREDICTED.json`` sitting next to this script (falling back to the
current working directory) byte-for-byte to ``/output/PREDICTED.json`` with
mode 0644, which the make.fun scorer requires. The live trading bot in
``bot.py`` runs outside the scoring sandbox; nothing else here is scored.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SOURCE_NAME = "PREDICTED.json"
DEFAULT_OUTPUT = Path("/output/PREDICTED.json")


def find_source() -> Path | None:
    """Locate PREDICTED.json beside main.py first, then in the CWD."""
    for candidate in (Path(__file__).resolve().parent / SOURCE_NAME,
                      Path.cwd() / SOURCE_NAME):
        if candidate.is_file():
            return candidate
    return None


def main(output_path: Path = DEFAULT_OUTPUT) -> None:
    """Copy PREDICTED.json to the sandbox output location, mode 0644."""
    src = find_source()
    if src is None:
        print(f"Error: {SOURCE_NAME} not found beside main.py or in {Path.cwd()}",
              file=sys.stderr)
        sys.exit(1)
    payload = src.read_bytes()
    tmp_path: str | None = None
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="wb", dir=str(output_path.parent),
                                         prefix=f".{output_path.name}.",
                                         suffix=".tmp", delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
        os.chmod(output_path, 0o644)
        tmp_path = None
    except OSError as exc:
        print(f"Error copying {src} to {output_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    print(f"Wrote {len(payload)} bytes from {src} to {output_path}", flush=True)


if __name__ == "__main__":
    main()
