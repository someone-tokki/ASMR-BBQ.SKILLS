# 有对照台本的 ASMR 烤肉工作流

适用场景：作品文件夹内有官方台本、初稿台本、PDF、TXT、HTML、字幕文本或类似可对照文本，需要为每条音频生成单独可挂载的简体中文字幕。

执行前先用 `docs/task_routing.md` 确认属于有台本路线，再阅读 `docs/asmr_translation_corpus.md` 索引，并按需要加载 `references/style.md`、`references/terms.md` 和 `references/risk-notes.md`。完成后先把新学到的术语、错词和风格规则写入项目 work record；收尾时询问用户是否要整理学习库，只有明确 approve 的条目才迁移到 shared corpus。

## 目标

- 每条音频生成独立中文字幕；工作中间格式可继续使用 `.zh.srt`。最终交付默认导出 WebVTT，即 `.zh.vtt`；如果用户明确要求，也可交付 `.zh.srt` 或同时交付两种格式。
- 保持字幕时间轴、编号、条目数与日文 ASR 对齐。
- 中文自然、有人情味、符合人物关系和场景，不生硬直译。
- 拟声词、耳语、喘息、亲吻、舔耳、长段重复音效可简化，但不能误改剧情。
- 以台本作为剧情、措辞和专有设定的主要参考，用它校对 ASR 和翻译；但不要直接把台本硬切成字幕，除非用户明确要求。
- 所有优化都不能破坏质量底线：保持 SRT 编号、顺序、开始时间、结束时间不变；翻译输出必须覆盖所有目标编号；context halo 只用于理解，不能写入输出；QC 建议只能作为候选，不能直接自动改字幕；ASMR 语义、角色关系、动作连续性优先于机械压缩 chunk；缓存命中不能复用到内容、模型、prompt/schema、参数或上下文不一致的 chunk。

## 输入与输出

输入：

- 原始 ASMR 目录，例如 `/path/to/asmr/RJxxxx`
- 音频文件目录，通常包含本篇、EX/free talk、bonus、DLC、特典、促销/试听部分
- 对照台本，例如 PDF/TXT/HTML
- 可用的 ASR/翻译工具和模型。工具可以变化，流程不绑定某个固定模型。

输出：

- 工程根目录：默认 `$PROJECT_ROOT=$SOURCE_PROJECT_DIR/subtitle_project/`
- 日文 ASR：`$PROJECT_ROOT/<asr_dir>/*.ja.asr.srt`
- 中文 SRT 中间稿：`$PROJECT_ROOT/srt_work/*.zh.srt`
- 中文本篇字幕：默认 `$FINAL_SUBTITLE_DIR/*.zh.vtt`；用户指定 `srt` 或 `both` 时可输出 `.zh.srt` 或两者
- 促销 SRT 中间稿：`$PROJECT_ROOT/promo_srt_work/*.zh.srt`
- 促销字幕：默认 `$FINAL_SUBTITLE_DIR/*.zh.vtt`；用户指定 `srt` 或 `both` 时可输出 `.zh.srt` 或两者
- 可选比对报告：`$PROJECT_ROOT/asr_vs_script_report.md`
- 可选双声道补漏：`$PROJECT_ROOT/channel_recovery/<track>/`

`$SOURCE_PROJECT_DIR` 默认是源 ASMR 作品根目录；`$PROJECT_ROOT` 默认是 `$SOURCE_PROJECT_DIR/subtitle_project/`，不再默认创建 `generated_subtitles/<WORK_ID>`，也不要把 `project_config.json`、QC 报告、ASR 中间稿等散放在作品根目录。ASR、SRT 中间稿、QC 报告、台本比对报告、review notes、学习库草稿等工作产物放在 `$PROJECT_ROOT` 下的专用子目录/文件。最终字幕统一放进 `$FINAL_SUBTITLE_DIR`，默认是 `$SOURCE_PROJECT_DIR/subtitles/`；不要再按 `WAV 本編/`、`プロモーション用音声/`、`音声/` 等音频目录创建同名成品目录。默认最终字幕为 `.zh.vtt`；用户指定 `srt` 或 `both` 时，可放 `.zh.srt` 或两种格式。本篇、EX、促销/试听字幕都可以放在同一个 `$FINAL_SUBTITLE_DIR`，用保留来源轨道 stem 的文件名区分，避免覆盖。

DLsite 音声自带字幕常见格式是 WebVTT。默认最终导出格式按 `.vtt` 处理；如果用户明确要求 `srt` 或 `both`，按用户选择交付。`.zh.srt` 默认仍作为 ASR、翻译、校验和手修阶段的中间格式保留。

