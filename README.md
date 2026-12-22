# ASMR Subtitle Translator

这是一个面向简体中文 ASMR 字幕工作的 Skill 项目，主要服务于日文 ASMR / 同人音声的翻译、校对、质检、导出和学习回收。

它适合做这些事：

- 扫描作品目录中的音频和视频，自动提取视频音轨；
- 复用或创建日文 ASR 字幕；
- 把日文 ASMR 字幕翻成自然的简体中文；
- 维持术语、语气和 ASMR 可读性一致；
- 跑强制模型 QC 和风险检查；
- 导出最终 `.zh.vtt` 或 `.zh.srt`；
- 保留中间产物，方便续跑、复核和学习整理。

## 入口

Skill 的入口文件是 [SKILL.md](SKILL.md)。目前的工作流是：

1. 先读 `SKILL.md`。
2. 再读 `docs/task_routing.md` 和对应的工作流文档。
3. 然后调用 `scripts/` 里的脚本完成流程。

统一入口可直接使用，详细步骤见 [CLI 使用说明](docs/cli_design.md)。在仓库根目录运行，`WORK_DIR` 指向作品根目录。

```bash
python scripts/asmr_subtitle.py init "$WORK_DIR"
python scripts/asmr_subtitle.py run "$WORK_DIR" --interactive
python scripts/asmr_subtitle.py status "$WORK_DIR"
```

按确认单填写 `answers.template.json` 的副本，保存为 `answers.json`。提交后用 `resume` 执行下一步。

```bash
python scripts/asmr_subtitle.py run "$WORK_DIR" --interactive --answers "$WORK_DIR/subtitle_project/answers.json"
python scripts/asmr_subtitle.py resume "$WORK_DIR"
```

默认每次 `resume` 推进一个阶段。如需连续完成已确认的自动步骤，用 `resume "$WORK_DIR" --until-review`。遇到审核、应用修订、交付或学习选择时会停下。`status` 只读，`status "$WORK_DIR" --fast` 省略原始音频的内容校验。单项工具用法见[共享执行步骤](docs/workflow_common.md)。

