#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from asr_resume import add_asr_args, DEFAULT_PROMPT, run_transcription
from shared_asr_env import (
    running_in_shared_whisper_python,
    shared_asr_root,
    shared_whisper_available,
    shared_whisper_python,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Transcribe with Python Whisper")
    add_asr_args(parser)
    parser.add_argument("--device")
    parser.add_argument("--fp16", action="store_true")
    parser.add_argument("--initial-prompt", default=DEFAULT_PROMPT)
    args = parser.parse_args()
    model = None

    def transcribe(path):
        nonlocal model
        if model is None:
            try:
                import whisper
            except ImportError as exc:
                if not running_in_shared_whisper_python() and not os.getenv("ASMR_SHARED_WHISPER_DELEGATED") and shared_whisper_available():
                    command = [str(shared_whisper_python()), str(Path(__file__).resolve()), *sys.argv[1:]]
                    raise SystemExit(subprocess.run(command, env={**os.environ, "ASMR_SHARED_WHISPER_DELEGATED": "1"}).returncode)
                raise SystemExit("Whisper unavailable. See setup_whisper_backend.py.") from exc
            model = whisper.load_model(args.model, device=args.device, download_root=str(shared_asr_root() / "whisper-cache"))
        return model.transcribe(str(path), language=args.language, task="transcribe", verbose=False, fp16=args.fp16,
                                condition_on_previous_text=False, initial_prompt=args.initial_prompt)

    return run_transcription(args, "python-whisper", transcribe)


if __name__ == "__main__":
    raise SystemExit(main())