## 工具选择原则

工具和模型不是流程的一部分，只是实现手段。每次开工时先确认当前机器上可用的 ASR、翻译后端、模型路径和 API 地址，再选择“当下效果最好且速度可接受”的组合。跨平台规则见 [platform_compatibility.md](platform_compatibility.md)。

如果使用第三方平台或本地推理服务，比如 Ollama、oMLX、LM Studio 或类似工具，优先走它们官方提供的调用接口。若该平台提供的是 OpenAI-compatible API，就优先直接调用这套接口，而不是通过间接包装、非官方桥接或界面自动化去调用。Windows/WSL 默认优先 Ollama；没有 Ollama 时，agent 应按环境检测结果回退到其他可用 OpenAI-compatible 后端。端口优先采用平台官方默认端口；只有在默认端口被占用、服务不可用或平台明确要求时，才改用其他端口。这样更容易：

- 观察模型是否真的在运行。
- 查看实际占用的端口、请求和日志。
- 排查失败是出在模型、服务还是脚本。
- 保持脚本、监控和后续排障方式一致。
- 尽量减少“同一工具在不同端口间漂移”带来的混淆。

`RJ01201653` 的历史可用组合只作为旧项目记录，不是默认路线：

- ASR 可选示例：用户明确选择 `mlx_whisper` 时，可用 `mlx-community/whisper-large-v3-mlx-4bit` 或其他已准备好的 ASR 模型。
- 默认翻译后端：`auto`。Windows/WSL 优先 Ollama；macOS 可继续使用 oMLX 的 OpenAI-compatible 本地 API；LM Studio、本机其他推理服务或云端模型作为 fallback。
- 翻译模型示例：`Qwen2.5-32B-Instruct-GGUF-Q4_K_M`
- 依赖示例：`tqdm`, `PyYAML`, `pdftotext`

替换原则：

- ASR 可以换成更强 Whisper、WhisperX、其他日语 ASR 或云端 ASR，只要输出可解析的日文 SRT/JSON。
- 翻译模型默认走当前平台可用的高质量日译中模型；Windows/WSL 优先 Ollama，macOS 可优先 oMLX。如需更换成本地其他后端或云端模型，必须仍能稳定按编号返回中文字幕。
- 如果模型支持“关闭思考/隐藏 reasoning”，应关闭，避免污染字幕输出。Qwen 类模型可使用 `chat_template_kwargs: {"enable_thinking": false}`。
- 若从 oMLX 换到其他后端，优先保留 OpenAI-compatible API 形式，便于复用脚本；否则可替换脚本但保持同样的输入输出约定。
- 如果需要访问 Metal、LM Studio/oMLX/其他本地 API、桌面音频目录或下载模型，agent 应直接请求用户批准，不要绕过权限。不要默认用 `pip install` 或模型下载来补 ASR 后端；缺少 ASR 入口时先停下来，让用户选择已有 ASR、已安装的本地 ASR 工具或明确批准的 ASR 服务。
- 长任务应优先使用脚本侧进度条展示进度；无报错时不要每几个分块向用户汇报一次，只有出现错误、需要用户决策或阶段完成时再说明。
- 模型质检是必经步骤，不是可选项。有台本时仍以台本为主要依据，模型 QC 只作为辅助补漏，用来发现 ASR 同音错词、翻译模型误解上下文、局部台词逻辑不通等问题。

## 使用顺序

从[统一入口](cli_design.md)或[共享执行步骤](workflow_common.md)开始。先完成扫描与开工确认，再运行转写、翻译及质检。以下步骤补充每个阶段要核对的证据。所有目录和命令以共享步骤为准。

5. 台本对照

   - 若台本是 PDF，先抽取文本。
   - 使用 `compare_asr_to_script.py` 生成 ASR 与台本的模糊比对报告。下例的 `--pdf` 兼容旧命令。PDF、UTF-8 TXT、Markdown、HTML 均可用 `--script`。没有对应台本的特典可用 `--skip-track` 逐个指定轨道名。
   - 默认同时生成 `asr_vs_script_report.json`，记录版本、字幕摘要、对应页或行范围、相似度及候选编号。文本按 40 行分组，HTML 取提取后的文本行。相似度用于定位复听范围，不能直接判断译文对错。更新台本或日文后重新比对，保持默认 JSON 位置供工作流读取。

   ```bash
   python scripts/compare_asr_to_script.py \
     --pdf "/path/to/script.pdf" \
     --asr-dir "$ASR_DIR" \
     --out "$PROJECT_ROOT/asr_vs_script_report.md"
   ```

   重点看：

   - ASR 是否和台本大体一致。
   - 哪些低置信片段明显是 ASR 幻觉。
   - 促销/试听、EX/free talk、bonus、DLC、特典等附加音频通常不一定有完整台本，需单独处理。

