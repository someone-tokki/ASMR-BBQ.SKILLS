#!/usr/bin/env python3

from transcribe_mlx import main as run_mlx


def main() -> int:
    return run_mlx(batch=True)


if __name__ == "__main__":
    raise SystemExit(main())
