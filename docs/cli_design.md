# 字幕工作流 CLI

在仓库根目录使用 Python 3.10 或更新版本。依赖清单为 `scripts/requirements.txt`。`WORK_DIR` 指向作品目录，默认工作区为 `$WORK_DIR/subtitle_project`，成品目录为 `$WORK_DIR/subtitles`。已有自定义工作区或多个独立 ASR 目录的工程可继续使用[独立脚本流程](workflow_common.md)。

## 发现与确认

```bash
python scripts/asmr_subtitle.py init "$WORK_DIR"
python scripts/asmr_subtitle.py run "$WORK_DIR" --interactive
python scripts/asmr_subtitle.py status "$WORK_DIR" --plan
```

`init` 保留已有项目配置，记录学习库路径，不创建用户级学习库。`run` 读取音频目录、可用字幕、音源对应关系及离线环境检查，打印一份开工确认单。此时不会向端点发送请求。`status` 只读取项目，`next` 指明下一步。离线环境报告无法证明模型已就绪。

复制 `subtitle_project/answers.template.json` 为 `subtitle_project/answers.json`，保留校验值，按实际选择填写以下字段。

| 字段 | 填写方式 |
| --- | --- |
| `scope` | `all`、`selected_dirs` 或 `selected_files`。后两种分别填写 `selected_audio_dirs` 或 `selected_audio_files` 数组，使用音频扫描报告里的相对路径。`.` 仅选择根目录直属文件 |
| `quality_mode` | `draft`、`flash`、`standard`、`premium` 或 `polish`。只有 draft 可以关闭 QC |
| `flash_reasoning` | 默认 `off`。Flash 需要 HTTP 翻译和 two-pass 质检。支持独立预算的质检服务可选 `budget` |
| `composite_asr` | 默认关闭。确认第二模型后填写后端、模型、本机地址和每轨预算，见[配置示例](flash.md) |
| `stages.asr` | 复用选 `reuse_existing`。新转写填写 `python-whisper`、`mlx_whisper` 或 `local-asr-api` 及模型。API 须指定确认的 `base_url` |
| `stages.translate` 和 `stages.qc` | 分别填写 `backend`、`model`、`base_url`。MCP 用 `backend=mcp` 和 `tool`。启用 QC 时 `tier` 默认 `two-pass`，可明确选 `light` 或 `standard`。草稿停用时 `backend` 填 `off` 并清空模型、地址和工具 |
| `output_format` | `vtt`、`srt` 或 `both` |
| `wav_only_strategy` | 新转写有纯 WAV 轨道时填写 `original_wav` 或 `mp3_cache` |
| `confirmed` | 仅在本人明确确认选择后改成 JSON 布尔值 `true` |

确认单、配置和运行日志留在本机。不要在 JSON、命令行或版本库保存密钥。请在进程环境中按需设置 `ASR_API_KEY`、`TRANSLATE_API_KEY`、`QC_API_KEY`。CLI 不自动切换到未经确认的服务器。

```bash
python scripts/asmr_subtitle.py run "$WORK_DIR" --interactive --answers "$WORK_DIR/subtitle_project/answers.json"
python scripts/asmr_subtitle.py resume "$WORK_DIR"
```

配置写入、发现、提交答案、单轨确认和续跑共用工程锁。出现占用提示时，请按 PID 查看当前任务，待它结束后重试。无需删除锁文件。

提交答案只保存确认记录。每次 `resume` 执行当前可安全推进的一个阶段。已有确认需要修改时按[确认说明](preflight_confirmation.md)重新生成，保留原工作稿。旧项目缺少逐轨映射时先重新确认再用统一入口。

`status --plan` 可逐轨核对确认的音源、复用依据、工作稿、交付目标及缺失文件。若已有工作稿缺少来源记录，先人工核对再执行 `resume --accept-existing-translation`。修改已导入文件后需要再次确认。

## 视频输入

作品目录里可以混放音频和视频。只处理一个文件时，可把 `init`、`run`、`status` 和 `resume` 的目录参数换成该文件。单文件扫描时 `all` 只包含该文件。工程和字幕仍放在文件所在目录，每个目录共用一个工程。要处理同一目录下的多个视频，请对目录运行一次发现，再选择范围。

```bash
python scripts/asmr_subtitle.py run "$WORK_DIR/本篇.mp4" --interactive
```

- 支持 MP4、M4V、MOV、MKV、WebM、AVI、WMV、FLV、MPG、MPEG、TS、MTS、M2TS、3GP、OGV 和 VOB。可解码格式取决于本机 FFmpeg。
- 扫描用 `ffprobe` 读取音轨数与时长。无音轨或探测失败的视频列在 `skipped_videos`。若缺少 `ffprobe`，音轨数会标为待核对，仍可用 `ffmpeg` 尝试提取。
- 默认选择第一条音轨（`0:a:0`）。有多条时请先核对顺序。视频沿用自身时间轴，不自动替换为同名音频或无 SE 版本。识别时临时生成 16 kHz 双声道 WAV，每小时约需 230 MB 工作空间。转写完成或报错退出时清理。复用日文稿无需提取，开启复合 ASR 时复听仍需原视频。
- 长视频如受 API 请求大小限制，可在转写阶段用 `resume "$WORK_DIR" --segment-sec 300 --overlap-sec 8`。每段音频约 19 MB，按接口限额调整。断点续跑使用相同参数。

