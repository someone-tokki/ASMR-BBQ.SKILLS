# Preflight Confirmation

开跑前必须完成 Preflight。它不是礼貌性询问，而是 ASR、翻译、QC 模型调用前的硬门禁。所有只读扫描完成后，只发送一次结构化确认单；不得先问范围、再问模型、再问 WAV。

## 必须先做的扫描

先解析项目上下文，再扫描音频 scope：

```bash
python scripts/resolve_project_context.py "/path/to/source_or_audio_root" --mkdir --json

python scripts/scan_audio_scope.py "$SOURCE_PROJECT_DIR" \
  --json-out "$PROJECT_ROOT/audio_scope_report.json"
```

如果本轮需要新 ASR，再扫描 ASR 音源版本：

```bash
python scripts/select_asr_audio_source.py "$SOURCE_PROJECT_DIR" \
  --json-out "$PROJECT_ROOT/audio_source_report.json"
```

`scan_audio_scope.py` 决定“哪些文件夹/音频进入本轮翻译范围”。`select_asr_audio_source.py` 决定“这些目标内容优先用哪个音源做 ASR”。无 SE 目录是 ASR 候选来源，不等于自动只翻无 SE 目录。

扫描完成后，必须先生成确认单，再将该文件原样展示给用户：

```bash
python scripts/render_preflight_questionnaire.py "$PROJECT_ROOT" \
  --source-project-dir "$SOURCE_PROJECT_DIR"
```

生成的 `$PROJECT_ROOT/preflight_questionnaire.md` 固定包含七项必问内容。不得由 agent 自行缩写、拆分或替换为“是否同意上传到某服务”这类单项问题。

用户回复统一确认单后，只有本轮需要新 ASR 时才运行：

```bash
python scripts/resolve_wav_only_asr_tracks.py \
  --audio-scope-report "$PROJECT_ROOT/audio_scope_report.json" \
  --audio-source-report "$PROJECT_ROOT/audio_source_report.json" \
  --scope selected_dirs \
  --selected-audio-dir "<folder>" \
  --json-out "$PROJECT_ROOT/wav_only_asr_report.json"
```

报告会先跨目录匹配同名且时长相符的原生 MP3。即使用户选择的是 WAV 目录作为翻译范围，只要没有明确指定 WAV 必须作为 ASR 音源，就自动用这个匹配 MP3 做 ASR；最终字幕仍映射回用户选择的曲目。`native_mp3_tracks` 保持直接作为 MP3 输入。只有匹配后仍为 `wav_only_choice_required=true` 时，才就 `wav_only_tracks` 追加提问；已有可用 `.ja.asr.srt` 的复用路线不运行该检查。

## 一次性询问模板

向用户展示：

