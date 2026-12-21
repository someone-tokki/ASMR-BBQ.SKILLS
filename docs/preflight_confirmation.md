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

## 开工配置菜单

以本次生成的 `preflight_questionnaire.md` 为准。对话中原样展示这份菜单，命令行 `run --interactive` 也会打印同一份内容。保留用户已确认的选择，仅补问缺失或冲突的内容。请勿把菜单示例当成授权。

| 菜单 | 对话选择 | `answers.template.json` 副本中的字段 |
| --- | --- | --- |
| 2 精度 | Flash，主译和全量轻检关闭思考 | `quality_mode` 填 `flash`。翻译与质检均使用 HTTP，质检选 `two-pass` |
| 3 识别 | 开启复合 ASR，自动判断哪些片段需复听 | `composite_asr.enabled` 填 `true`，同一对象内填写 `backend`、`model`、`base_url` 和 `max_seconds`。原生后端地址留空，每轨默认 120 秒 |
| 5 质检 | 疑难句允许有限推理 | 仅限 Flash，`flash_reasoning` 填 `budget`。需质检服务支持独立思考预算和用量统计 |
| 7 音源 | 仅剩 WAV 时的选择 | 答案文件填 `wav_only_strategy`，确认记录对应 `wav_only_asr_strategy` |

仅选择 Flash 时，复合 ASR 保持关闭，疑难句推理保持 `off`。复合 ASR 与精度模式独立，需能定位原音。用户已选择开启却缺少第二模型或后端时，保留开启意向并补问。已确认的项目继续使用原确认单。

翻译和质检分别确认模型、后端和地址。非 Flash 模式也可选可用的 MCP 工具，指定服务、工具和实际模型。凭据留在对应服务中。质检生成候选报告，仍需审核后再应用。详见 [Flash 和复合 ASR](flash.md)。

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
| flash | fast | two-pass | HTTP 批量短句及分级复核，详见 [Flash 与复合 ASR](flash.md) |
| standard | fast | two-pass | 日常默认 |
| premium | safe | two-pass | 精品精修 |
| polish | safe | two-pass | 复用已有 ASR/翻译继续精修 |

`draft` 只有在用户明确选择 `qc.backend=off` 时才跳过模型 QC。此时清空模型、工具和地址。用命令行时传 `--qc-backend off`。草稿允许跳过长期学习整理，但仍必须保持 SRT 结构、编号、时间轴、覆盖率等质量底线。正式交付建议使用 `standard` 或 `premium`。

如果本轮进入学习库更新，先按 `docs/learning_library_guide.md` 解析学习路径：项目记录写入 `$PROJECT_ROOT/learning/work_record.md`；收尾时若用户选择整理学习库，可复用经验先进入 shared corpus review，只有明确 approve 的条目才迁移到用户长期学习库 `${ASMR_SUBTITLE_LEARNING_DIR:-~/ASMR-Subtitle-Translator/learning}/`。普通作品流程不要直接写已安装 Skill 包内的 `references/` 或 `data/subtitle_risk_patterns.json`。
