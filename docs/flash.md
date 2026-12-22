# Flash 和复合 ASR

两项功能独立。已有项目保持原配置。只选 Flash 时不会调用第二个 ASR。只选复合 ASR 时原有翻译和质检策略保持不变。

可以直接说“用 Flash，主译关思考，开启复合 ASR”。在开工确认单里指定原有三个阶段的模型和第二个识别器。未选定第二模型时保持关闭。不要自行猜测服务地址或下载权重。

## 配置

在统一入口生成的 `answers.template.json` 副本中填写。保留模板其余字段、音轨范围和校验值，以下仅展示相关选项。地址和模型名应替换成服务实际值。

```json
{
  "quality_mode": "flash",
  "flash_reasoning": "off",
  "composite_asr": {
    "enabled": true,
    "backend": "local-asr-api",
    "model": "Qwen3-ASR-1.7B",
    "base_url": "http://127.0.0.1:8090/v1",
    "max_seconds": 120
  }
}
```

仍通过 `run --interactive --answers` 提交确认单。用 `status --plan` 核对，随后执行 `resume` 或 `resume --until-review`。Windows 和 macOS 使用相同字段。路径可以含空格和中日文。Windows 终端建议开启 Python UTF-8 模式。

直接使用 `prepare_run_profile.py` 时，可在原有参数上加 `--quality-mode flash --flash-reasoning off`。独立启用复合识别要加 `--confirmed-item composite_asr --secondary-asr-backend local-asr-api --secondary-asr-model Qwen3-ASR-1.7B --secondary-asr-base-url http://127.0.0.1:8090/v1 --secondary-asr-max-seconds 120`。变更已确认配置时重新确认并保留旧成果。不要手改签名。

## Flash

- 用已确认的 HTTP 聊天模型。保持 `fast` 动态分块和 `two-pass` 全片轻检、风险深检。MCP 仍使用原有模式。只请求目标编号，遇到格式失败或截断时尝试更小的块。紧凑 JSON 和缓存用于减少重复工作。
- 预检调用正式请求构造与校验逻辑。翻译、轻检均请求关闭思考。预检或正式调用检测到关思考后仍有推理时停止，排查模型模板和服务设置。先查看 `translate_stage.json`、`qc_stage.json` 和 `flash_metrics.jsonl`。统计只记录耗时、阶段、窗口数、预算、结束原因与用量等元数据。缺失推理计数表示未知。
- `off` 是默认策略。仅当确认 QC 服务支持独立的 `thinking_budget`、`chat_template_kwargs.enable_thinking` 和推理用量统计时才选 `budget`。预算按请求计算。深检遇到角色、代词或上下文歧义时使用 256 个推理 token，角色或代词歧义与上下文风险叠加时使用 768 个。ASR 待确认和噪声疑点仍关思考。实际计数由后端提供。无法核验、超额或推理输出截断时，退回关闭思考重新检查。服务拒绝预算字段时改用 off 重新确认。不要用旧的 `--reasoning-token-budget` 设置独立上限。
- 同轨同档的小段深检每次最多组合三个窗口。各自保留上下文和编号。遗漏或格式不合格的窗口单独复查。全量轻检和原有审核、应用、校验及导出步骤仍要完成。

## 复合 ASR

复合 ASR 默认关闭。启用后仅处理有原始音频或视频清单的已确认轨道。复用日文字幕时也要能定位原音。依赖 PATH 中的 FFmpeg。只按需加载第二模型，优先使用已有权重。使用原生库时请在运行统一入口的同一 Python 环境中安装相应包，传本地路径可避免运行库按模型名从网上获取权重。

| backend | 使用条件 |
| --- | --- |
| `local-asr-api` | 两端通用。仅本机回环地址。服务需接受 /audio/transcriptions、日语、WAV 和 json 格式并返回 text。可通过 SECONDARY_ASR_API_KEY 提供密钥。 |
| `mlx_whisper` | Apple Silicon，安装 mlx-whisper。 |
| `faster-whisper` | 安装 faster-whisper，填兼容 CTranslate2 权重。Windows 由运行库选择 CUDA 或 CPU。 |
| `python-whisper` | 安装 openai-whisper，可使用共享权重缓存。 |

原生后端的 `base_url` 留空。选择与主模型不同的权重。每轨 `max_seconds` 默认 120 秒，取值 1–3600。三个阶段按执行顺序共用这份额度。单窗最长 20 秒，两端各留最多 0.25 秒，按实际送入的时长累计。左右声道分别计算。已有候选完整覆盖同一区间且声道满足要求时直接复用。缓存保存在项目目录，临时音频自动清理。

### 何时复听

| 阶段 | 触发条件 | 项目内报告 |
| --- | --- | --- |
| 翻译前 `composite-asr` | 优先复听低置信度、台本差异、分段接缝和短时间连续重复。再检查有声空白、弱覆盖、轻声空白和疑似声道重叠 | `composite_asr/report.json` |
| 翻译后 `translation-asr` | 译文与主稿对齐后，按 `asr_uncertain`、`possible_noise`、`speaker_ambiguous` 定位。最后一种分左右声道。单独的 `needs_context` 或代词疑点不触发 | `composite_asr/translation.json` |
| QC 后 `qc-asr` | 完整 QC 报告中，`asr_uncertain` 为布尔值 `true`。缺少字段时才检查问题描述中的明确误听、转写错误或复听要求。显式 `false` 优先 | `composite_asr/qc.json` |

置信度取自主 ASR 返回的分段数据，须与原始记录、日文文本和时间吻合。任一条件成立就列为疑点。阈值为 `avg_logprob ≤ -1`、`confidence ≤ 0.5`、`compression_ratio ≥ 2.4`、`no_speech_prob ≥ 0.85`，或 `no_speech_prob ≥ 0.6` 且 `avg_logprob ≤ -0.5`。这些指标只用于筛查，不能换算成识别错误率。模型未提供指标、复用外部字幕或人工修订主稿时，仍可用其他信号。翻译标签需通过摘要校验，旧版可用匹配的翻译分块缓存核对。

轻声检测寻找持续至少 1 秒、超过底噪约 10 dB 且达到 -66 dBFS、仍低于常规活动阈值的空白或弱覆盖片段。已有完整字幕时，若双侧持续至少 1 秒有信号、较强侧达到活动阈值且左右采样波形的相似度不超过 0.6，也会分声道复听。呼吸、环境音和配乐可能误触发。高置信度的同音误听也可能没有任何信号。

### 如何审核

用 `resume --until-review` 自动推进。翻译前后产生的候选进入 `listening_review.json`，有字幕编号的疑点进入 QC 风险筛查。QC 后新增的证据随对应编号写入 `qc_review.md` 和 `qc_review_items.json`，不自动重跑翻译或 QC。API 复听沿用本机请求保护，确认是同一 oMLX 服务后才尝试切换该服务上本项目使用的模型。

`agreement` 表示归一化后相符，`possible_omission` 提示可能漏句，`review` 提示需要核对，`unclear` 表示没有可靠新文本。低优先级或超出音频范围的 `listen_only`、预算不足的 `over_budget` 保留为人工复听项。向用户说明待辨别的时间段。核对原声后再决定是否修改，候选不会覆盖字幕或自动批准修订。修过的日文主稿按[单轨修订流程](cli_design.md#确认单轨识别修订)确认。