## 连续运行与恢复

```bash
python scripts/asmr_subtitle.py status "$WORK_DIR" --fast --plan
python scripts/asmr_subtitle.py resume "$WORK_DIR" --until-review
```

普通 `status` 只读。它按源文件的绝对路径、设备、inode、大小、纳秒级修改时间和状态变更时间复用摘要。成功续跑后，工程内的 `.audio_hashes.json` 可供下次查询使用。旧工程没有缓存时首次查询仍需读取原音频或视频。`--fast` 跳过原始媒体摘要，仅供预览。`resume --finalize` 会绕过缓存，重新核对新转写所用的全部源文件。

状态沿用 `next`，并提供 `action`、`reason`、`requires_confirmation`。需重译时 `affected_tracks` 列出受影响轨道。

连续运行只处理已确认的自动步骤。无候选的 QC 会自动生成空审核记录，停在交付确认。MCP、来源待确认、旧审核、候选决定、应用、导出和学习选择均需另行处理。显式授权选项必须与当前步骤对应。

| 发生的变化 | 下一步 |
| --- | --- |
| 只改交付格式 | 保留字幕与有效 QC，重新交付并记录学习选择 |
| 改一处日文或匹配到的新术语 | 重新规划相关译轨，复用目标和上下文都未变的块。已编辑稿先核实来源 |
| 新增风险正则、调整可读性阈值 | 重做检查。命中范围变化时更新 QC |
| 翻译标签变更 | 重新规划 QC，按块检查缓存 |
| 再次更改已预演的决定 | 原预演失效，重新运行无参数的 `resume` 并查看差异 |

## 确认单轨识别修订

先检查 `status --plan` 中的 `stem` 和 `affected_tracks`。核对修过的日文稿和时间轴后，按轨道记录原因。例如修正了 `01.ja.asr.srt` 的首句时间，可运行以下命令。

```bash
python scripts/asmr_subtitle.py accept-asr "$WORK_DIR" --track "01" --reason "复听后修正首句起点"
python scripts/asmr_subtitle.py resume "$WORK_DIR"
```

该命令仅适用于有转写记录、音源和模型仍匹配的轨道。缺少转写记录、时间轴重叠、源文件变化或选择了 `reuse_existing` 时无法接受。原始转写摘要保留在 `asr_manifest.json`，该轨的 `accepted_edits` 记录前后摘要、时间和原因。工程确认及其他轨道保持原样。后续按实际变化更新译稿、复听证据和质检，人工修改过的译稿仍需核对。

## 模型预热和重试

本机音频上传、探测和聊天请求直连回环地址，拒绝 HTTP 重定向。首次聊天预热默认等待 180 秒。预热时间不计入行为检查。若提示预热超时，可查看加载进度并增加等待时间。空回复、思考泄漏或结构化输出失败仍需检查模型设置。

```bash
python scripts/asmr_subtitle.py resume "$WORK_DIR" --probe-timeout 300
```

翻译和 QC 请求遇到 HTTP 408、429、5xx、超时或连接中断时，最多额外重试三次。等待时间逐次加倍并加入少量随机延迟。服务端指定 `Retry-After` 时至少等到指定时间，超过 120 秒则停下并提示稍后续跑。400、401、403 和证书校验失败会直接停止。模型加载和卸载按独立规则执行。

## 本机 oMLX 切换

通常直接运行 `resume` 即可。统一入口在翻译和 QC 前调用 `prepare_model_stage.py`。它先核对已确认的模型和本机服务，再根据实际加载状态处理识别转翻译、翻译转 QC、QC 后重译等情况。模型切换和 Flash 速度检查分别计时。

- 仅对已确认的版本 2 工程、本机回环地址、`/v1` 路径和明确标记为 oMLX 的目标模型启用。同一服务的别名指向同一个已加载模型时直接复用。
- 工程内的 `model_stage_state.json` 保存上次使用的阶段和确认配置摘要。旧项目可根据匹配的翻译探测报告恢复上一阶段。若缺少可靠记录，脚本不会猜测该卸载哪个模型。
- 卸载前检查模型是否固定，以及服务有无正在运行、排队或加载的任务。服务忙时等待，超过时限会停在当前步骤。共享服务随时可能接到新请求，建议用 `--no-omlx-switch` 禁用显式加载和卸载。
- 查看 `subtitle_project/translate_stage.json` 或 `qc_stage.json` 中的 `omlx_switch`。`released` 表示已确认释放，`ready` 表示目标模型已加载，`protected_previous` 表示保留固定或状态不明确的模型。`management_unavailable` 表示服务没有开放管理接口，此时仍需通过常规聊天探测。
- 模型加载接口返回 409、500 或 503 时，会重新核对状态，最多补发一次加载请求。遇到 507 时请检查可用内存和固定模型。排除问题后直接续跑，已完成的译稿继续保留。

