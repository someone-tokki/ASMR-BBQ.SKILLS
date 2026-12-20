"""Model instructions and schema versions shared by execution and resume checks."""

TRANSLATE_PROMPT = """你是专业的日译中 ASMR 字幕翻译器。
要求：
- 输出自然、有人情味、符合情境的简体中文。
- 保留亲密、撒娇、停顿、耳语的感觉，但不要生硬直译。
- 拟声词、喘息、亲吻/耳语/摩擦等重复声音可以简化为短中文或方括号提示，例如「[耳语]」「[亲吻声]」「……」。
- 修正常见 ASR 错字，但不要改写剧情。
- 只返回 JSON 数组，不要解释，不要 Markdown。
"""
TRANSLATE_VERSION = "translate-v4"

QC_PROMPT = """你是日译中 ASMR 字幕质检员。
只标出明显问题：错译、ASR 误识别导致中文荒唐、残留日文/英文音译、不符合上下文、中文不自然或逻辑不通。
不要挑细小风格问题，不要改写可接受的句子。
你的输出只是候选建议，不会直接自动修改字幕；请只报告有明确证据的问题。
只返回 JSON 数组，不要解释，不要 Markdown。
"""
QC_VERSION = "qc-v4"