8. 内容校对

   校对原则：

   - 明显 ASR 错词必须修。
   - 影响剧情、人称、性行为类型、人物关系的错译必须修。
   - 长段重复喘息/拟声可压缩为 `[喘息声]`、`[亲吻声和舔耳声]`、`撸撸……` 等。
   - 台本中长时间连续重复同一拟声词时，不要逐字铺满字幕。短段可保留少量节奏，如 `啾……啾啾……`；超过一条字幕或持续数秒的同类音效，优先压缩成 `[持续亲吻声]`、`[长段舔耳声]`、`[持续摩擦声]`、`[长长的喘息声]`。
   - 校对拟声词时必须对照日文台本或日文 ASR。先判断原文拟声对应的是亲吻、舔耳、手冲摩擦、抽插、喘息还是其他音效，再决定中文提示；不要只根据中文重复字符自行猜音效类型。
   - 如果拟声中夹着有效台词，只压缩纯音效部分，台词必须保留。处理目标是保留 ASMR 氛围，不让字幕变成重复字符墙。
   - 不为了文学性大改原句；保持可读、顺口、贴情境。
   - 手修只改字幕内容，不改时间轴和编号。

9. 台本复核

   有台本时，重点用台本确认：

   - ASR 同音错词。
   - 角色称呼和语气。
   - 轨道之间剧情连续性。
   - 专有设定、人物身份、关系变化。

   不要盲信 ASR；当 ASR 与台本冲突，优先结合台本和上下文判断。模型建议若与台本冲突，默认先视为 QC 误报，除非相邻字幕、音频标题或促销剪辑语境能证明台本不适用于当前音频。

   - agent 处理 QC 建议时，不能仅凭自身模型判断；必须对照日文 ASR、当前中文字幕、相邻字幕、台本和语料库规则。agent 的职责是执行证据驱动的修正流程，而不是凭感觉重翻。
   - `qc_report.json` 中的建议是候选，不可照单全收。修正前回看相邻字幕、台本对应段落和轨道标题；有台本时以台本和上下文为准。
   - `accept` 必须写明来源证据、处置理由和最小替换文本；`reject` 必须写明误报理由；`defer` 必须标记 `review_required=true` 并写清人工或音频复核方式。语义、人称、术语、动作、情绪、因果和程度改动不得只凭 QC 建议接受。
   - 明确正确的建议应修正；明显违背台本或上下文的建议记录为误报，不修改字幕；无法判断的条目标为待复核，不能因“更自然”扩写原文。

11. 附加音频单独复查

   促销/试听经常是本篇剪辑或重录；EX/free talk、bonus、DLC、特典也可能有独立剧情或独立台词。不能假设本篇修过就等于附加音频也修过。

   - 单独扫附加音频 SRT 中间目录，例如 `$PROMO_ZH_SRT_DIR` 或其他清晰命名的附加音频目录。
   - 单独跑模型质检，或在同一次 QC 中覆盖附加音频 ASR 与附加音频字幕目录。
   - 单独打印全文人工读。
   - 单独跑结构校验。
   - 只有用户明确要求只翻正片、跳过促销/试听、跳过 DLC/特典或指定文件范围时，才排除对应音频；排除理由要写入项目记录或最终说明。

## 交付清单

- 告知用户成品路径。
- 说明本篇和所有附加音频是否都完成，例如促销/试听、EX/free talk、bonus、DLC、特典；如有明确跳过，说明用户指定的范围或跳过理由。
- 说明结构校验结果。
- 说明最终字幕格式：默认 WebVTT `.vtt`，或用户指定的 `.srt` / `both`。
- 说明模型质检是否完成，`qc_report.json` 路径在哪里。
- 说明 `project_config.json` 路径和最终 `output_format`。
- 说明本次新增了哪些项目级经验，或说明没有发现值得沉淀的新规则。
- 学习自检摘要：哪些内容进入 work record，哪些进入 shared corpus review packet/queue，哪些保持 pending/project-only，哪些候选被判定为误报或不学习。
- 说明 shared corpus review 状态：用户选择 `agent-assisted`、`user-review`、`skip`，或尚未选择；未获明确 approve 的内容不得称为已进入 shared corpus。
- 说明 review 缓冲区是否还有 pending packet；如有，询问用户是否现在处理或继续保留。
- 简述修过的主要问题类型。
- 如有无法确认的句子，列出文件名和编号，不要假装确定。