手动修正日文字幕后，可按[单轨确认步骤](docs/cli_design.md#确认单轨识别修订)保留改动。模型冷启动较慢时可用 `resume "$WORK_DIR" --probe-timeout 300` 延长预热等待时间。字幕交付采用[统一的命名与时间码约定](docs/cli_design.md#字幕交付格式)。

## 视频音声

可以直接给出一个视频，也可以把视频与音频放在同一个作品目录里。单个视频从这条命令开始，后续确认和续跑沿用上面的步骤，`WORK_DIR` 设为视频所在目录。

```bash
python scripts/asmr_subtitle.py run "/path/to/本篇.mp4" --interactive
```

支持 MP4、MKV、MOV、WebM、AVI 等格式。确认单会列出视频、音轨数和跳过原因。转写时由本机 FFmpeg 提取第一条音轨，只把音频交给识别模型。临时 WAV 在转写结束后清理，原视频保持不变。默认导出 `subtitles/本篇.zh.vtt`。长视频分段和多音轨说明见 [CLI 使用说明](docs/cli_design.md)。

## Flash 和复合 ASR

在开工确认单中选择 `flash` 可启用批量短句翻译和两轮质检。所有模式都可单独开启复合 ASR。主模型置信度偏低、轻声空白、左右声道疑似重叠，以及翻译和 QC 标出的误听疑点，都可触发第二模型局部复听。三个阶段共享每轨预算，默认 120 秒。候选留给人工核对，日文主稿和时间轴保持不变。配置、阈值和跨平台后端见 [Flash 与复合 ASR](docs/flash.md)。

## oMLX 工序切换

在同一个本机 oMLX 服务上使用不同模型时，`resume` 进入翻译或 QC 前会先核对目标模型。服务空闲时，脚本会请求释放本工程上一步用过的未固定模型，等释放完成再加载目标模型。共用同一模型的工序直接复用。默认给切换留出 120 秒，之后再单独检查输出质量和速度。

多人共用服务时可加 `--no-omlx-switch`，由服务自行管理模型。遇到加载失败时，查看[切换记录和恢复步骤](docs/cli_design.md)。

## 自动检索记忆

翻译和 QC 逐块查询日文、中文及上下文。同一条规则优先使用本作设定，其次是个人长期库，最后是包内基础库。个人库仍保存在使用者目录，升级 Skill 不会覆盖它。通过本机回环地址运行时可使用三层提示，远程 HTTP 只附加内置提示。MCP 仍需手工交接。

```bash
python scripts/asmr_subtitle.py memory status "$WORK_DIR"
python scripts/asmr_subtitle.py memory search "$WORK_DIR" --track "01" --query "お兄ちゃん"
```

[学习库指南](docs/learning_library_guide.md)说明了规则格式、检索范围、批准、导入导出和可选索引。遇到台本差异或疑似漏听时，先看 `subtitle_project/listening_review.json`，再决定是否修改。

## 输出结构

默认情况下，项目文件会放在源音声目录里：

```text
RJ012345/
  subtitle_project/   # ASR、SRT 工作文件、run profile、QC、报告、学习草稿
  subtitles/          # 最终 .zh.vtt / .zh.srt 交付文件
```

`subtitle_project/` 放可恢复的工作产物，`subtitles/` 只放最终交付字幕。

## 本机共享状态

已安装的 Skill 包在普通字幕工作中按只读使用。用户级状态放在 Skill 包外面，这样同一台机器上的多个本地 agent 可以共享。

```text
~/ASMR-Subtitle-Translator/
  learning/           # 共享学习库和 review 队列
  asr/                # 共享 Python Whisper 虚拟环境和模型缓存
```

可以用环境变量覆盖默认位置：

```bash
ASMR_SUBTITLE_LEARNING_DIR=/path/to/learning
ASMR_SUBTITLE_ASR_DIR=/path/to/asr
```

## 质量规则

- 保持 SRT 编号、顺序、开始时间、结束时间稳定，除非明确要重定时。
- 翻译必须覆盖所有目标字幕编号。
- 模型 QC 的建议只是候选证据，不会自动改字幕。
- `draft` 可以快，但不能假装成精品质量。
- 项目发现不会自动晋升到共享语料库。

## Shared Corpus Review

收尾时，agent 会先问你还有没有要修正的地方，以及要不要现在整理学习库。  
如果你选择整理学习库，它会继续问你要走哪一种：

```text
1. 让 agent 协助做 shared corpus review；
2. 先把项目加到 review 队列，之后你自己审；
3. 跳过这次 shared corpus review。
```

只有你明确 `approve` 的条目，才会迁移到共享的用户学习库。项目级、证据不足、只适用于单作设定的内容，会留在 `$PROJECT_ROOT/learning/`。

处理完当前项目后，agent 会再看一次 review 队列。如果里面已经有待审 packet，它会提醒你现在要不要顺手处理。

查看 review 队列：

```bash
python scripts/manage_shared_corpus_review.py \
  --list-queue \
  --json-out "$PROJECT_ROOT/learning/review_queue_status.json"
```

从待审队列取出对应的 `packet_json` 路径，设为 `PACKET_JSON`。以下命令只迁移已明确批准的候选。

```bash
python scripts/manage_shared_corpus_review.py \
  --apply-approved \
  --packet "$PACKET_JSON"
```

## 文档

- [docs/task_routing.md](docs/task_routing.md): 选择正确的工作流。
- [docs/preflight_confirmation.md](docs/preflight_confirmation.md): 模型调用前需要的确认。
- [docs/asmr_subtitle_workflow_with_script.md](docs/asmr_subtitle_workflow_with_script.md): 有台本时的流程。
- [docs/asmr_subtitle_workflow_no_script.md](docs/asmr_subtitle_workflow_no_script.md): 只有音频时的流程。
- [docs/learning_library_guide.md](docs/learning_library_guide.md): 学习库和 shared corpus review 规则。
- [docs/platform_compatibility.md](docs/platform_compatibility.md): 后端和平台规则。
- [docs/cli_design.md](docs/cli_design.md): 统一 CLI 用法与恢复流程。

## 本地验证

请用 Python 3.10 或更新版本，并在当前环境准备好 `scripts/requirements.txt` 中的依赖。在仓库根目录执行以下命令。

```bash
python -m unittest discover -s tests -v
python tools/build_skill.py
```

构建结果在 `dist/asmr-subtitle-translator.zip`，内含版本和文件摘要。构建只读取白名单文件。可用 `python tools/build_skill.py --verify "$SKILL_DIR"` 对照已解压的安装目录。核对过程只读，既有安装不会被自动替换。

测试使用临时目录、模拟回复与合成音频。音频集成测试依赖 FFmpeg 和 ffprobe，缺少工具时对应测试会跳过。改造内容及测量方式见[三阶段计划与验收记录](docs/modernization_plan.md)。
