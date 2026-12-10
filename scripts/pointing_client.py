"""Reference client for Antrack pointing telemetry. Requires only Python."""

import argparse
from collections.abc import Iterator
import json
import socket
import sys
from typing import BinaryIO


MAX_FRAME_BYTES = 64 * 1024  # Pointing protocol v1, including the newline.


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def read_snapshots(stream: BinaryIO) -> Iterator[dict]:
    while line := stream.readline(MAX_FRAME_BYTES + 1):
        if len(line) > MAX_FRAME_BYTES:
            raise ValueError("Pointing frame exceeds 64 KiB.")
        if not line.endswith(b"\n"):
            raise ValueError("The server closed during a pointing frame.")
        sample = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(sample, dict) or sample.get("type") != "pointing":
            raise ValueError("Expected a pointing object.")
        if type(sample.get("version")) is not int or sample["version"] != 1:
            raise ValueError("Unsupported pointing protocol version.")
        yield sample


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Antrack pointing server address")
    parser.add_argument("--port", required=True, type=int, help="Antrack pointing server TCP port")
    parser.add_argument("--once", action="store_true", help="Exit after printing the first complete snapshot")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        with socket.create_connection((args.host, args.port), timeout=15.0) as connection:
            with connection.makefile("rb") as stream:
                for sample in read_snapshots(stream):
                    line = json.dumps(sample, ensure_ascii=False, allow_nan=False)
                    sys.stdout.buffer.write((line + "\n").encode("utf-8"))
                    sys.stdout.buffer.flush()
                    if args.once:
                        return 0
        if args.once:
            raise ValueError("The server closed without a pointing snapshot.")
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        print(f"Pointing client: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
