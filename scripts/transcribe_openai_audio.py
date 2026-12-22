#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import mimetypes
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from asr_resume import add_asr_args, DEFAULT_PROMPT, run_transcription
from omlx_switch import remember


def multipart_body(fields: dict[str, str], file_field: str, file_path: Path) -> tuple[bytes, str]:
    boundary = f"----asmr-subs-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode())
        chunks.append(b"\r\n")

    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
    )
    chunks.append(file_path.read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def transcribe(audio_path: Path, *, base_url: str, api_key: str, model: str, language: str, timeout: int, prompt: str) -> dict:
    url = base_url.rstrip("/") + "/audio/transcriptions"
    fields = {
        "model": model,
        "language": language,
        "response_format": "verbose_json",
    }
    if prompt:
        fields["prompt"] = prompt
    body, boundary = multipart_body(
        fields,
        "file",
        audio_path,
    )
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ASR API returned HTTP {exc.code} from {url}: {detail[:500]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Cannot reach local ASR API at {url}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ASR API did not return JSON verbose transcription: {raw[:500]}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("ASR API JSON response must be an object")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description="Transcribe with an approved audio API")
    add_asr_args(parser)
    parser.add_argument("--base-url")
    parser.add_argument("--api-key")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--backend-label", default="local-asr-api", help="Compatibility flag. Authorization uses the actual backend.")
    args = parser.parse_args()

    def recognize(path):
        result = transcribe(path, base_url=args.base_url, api_key=args.api_key, model=args.model,
                            language=args.language, timeout=args.timeout, prompt=args.prompt)
        remember(Path(args.project_root), args.run_profile, "asr")
        return result

    return run_transcription(args, "local-asr-api", recognize)


if __name__ == "__main__":
    raise SystemExit(main())