```text
扫描已完成。下面是一张开工确认单；请一次性逐项回复。此后我会直接按确认项执行，不会再把范围、模型或 WAV 转码拆成多轮询问。即使 ASR、翻译、QC 准备用同一个模型，也请分别写出三项，避免我擅自沿用模型。

1. 本轮翻译范围
我在音声作品目录下发现这些音频文件夹：

[1] <folder> | <N> files | <duration or unknown> | <tags>
[2] <folder> | <N> files | <duration or unknown> | <tags>

请选择本轮要翻译哪些文件夹：
- 全部
- 指定编号/文件夹名
- 指定具体音频文件

说明：试听、DLC、EX、bonus、特典不会被默认歧视或跳过；但本轮必须由你确认范围。无 SE 文件夹只作为 ASR 来源优先候选，不代表只翻无 SE。

2. 精度模式
- draft：最快，适合先出粗稿
- standard：日常默认，dynamic chunk + two-pass QC
- premium：更慢，更小 chunk，更强 QC

建议：standard。

3. ASR
- 复用已有 .ja.asr.srt
- local platform /audio/transcriptions
- local-asr-api
- Python Whisper
- 受控 setup

建议：已有 ASR 时先复用；否则 large-v3。

4. ASR 音频准备偏好（在本次确认单中一次确认）

- 已发现的原生 MP3 候选：`<MP3 candidates or none>`。
- 请预先选择：若你最终选中的轨道在跨目录匹配后仍只有 WAV，使用 `转临时 MP3` 还是 `直接使用 WAV`？这个选择只会用于真正 WAV-only 的轨道。
- 若最终选中轨道能匹配到安全原生 MP3，或复用已有 `.ja.asr.srt`，此选择自动记为“不适用”，不会再追问。

本轮以下轨道只有 WAV，没有可安全使用的 MP3：

`<track list from wav_only_asr_report.json>`

- 转临时 MP3：只转换列出的 WAV-only 轨道；保留左右声道，成功后清理缓存。
- 直接使用 WAV：不做有损转换。

本篇或其他目录中已经有可靠、同轨且时长匹配的 MP3 时，会自动直接使用 MP3，并明确告知这一结果；不会询问 WAV 转码，也不会重新转换。

5. 翻译模型与调用路线
建议：批量翻译优先使用非 reasoning instruct/chat 模型，例如 `Qwen2.5-32B-Instruct-GGUF-Q4_K_M` 或其他已验证的快速日译中模型。若当前 agent 可见合适的字幕翻译 MCP，可选择“指定 MCP server/tool → 该工具配置的模型”；MCP 负责自身凭据，不向 agent 暴露 Key，agent 仍须完成本项目 preflight。若用户选择 Qwen3.x/reasoning/未知模型，先跑行为探测确认 no-thinking、速度和 JSON 稳定性。

6. QC 模型与调用路线
建议：standard 可用较快模型，premium 用强模型。若选择 MCP，使用其明确的字幕 QC 工具生成候选报告，绝不直接改字幕；无论第几轮 QC，都必须调用已确认的模型/MCP 工具，不用 agent 自审替代。

7. 输出格式
- vtt
- srt
- both

建议：vtt。

你可以直接回复类似：
“范围：翻 1 和 3；质量：standard；ASR：复用已有 / large-v3；翻译模型：27b；QC 模型：27b；输出：vtt；若实际 WAV-only：转临时 MP3”

用户只回复部分项目时，保留已经确认的项目，明确列出其余未确认项目并停在这里；不得用推荐值补齐后开跑。只有用户没有填写 WAV 偏好，而选中范围又在解析后确实包含 WAV-only 轨道时，才允许为这个缺项补问一次。
```

## 确认与实际调用

使用[统一 CLI](cli_design.md)可以直接从一份确认单生成版本 2 记录。独立命令同样按扫描清单冻结交付范围、转写输入和成品名。要更改选择请重新生成确认记录。仅复用已有字幕且没有音源时，使用 `--scope all --reuse-existing-asr --audio-scope-summary "existing ASR"`，省略音频报告。

新转写若使用 API，请移除 `--reuse-existing-asr`，并指定已确认的 `--asr-backend local-asr-api --asr-base-url "$ASR_BASE_URL"`。使用 MCP 时传入 `--translate-backend mcp --translate-tool "<tool>"` 或对应的 QC 参数，不需要 HTTP 地址。停用 QC 限于 draft。识别、翻译和 QC 的 API 凭证分别由环境变量提供。

## 落盘

用户确认后写入：

```bash
python scripts/prepare_run_profile.py "$PROJECT_ROOT" \
  --quality-mode standard \
  --scope selected_dirs \
  --selected-audio-dir "<folder>" \
  --output-format vtt \
  --asr-backend auto \
  --asr-model large-v3 \
  --reuse-existing-asr \
  --translate-backend auto \
  --translate-base-url "$TRANSLATE_BASE_URL" \
  --translate-model "$TRANSLATE_MODEL" \
  --qc-backend auto \
  --qc-base-url "$QC_BASE_URL" \
  --qc-model "$QC_MODEL" \
  --confirmed \
  --confirmation-source explicit_user \
  --confirmation-text "User confirmed scope, quality mode, ASR/translation/QC models, and output format." \
  --preflight-questions-presented \
  --preflight-questionnaire "$PROJECT_ROOT/preflight_questionnaire.md" \
  --confirmed-item scope \
  --confirmed-item quality_mode \
  --confirmed-item asr \
  --confirmed-item translate \
  --confirmed-item qc \
  --confirmed-item output_format \
  --audio-scope-report "$PROJECT_ROOT/audio_scope_report.json" \
  --overwrite
```

如果用户选择全部，使用 `--scope all`，并保留 `--audio-scope-report "$PROJECT_ROOT/audio_scope_report.json"`。如果用户指定具体文件，使用 `--scope selected_files --selected-audio-file "<file>"`。如果用户明确说“全部按默认/你决定/不用问”，可以使用 `--confirmation-source user_default_authorized --confirmation-text "<用户授权原话或摘要>"`；auto mode 自身不算授权。

若 `wav_only_asr_report.json` 显示 `wav_only_choice_required=true`，在上述命令中额外写入确认结果；二选一：