如果模型很大，可以延长等待时间。两个参数也可直接传给 `prepare_model_stage.py`。

```bash
python scripts/asmr_subtitle.py resume "$WORK_DIR" --switch-timeout 240
python scripts/asmr_subtitle.py resume "$WORK_DIR" --no-omlx-switch
```

## 恢复与审核

- ASR 按确认清单分配文件名。同名轨道会加稳定后缀。默认整轨处理。长音频可在 ASR 步骤执行下列命令，中断后用相同参数恢复。

```bash
python scripts/asmr_subtitle.py resume "$WORK_DIR" --segment-sec 900 --overlap-sec 8
```

分段需要 FFmpeg 和可读取的音频时长。每个成功片段单独落盘，重叠区按相同文本和时间交集逐一匹配，单侧识别的句子保留并提示复听。建议复听边界，尤其是连续低声、重复台词和长停顿。分段参数变化会产生新缓存。仅有文本且缺少时间戳的响应无法交付。

- 翻译前和质检前，HTTP 路线检查模型可用性。MCP 路线停在人工调用步骤，按已确认的工具生成对应字幕或全量 `qc_report.json`。检查该报告来源及覆盖范围后可运行 `resume --accept-mcp-report`。
- 结构、风险和可读性检查之后执行模型 QC。`review` 将报告整理为 `qc_review_items.json`。每项只编辑决定、理由、替换文本及证据字段，保留原编号、字幕、时间和上下文。旧轮次失效时，核对状态后执行 `resume "$WORK_DIR" --archive-review`。原报告、决定和预演保存在 `qc_history/`。专项深检使用独立输出文件，无法替代主报告。
- `apply` 步骤先运行不带 `--apply` 的 `resume` 生成预演。检查 `qc_dry_run.json` 后显式写入。`defer` 留在 `qc_manual_review.json`。修改后的文件须重新通过检查。
- `delivery_plan.targets` 会列出每个文件的 `create`、`update` 或 `keep` 动作。范围缩小时先归档多出的旧成品，避免混入新交付。
- 核对风险与可读性报告、台本及人工复听队列后，在 `export` 步骤确认交付。导出会回读成品并检查轨道、格式和内容。交付目录旁的隐藏导出记录用于防止同名覆盖，应保留在本机。若中断，保持输入和范围不变，用原来的 `--apply` 或 `--finalize` 命令续跑。发现人工修改或同名异源文件时，先核对和归档，禁止删除登记文件来绕过检查。

```bash
python scripts/asmr_subtitle.py resume "$WORK_DIR" --apply
python scripts/asmr_subtitle.py resume "$WORK_DIR" --finalize
```

## 字幕交付格式

- 文件放在作品根目录的 `subtitles/` 下。沿用确认清单中的 `stem`，保留轨号、空格和版本后缀，中文语言标记为 `.zh`。例如 `01 Quiet 夜.mp4` 对应 `01 Quiet 夜.zh.vtt`，选择 SRT 或两种格式时可交付 `01 Quiet 夜.zh.srt`。
- 文件采用 UTF-8、无 BOM、LF 换行。两种格式使用同一条媒体时间轴，精度为毫秒。字幕按时间递增，起点早于终点，条目之间不重叠，以空行分隔。
- VTT 以 `WEBVTT` 和空行开头，时间写作 `00:00:00.125 --> 00:00:01.250`。SRT 从 1 连续编号，时间写作 `00:00:00,125 --> 00:00:01,250`。
- 仓库中的 `tests/fixtures/player/` 提供同一轨的两份样本。播放器读入后应识别中文，两条字幕分别位于 0.125 至 1.250 秒和 3723.456 至 3724.789 秒。

## 复听清单

校验时生成 `listening_review.json`。核对 `listening_count` 和 `stale_evidence`。旧报告和日文摘要不符时，重新做台本比对或声道检测。带编号的疑点会触发双轮 QC 的深检窗口。缺少对应字幕的声道活动只进入复听清单。台本文件更新后需重新运行比对。

启用[复合 ASR](flash.md)后，`resume --until-review` 可依次执行 `composite-asr`、`translation-asr` 和 `qc-asr`。后两个阶段只处理有对应疑点的轨道。查看 `status` 中的 `composite_asr.secondary_seconds` 和 `review_windows` 了解已用秒数和待核对区间数。QC 后的候选单独列在 `qc_review.md` 和 `qc_review_items.json`，不会使同一批 QC 失效。

## 学习整理

确认没有待修正项后，按用户选择运行一次 `resume --learning`。`skip` 只写项目记录，`agent-assisted` 或 `user-review` 生成候选审核包。任何选项都不会自动批准长期规则。另见[学习库指南](learning_library_guide.md)。

```bash
python scripts/asmr_subtitle.py resume "$WORK_DIR" --learning skip
python scripts/manage_shared_corpus_review.py --list-queue
```
