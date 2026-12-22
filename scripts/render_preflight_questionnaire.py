#!/usr/bin/env python3
"""Render the fixed, seven-item ASMR subtitle preflight questionnaire.

The agent must present this file verbatim after read-only discovery and before
any ASR, translation, or QC model call. Keeping the questions in a generated
artifact prevents an execution frontend from silently shrinking the checklist.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from workflow_io import workflow_lock, write_text_atomic


REQUIRED_ITEMS = (
    "scope",
    "quality_mode",
    "asr",
    "translate",
    "qc",
    "output_format",
    "wav_only_asr_strategy",
)


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def path_for(project_root: Path, requested: str, name: str) -> Path:
    return Path(requested) if requested else project_root / name


def folder_lines(scope: dict[str, Any]) -> list[str]:
    if scope.get("audio_file_count") == 0:
        return ["- 未发现原始音频。已有完整日文转写时可选择复用。"]
    folders = scope.get("folders", [])
    if not isinstance(folders, list) or not folders:
        return ["- 未发现可选文件夹；请先修复或重跑 audio_scope_report.json。"]
    lines: list[str] = []
    for index, folder in enumerate(folders, start=1):
        if not isinstance(folder, dict):
            continue
        duration = float(folder.get("known_duration_sec") or 0)
        duration_text = f"{duration / 60:.1f} 分钟（已知）" if duration else "时长待探测"
        tags = ", ".join(str(tag) for tag in folder.get("tags", []) if tag) or "audio"
        lines.append(
            f"- [{index}] {folder.get('folder', '.') } | {folder.get('audio_count', 0)} 个文件 | {duration_text} | {tags}"
        )
    return lines or ["- 未发现可选文件夹；请先修复或重跑 audio_scope_report.json。"]


def existing_asr_lines(source_root: Path) -> list[str]:
    from asr_resume import srt_is_complete
    matches = sorted(p for p in source_root.rglob("*.ja.asr.srt") if not p.name.startswith("._")
                     and "channel_recovery" not in p.parts and srt_is_complete(p))
    if not matches:
        return ["- 未发现可复用的 `.ja.asr.srt`。"]
    return [f"- 已发现可复用 ASR：{path.relative_to(source_root).as_posix()}" for path in matches]


def render(project_root: Path, source_root: Path, scope: dict[str, Any], source: dict[str, Any], env: dict[str, Any]) -> str:
    source_notes = source.get("notes", []) if isinstance(source.get("notes"), list) else []
    source_decision = str(source.get("decision") or "未生成音源选择报告")
    env_summary = str(env.get("overall_status") or env.get("status") or "未生成环境报告")
    recommended = source.get("recommended_asr_files", []) if isinstance(source.get("recommended_asr_files"), list) else []
    recommendation_lines = [
        f"- 音源扫描结论：{source_decision}",
        f"- 环境检测结论：{env_summary}",
    ]
    files = [item for folder in scope.get("folders", []) for item in folder.get("files", [])]
    videos = [item for item in files if "audio_stream_count" in item]
    if videos:
        recommendation_lines.append("- 视频转写时用 FFmpeg 在本机提取第一条音轨，只将音频交给识别模型。")
        if any(check.get("name") == "ffmpeg" and check.get("status") != "OK" for check in env.get("checks", [])):
            recommendation_lines.append("- 未找到 ffmpeg。新转写视频前请先安装，复用已有日文稿可跳过。")
        for item in videos:
            count = item["audio_stream_count"]
            label = f"{count} 条音轨" if count is not None else "未找到 ffprobe，音轨待核对"
            recommendation_lines.append(f"  - 视频 `{item['path']}`（{label}）")
    for item in scope.get("skipped_videos", []):
        reason = "没有音轨" if item["reason"] == "no_audio_stream" else "无法读取音轨，请检查文件"
        recommendation_lines.append(f"- 已跳过视频 `{item['path']}`（{reason}）")
    for item in recommended:
        if isinstance(item, dict):
            recommendation_lines.append(f"- 推荐 ASR 候选：{item.get('path', '')}（requires_review={item.get('requires_review', False)}）")
    recommendation_lines.extend(f"- {note}" for note in source_notes[:3])

    no_audio = scope.get("audio_file_count") == 0
    has_wav = any(item.get("extension") in {".wav", ".wave"} for item in files)
    if no_audio:
        wav_prompt = "复用日文稿时不适用。"
    elif not has_wav:
        wav_prompt = "未发现原始 WAV，视频提取的临时音频也无需选择 WAV 策略。" if videos else "未发现原始 WAV，本项不适用。"
    else:
        wav_prompt = "若没有可用的原生 MP3，选直接使用 WAV（`original_wav`）或转临时 MP3（`mp3_cache`）。复用日文稿或已有匹配 MP3 时不适用。"
    if no_audio:
        asr_options = [
            "- **主 ASR** 有完整日文稿时选复用（`reuse_existing`）。如需新转写，请补充原音后重新扫描。",
            "- **复合 ASR 自动判断**（`composite_asr.enabled`）缺少原音，本次不可用，保持关闭（`false`）。",
        ]
        example_asr = "复用已有日文稿，复合 ASR 关"
    else:
        asr_options = [
            "- **主 ASR** 复用已有日文稿（`reuse_existing`），或填写新转写的后端、模型和 API 地址（如适用）。",
            "- **复合 ASR 自动判断**（`composite_asr.enabled`）所有模式都可选，默认关（`false`）。",
            "  - 开（`true`）时按置信度、轻声空白、声道重叠、漏句、重复及翻译和 QC 的疑点复听。仅生成候选，保留主稿和时间轴。",
            "  - 请填不同的第二模型、后端和每轨复听上限（`max_seconds`，默认 120 秒，三个阶段共用，左右声道分别累计）。",
            "  - 可选 `mlx_whisper`（Apple 芯片 Mac）、`faster-whisper`（如 Windows）、`python-whisper` 或 `local-asr-api`（需本机回环地址）。",
        ]
        example_asr = "主 ASR 用 [后端、模型、地址]，复合 ASR 开，复听用 [后端、第二模型、可选本机地址]，每轨 120 秒"
    return "\n".join(
        [
            "<!-- ASMR-PREFLIGHT v1 required-items: " + ",".join(REQUIRED_ITEMS) + " -->",
            "# ASMR 字幕开工确认单",
            "",
            "请一次回复以下七项。确认前不会调用模型。Flash 和复合 ASR 可独立选择。",
            "",
            "## 扫描结果",
            *folder_lines(scope),
            *existing_asr_lines(source_root),
            *recommendation_lines,
            "",
            "## 1. 翻译范围（scope）",
            ("复用已有日文稿时选择全部（`all`）。" if no_audio else
             "选择全部、文件夹编号或名称、具体音频或视频文件。试听、DLC、EX 和 bonus 不会被自动跳过。"),
            "",
            "## 2. 精度模式（quality_mode）",
            "- `standard` 日常推荐，动态分块和两轮质检。",
            "- **Flash**（`flash`）批量翻译短句，主译和全量轻检关闭思考。疑难句推理在第 5 项选择。",
            "- `draft` 先出粗稿，可明确关闭质检。",
            "- `premium` 更小分块，细致复核。",
            "- `polish` 复用已有转写或译稿继续精修。",
            "",
            "## 3. 语音识别（asr）",
            *asr_options,
            "",
            "## 4. 翻译（translate）",
            "请指定翻译后端、模型和服务地址。Flash 的翻译和质检都需要 HTTP，其他模式也可指定 MCP 工具和模型。",
            "",
            "## 5. 质检（qc）",
            "- 请单独指定质检后端、模型、服务地址或工具及等级。默认两轮（`two-pass`），Flash 必须两轮。仅 `draft` 可选停用质检。",
            "- **Flash 疑难句推理**（`flash_reasoning`）",
            "  - `off` 默认关闭，深检也不思考。",
            "  - `budget` 有限推理。仅对指代、角色或上下文有歧义的深检请求分配 256 或 768 个推理 token。需质检服务支持 `thinking_budget` 和推理用量统计。",
            "",
            "## 6. 输出格式（output_format）",
            "选择 `vtt`、`srt` 或 `both`（两种都要）。",
            "",
            "## 7. 条件性 WAV-only 策略（wav_only_asr_strategy）",
            wav_prompt,
            "",
            "## 对话回复示例（请替换方括号里的内容）",
            "```text",
            "1. 全部",
            "2. Flash，主译关闭思考",
            f"3. {example_asr}",
            "4. 翻译用 [HTTP 后端、模型、地址]",
            "5. 质检用 [HTTP 后端、模型、地址]，两轮，疑难句允许有限推理（budget）",
            "6. vtt",
            "7. 直接使用 WAV" if has_wav else "7. 不适用",
            "```",
            "日常流程可选 standard，省略复合 ASR 和疑难句推理，其他项目照常填写。",
            "",
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Render the mandatory seven-item preflight questionnaire from discovery reports.")
    parser.add_argument("project_root")
    parser.add_argument("--source-project-dir", required=True)
    parser.add_argument("--audio-scope-report", default="")
    parser.add_argument("--audio-source-report", default="")
    parser.add_argument("--env-report", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    project_root = Path(args.project_root)
    with workflow_lock(project_root):
        return write_questionnaire(project_root, args)


def write_questionnaire(project_root, args):
    source_root = Path(args.source_project_dir)
    if not source_root.exists():
        raise SystemExit(f"Source project directory not found: {source_root}")
    scope = read_json(path_for(project_root, args.audio_scope_report, "audio_scope_report.json"))
    source = read_json(path_for(project_root, args.audio_source_report, "audio_source_report.json"))
    env = read_json(path_for(project_root, args.env_report, "env_report.json"))
    out = path_for(project_root, args.out, "preflight_questionnaire.md")
    write_text_atomic(out, render(project_root, source_root, scope, source, env))
    print(out.as_posix())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TimeoutError as exc:
        raise SystemExit(str(exc)) from exc
