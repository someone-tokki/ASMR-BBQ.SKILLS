#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path

from subtitle_io import checked_srt, compose_vtt
from workflow_io import visible_files, write_text_atomic


def convert_file(input_path: Path, output_path: Path) -> None:
    write_text_atomic(output_path, compose_vtt(checked_srt(input_path)))


def output_for(input_path: Path, input_dir: Path, output_dir: Path) -> Path:
    relative = input_path.relative_to(input_dir)
    return output_dir / relative.with_suffix(".vtt")


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert SRT subtitles to WebVTT.")
    parser.add_argument("input", help="Input .srt file or directory.")
    parser.add_argument("output", help="Output .vtt file or directory.")
    parser.add_argument("--glob", default="*.srt", help="Glob used when input is a directory.")
    parser.add_argument("--recursive", action="store_true", help="Search input directory recursively.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing .vtt files.")
    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = Path(args.output)

    if input_path.is_dir():
        pattern = f"**/{args.glob}" if args.recursive else args.glob
        input_files = visible_files(input_path, pattern)
        if not input_files:
            raise SystemExit(f"No SRT files matched {pattern!r} in {input_path}")
        for srt_path in input_files:
            vtt_path = output_for(srt_path, input_path, output_path)
            if vtt_path.exists() and not args.overwrite:
                print(f"SKIP_EXISTING {vtt_path}")
                continue
            convert_file(srt_path, vtt_path)
            print(f"WROTE {vtt_path}")
        return 0

    if not args.overwrite and output_path.exists():
        raise SystemExit(f"Output exists: {output_path}; pass --overwrite to replace it.")
    convert_file(input_path, output_path)
    print(f"WROTE {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
