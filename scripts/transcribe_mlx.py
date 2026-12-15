#!/usr/bin/env python3

import argparse

from asr_resume import add_asr_args, DEFAULT_PROMPT, run_transcription


def main(*, batch=False) -> int:
    parser = argparse.ArgumentParser(description="Transcribe with MLX Whisper")
    add_asr_args(parser, batch=batch)
    parser.add_argument("--task", default="transcribe", choices=["transcribe", "translate"])
    parser.add_argument("--word-timestamps", action="store_true")
    parser.add_argument("--initial-prompt", default=DEFAULT_PROMPT)
    args = parser.parse_args()

    def transcribe(path):
        import mlx_whisper
        return mlx_whisper.transcribe(str(path), path_or_hf_repo=args.model, language=args.language,
                                      task=args.task, verbose=False, word_timestamps=args.word_timestamps,
                                      condition_on_previous_text=False, initial_prompt=args.initial_prompt)

    return run_transcription(args, "mlx_whisper", transcribe)


if __name__ == "__main__":
    raise SystemExit(main())