```bash
--wav-only-asr-required \
--wav-only-asr-strategy mp3_cache \
--wav-only-asr-report "$PROJECT_ROOT/wav_only_asr_report.json" \
--wav-only-asr-track "<wav-only track>"
```

同时加入：

```bash
--confirmed-item wav_only_asr_strategy
```

或：

```bash
--wav-only-asr-required \
--wav-only-asr-strategy original_wav \
--wav-only-asr-report "$PROJECT_ROOT/wav_only_asr_report.json" \
--wav-only-asr-track "<wav-only track>"
```

当选择 `mp3_cache` 时，只对报告列出的 WAV-only 文件调用 `prepare_asr_audio_cache.py --normalize --normalize-format mp3 --wav-only-report "$PROJECT_ROOT/wav_only_asr_report.json"`；`--wav-only-report` 是强制门禁，报告只要存在安全原生 MP3 或未将轨道标为 WAV-only，脚本都会拒绝转换。生成的是临时 16 kHz 双声道 MP3，不能对已有 MP3 重转，也不能降混为单声道。

随后把本次确认的 stage 模型同步到用户可编辑的模型偏好：

```bash
python scripts/manage_model_profile.py sync-run-profile "$PROJECT_ROOT"
```

模型调用前必须检查：

```bash
python scripts/check_preflight.py "$PROJECT_ROOT" --stage asr
python scripts/check_preflight.py "$PROJECT_ROOT" --stage translate
python scripts/check_preflight.py "$PROJECT_ROOT" --stage qc
```

`check_preflight.py` 只确认本轮选择已经落盘；进入翻译或 QC 这种 chat 模型阶段前，还要确认当前本地后端真的能调用目标模型：

```bash
python scripts/prepare_model_stage.py "$PROJECT_ROOT" translate --previous-stage asr --from-config
python scripts/prepare_model_stage.py "$PROJECT_ROOT" qc --previous-stage translate --from-config
```

如果翻译模型是 Qwen3.x、reasoning 类、未知模型或新接入模型，翻译前还要跑行为探测：

```bash
python scripts/prepare_model_stage.py "$PROJECT_ROOT" translate --previous-stage asr --from-config --probe-behavior --require-non-thinking --json-out "$PROJECT_ROOT/model_stage_translate.json"
```

探测发现 hidden thinking、空响应、JSON 不稳定或短请求也明显超时，就停止并建议换非 reasoning instruct 模型，不要只靠调 chunk 硬跑。如果报告 `model_not_found`，先用 `/models` 里的精确 id 修正配置。如果报告 `model_load_failed`，或后端日志出现权重 shape / 架构不兼容，按模型/后端加载失败处理，不要误判为 no-thinking 限制导致所有 reasoning 模型不可用。如果普通请求可用、只有 no-thinking 请求失败，才归类为 `no_thinking_payload_rejected`。

如果翻译模型和 QC 模型不同，QC 前的阶段检查是硬门禁。HTTP 500 常见原因是上一阶段模型尚未释放显存/内存、目标 QC 模型加载失败或过大、本地后端不支持自动热切换、模型名不匹配，或服务需要手动重载/重启。此时停止并让用户释放/切换/加载模型后重试，不要改用 agent 自身模型做 QC。

没有 confirmed `run_profile.json` 时，agent 必须停下询问。

## 质量模式参数

| mode | chunk preset | QC tier | 适用 |
| --- | --- | --- | --- |
| draft | turbo | two-pass | 先出粗稿，可明确停用 QC |
| standard | fast | two-pass | 日常默认 |
| premium | safe | two-pass | 精品精修 |
| polish | safe | two-pass | 复用已有 ASR/翻译继续精修 |

`draft` 只有在用户明确选择 `qc.backend=off` 时才跳过模型 QC。此时清空模型、工具和地址。用命令行时传 `--qc-backend off`。草稿允许跳过长期学习整理，但仍必须保持 SRT 结构、编号、时间轴、覆盖率等质量底线。正式交付建议使用 `standard` 或 `premium`。

如果本轮进入学习库更新，先按 `docs/learning_library_guide.md` 解析学习路径：项目记录写入 `$PROJECT_ROOT/learning/work_record.md`；收尾时若用户选择整理学习库，可复用经验先进入 shared corpus review，只有明确 approve 的条目才迁移到用户长期学习库 `${ASMR_SUBTITLE_LEARNING_DIR:-~/ASMR-Subtitle-Translator/learning}/`。普通作品流程不要直接写已安装 Skill 包内的 `references/` 或 `data/subtitle_risk_patterns.json`。
