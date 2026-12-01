# GuideBot-UniTree

## 流式手势测试（当前入口）

默认时序统一为`aligned`。模拟手势的真实语音对话：

```bash
conda activate GuideBot
python main.py --gestures --timestamps
```

真机对话（先关闭其他双臂控制程序）：

```bash
python main.py --gesture-backend unitree --timestamps
```

均需Enter开始。流式使用`GuideBot/gesture/prompt_stream.md`，不使用整段`prompt_preplan.md`；启用手势时默认不增加启动缓存（GUIDEBOT_GESTURE_STARTUP_BUFFER_S默认0）。可显式设置`GUIDEBOT_GESTURE_TIMING_MODE=immediate`回到旧时序。

启动时打印Session logs目录；手势服务日志所在目录新增`gesture-summary.json`，按response_id实时更新每轮回复文本、模型请求与耗时、候选动作、调度/修订、下发、完成、跳过和取消原因，以及收到的对齐锚点数量与版本。原始事件仍在同目录`gesture.jsonl`。通过job_id可关联候选与跳过项；通过request_id可关联请求及耗时。`dispatched`仅表示尝试下发，不保证执行成功，需同时查看execution、errors、skipped及completed；对齐状态不能证明实际出声同步，仍需现场观察。


宇树 G1 导览机器人：StepFun 实时语音、G1 SDK 音频播放、单通道麦克风、
LocalVQE 与 AGC2 增强、知识检索，以及可选的文字时间戳、动作规划和真实上肢执行。

```bash
conda activate GuideBot
python main.py
# 不保存音频，仍保存事件、错误和会话结果
python main.py --no-diagnose-audio
# 可选时间戳、动作规划（模拟执行）
python main.py --gestures
```

按 Enter 开始，再按 Enter 结束。正常入口仅使用 StepFun。
启动需要本机 Foxy、SDK、模型、Python3.8 GuideBot 环境和已同步知识库，不是全新机器的一键安装器。

## 本机其他账户首次安装

fork/clone 后运行：

```bash
source /opt/conda/etc/profile.d/conda.sh
conda env create -f environment.yml
conda activate GuideBot
python tools/deployment/setup.py install
```

脚本从本机 `/var/tmp/guidebot-runtime` 校验并安装模型和音频原生库，
安装当前 Python 3.8 固定依赖，构建本账户的运动程序与 ROS 接口。
每个账户仍需填写自己的 API 密钥并显式同步知识库。
完整步骤见[安装与环境恢复](docs/setup.md)。`requirement.txt` 引用标准清单 `requirements.txt`。

## 边说边动（手动真机试验）

先开启 G1 运控模式并关闭旧运动服务。在仓库根目录使用单终端：

```bash
python main.py --gesture-backend unitree
```

按 Enter 后自动启动运动子进程、接管上肢并连接语音；再次 Enter 停止并释放。
不要同时手动运行运动服务。原 `--skip-joint-limits` 参数已移除，使用 fork 的 URDF 范围审计配置。
需配置 `STEP_SECRET` 和 `DEEPSEEK_API_KEY`；默认录音保留。
动作采用 fork b84ff1f 的物理资产、Sequence 下发和生命周期；上下文只作建议。
LLM 使用相对于本条回复播放起点的固定 `start_s/end_s`，不因规划延迟重新计时。
过期或剩余时间不足则丢弃；新动作先制动取消旧动作，再检查能否在原期限内完成。
动态核心保持录制时长，不按模型 duration_s 续时或强行压缩；固定期限不依赖文字对齐。
10个有效资产均可供LLM选择，包括B_Neutral_Rest。
本地状态分为倾听和说话：倾听请求B_Neutral_Rest，播放开始后才执行LLM队列。
确认打断或预计播完时取消当前队列并回B_Neutral_Rest；云端response.done不结束说话。
文本可提前规划，但播放前不执行；过期回复和迟到结果不能恢复动作。
播完沿用播放时长估计，SDK没有设备结束回执。

序列起步时，14个手臂关节最大实测／指令偏差超过0.3rad才拒绝，包括B_Neutral_Rest。
此前现场约0.0357rad偏差现可通过此检查；实际动作效果仍待真机验收。

不加参数仍是原来的纯语音，`--gestures` 为模拟动作。
原有目录与 LocalVQE v1.2 → AGC2 语音完整保留。
详细适配与验证见 [fork逻辑接入](docs/experiments/fork-logic-preserved-layout-20261124.md)。

## 固定语音前端

正式入口固定为 LocalVQE v1.2（AEC + NS + 去混响）→ WebRTC AGC2。
关闭 RMS gate，参考延迟 0 ms，音频在 AGC 后重采样至 StepFun 所需的 24 kHz。
AGC2：增益变化上限 3 dB/s，初始饱和余量 24 dB，噪声增益约束 -50 dBFS，
量化前峰值上限 -1 dBFS。这不等于所有人声 RMS 达标，也不保证分离旁人交谈。

正式入口不提供 provider、AEC/AGC/gate 开关或参考延迟实验参数。
`LOCALVQE_MODEL` 不改变正式入口选用的 v1.2 权重；实验模型通过 tools/ 驱动工具对比。
模型、AGC/gate 与时序对照工具保留在 `tools/audio/`、`tools/timestamps/`。
AGC2 动态库可用 `GUIDEBOT_AGC2_LIBRARY` 指定；构建入口为 `drivers/agc2/build_agc2.sh`。

## 可调参数与配置

| 参数 | 用途 |
| --- | --- |
| `--vad-energy 0..5000` | StepFun 服务端 VAD 能量阈值，默认 4999 |
| `--voice NAME` | StepFun 音色，未指定时沿用 STEP_VOICE 或服务默认 |
| `--sync-knowledge` | 启动前同步知识库 |
| `--diagnose-audio` / `--no-diagnose-audio` | 保存/不保存音频，默认保存 |
| `--timestamps` | 可选 FP32 字级时间戳 |
| `--gestures` | 动作规划；模拟执行，同样经ROS2管理 |
| `--gesture-backend simulated/unitree` | 模拟/真实动作 |

密钥读取 `~/.config/guidebot/conversation.env` 中的 `STEP_SECRET`；
可通过 `GUIDEBOT_CONFIG_FILE` 指定配置文件。现有环境变量 `STEP_VOICE`、
`G1_PLAY_CHUNK_MS`（默认 1000）、`G1_SPEAKER_GAIN`（默认 1.5）继续支持。
不改动本机既有密钥文件。当前模型为 `stepaudio-3-realtime-preview`。

## 音频与日志

会话输出位于 `~/.local/state/guidebot/ros2/foxy-*/session`。
默认保存原始麦克风、LocalVQE 后、AGC 后及扬声器提交参考音频。
各轨按样本拼接；精确收包/SDK 提交时间见 `audio-index.jsonl`。
扬声器参考可能含中断时尚未实际播出的部分，不能视为实际声学输出。

`--no-diagnose-audio` 禁用音频轨和音频索引，仍保存 `events.jsonl`、`result.json`；
启用动作或时间戳时也保留其日志。不会因关闭录音关闭语音前端。

## 仓库结构

- `GuideBot/runtime/`：本机Foxy进程引导、独立环境和资源工作进程管理。
- `GuideBot/ros2/`：节点、launch、配置、接口定义。
- `GuideBot/conversation/`、`gesture/`：语音和动作业务，与节点适配分离。
- `GuideBot/agent/`：人设和知识文本。
- `tools/`：动作制作、预览、诊断及实验入口。
- `drivers/`：硬件与模型适配；LocalVQE 和时间戳权重位于本机 models 目录，不纳入 Git。
- `assets/motion/`：轨迹、位姿、序列、元数据及动作目录。
- `archive/`：豆包 demo、历史豆包 provider 和旧运动示例，不参与正式运行。

运动入口见 [驱动说明](drivers/unitree_motion/README.md)。
仅真实动作模式在 Enter 后自动启动运动服务；纯语音和模拟模式不接管上肢。
目录与依赖说明见 [仓库结构](docs/repository-layout.md)，归档范围见 [归档清单](archive/README.md)。
实验依据保留在 `docs/experiments/`，不将历史方案作为当前默认。

继续开发先读 [Agent 续接文档](docs/AGENT_HANDOFF.md)。
知识文本仍需运营方核实，不把示例或待确认信息当成场所事实。

### ROS2统一运行

正式入口只有main.py。本机Foxy与GuideBot Python3.8，ROS launch管理四个核心节点；宿主保留音频、模型与宇树SDK，接受ROS会话管理器控制。旧直连入口已归档。

```bash
# 语音＋模拟动作；需按Enter，使用真实语音API
python main.py --gesture-backend simulated
# 真机上肢；先开运控，不要另外启动运动服务；仍需按Enter
python main.py --gesture-backend unitree
```

[本机Foxy迁移方案](docs/plans/foxy-local-runtime-migration.md)；[结构和运行关系](docs/repository-layout.md)。

迁移已通过离线测试；真实语音与真机效果仍需按Enter人工验收。

本机迁移验证与时间戳性能限制见 [实施报告](docs/experiments/foxy-local-migration-20261124.md)。

时间戳已采用 FP32，保留1线程、预测器复用和完整前缀策略。对照见 [复测报告](docs/experiments/timestamp-runtime-retest-20261125.md)。

### 四个核心节点

- Session Manager：会话激活、健康检查和停止协调。
- Conversation：语音事件、转写和Runtime资源入口。
- Gesture：可信上下文、Planner和Scheduler；内部函数调用，不再有规划ROS Action。
- Motion：动作执行、取消、控制权与硬件保护边界。

GestureService保留调度线程、输入队列和规划线程池；ROS回调不执行阻塞式模型请求。
StepFun仍提供端到端实时语音，音频16ms流水线留在隔离的Runtime资源进程。
四个ROS节点不代表系统只有四个进程。结构与验收见[四节点收敛](docs/experiments/four-core-nodes-20261125.md)。

### 流式请求与回复时延诊断

语音会话目录新增`reply-latency.jsonl`，终端也打印`reply.latency`。只统计本机收到云端`speech_stopped`到该轮首次`playback.started`的间隔；按用户轮次与回复ID关联，重复开始事件不重复计数。该值不含结束事件到达前的检测/传输时间，也不是实际声学停声到出声测量。

在手势日志目录的`planner-requests/<request_id>/`中，每次规划保存：

- `input.json`：累计回复文字与实际payload，包括可选锚点、对齐、播放进度、上下文和动作历史。
- `messages.json`：实际发送的System/User消息（包含动作描述，不含鉴权头）。
- `raw-response.txt`：模型返回的原始JSON文本，保留无效动作以供检查。
- `validated-actions.json`：通过格式/资产校验的候选动作，仍可能在调度时跳过。
- `result.json`：耗时、无效计数及原因，或请求失败信息。

通过请求编号与`gesture-summary.json`、`gesture.jsonl`关联，检查模型当时看见什么，以及候选为何未执行。若取消或网络失败，原始响应可能不完整；无返回内容时相应文件可能不存在。

### 流式修复后的调度与日志

新动作可以提前引用原文已到但时间戳未到的后文，时间戳到达后才校验执行；已有时间戳的引用须保留规划提前量。已提交或完成的表达排除，未提交候选可继续参与重规划。模型看过的文字仍可在后续对齐到达时补规划，不再仅保留文本末尾16单元。播放后的候选预留约2秒规划提前量及1秒入口时间。

在线对齐默认采用main的GPU标点窗口：从已确认标点前末字end继续计算，每0.5秒检查，结束只补当前尾窗、不做全文修复。没有标点时窗口可以增长。混合窗口保留作离线实验，当前不作为默认。文本快照合并、音频完整合并传递、取消优先处理。离线导览素材的完整音频对齐不变。当前默认不增加播放缓存，动作不阻塞语音，真机同步和时间戳精度仍需重新实测。

`gesture.jsonl`仅由手势服务写入，宿主ROS传输事件单独保存为`gesture-transport.jsonl`；旧会话的损坏日志不会自动修复。

### 低延迟在线动作策略

语音默认不等待动作（启动缓存默认0）。DeepSeek SSE每解析一个完整动作对象即回调；在线Prompt输出frame与原文quote(text/occurrence)，本地按本次完整text精确绑定单元编号，再校验eligible锚点。离线unit协议保持兼容。

新锚点可触发同文本重规划，保留约每秒一次限流及进行中的请求。冲突和替代候选保留在最多24条候选池，由本地选择互不冲突的暂选组合；小幅收益不切换计划，已提交动作不可替换。

不做同句顺延。迟到动作只能在原结束时间内缩短扩展核心或末帧保持；入口仍为1秒，完整轨迹和批准下限保留，窗口不足则跳过。裁剪不再保证关键词逐帧精确同步；单锚点最小核心且无额外保持的动作通常没有可裁剪余量。

### 混合时间戳窗口实验

在线动作时间戳默认device=cuda:0。语音主环境保持原有Python；时间戳自动使用本账户`~/.conda/envs/GuideBot-timestamps-gpu/bin/python`独立进程，经有界JSON/PCM通道通信，GPU预热在ready之前完成。可用GUIDEBOT_TIMESTAMP_PYTHON指定其他兼容解释器；GUIDEBOT_TIMESTAMP_DEVICE=cpu显式回退原CPU进程。CUDA缺失会明确报错，不静默冒充GPU。

本机已建立本账户GPU环境（Python3.8、torch2.0.0+nv23.05、CUDA11.4），原GuideBot Python3.10及其依赖保持不变。使用原来的conda activate GuideBot与main.py命令即可。alignment.ready记录实际device、子进程python和预热耗时。

同一GPU后端、main cf5b227、4段完整录音（6.34～18.12秒）各重复2次：main累计20.39秒、混合27.67秒；main零告警、混合6次顺序冲突，最终均完整覆盖。因此默认选择main标点窗口。比较提供最终全文、按0.5秒块输入，不是真实文字增量或声学精度评测。

离线对照（不播放、不调用API、不控制机器人）：

```bash
python tools/timestamps/compare_hybrid.py --session /path/to/session --output /tmp/hybrid-comparison
```

只使用完整speaker录音；退出截断的回复会标记跳过。最终原文提前提供，按0.5秒音频块模拟计算，非原始文本增量/真实墙钟回放；统计可用延迟是模拟值，覆盖率和修订次数不是声学精度证明。可加--strip-punctuation --window 4进行无标点短阈值压力测试。离线全文素材准备仍保持原有完整对齐。

### 无StepFun/无真机的实时流式动作验收

`tools/gesture/stream_recorded_demo.py`按历史保存的真实文本delta、音频包大小与到达时刻回放，去掉历史启动缓存；只调用DeepSeek，并使用当前GPU时间戳。音频重建自完整speaker16k参考，按24k原包累计采样游标分片；截断录音或文本不一致直接拒绝。虚拟播放从首包到达开始，不预对齐全文、不提前提供后续delta，也不实际播放声音。

```bash
python tools/gesture/stream_recorded_demo.py --source /path/to/session --response-id RESPONSE_ID --output /new/output/directory --live-planner
```

工具仅启动带唯一socket的原生`--offline-server`，显式接管离线Player，不触碰真实motion socket/DDS。先GPU预热，再按墙钟注入记录事件；生产GestureService/Planner/Scheduler/MotionExecutor编译的命令在原定时刻进入离线Player，以job_id完成回执判定成功。结束音频时取消未完成候选；成功动作必须完整执行，不把跳过计作成功。输出index.html（音频内嵌、可点击逐字/动作时间线）、speech.wav、speech-marked.wav、timestamps.json、alignment.csv、summary.json、native-execution.json以及原始规划日志。原生关节到位时间以约10ms轮询、最大关节差≤0.02rad的最近采样估计，不是真机传感器或人工声学真值。

本次交付：~/Desktop/GuideBot-stream-demo-20261201/index.html。当前30.48秒录音147/147单元，下发6条且原生全部完成，另1个候选到期跳过；before-candidate-pool保留4条完成的改进前对照，完整原因均保留。short-example为18.12秒/86单元/2条原生完成的另一轮。

### 候选池与动态提前量

未提交冲突候选不立即跳过，gesture.deferred表示暂未选中；等待其他方案失效、时间戳修订或组合收益变化时自动重选。已提交/完成动作是固定约束。候选真正超过可执行窗口后标candidate_window_expired，文本失效/播放结束仍取消；池上限24，满池不继续请求。

本地对有效候选进行O(n²)区间组合选择。分数为透明启发式：普通表达2、节拍/Nudge/Emphasis1.2、neutral1；多锚点加0.5，准备余量加分、占用与裁剪减分，邻近同动作重复减0.4。只有新组合比分数可行的旧组合高0.15以上才切换，不等于全局语义最优。24候选实测选择中位约0.25ms。

规划耗时估计取最近8次完整对象返回耗时的80%分位加0.2秒（无对象时以请求总耗时回退），范围0.6～4秒、初始1.5秒。已知锚点提供按动作/关键帧计算的可用列表；未知后文用保守语速筛选，仅用于规划排名，不能作为执行时间。payload包含recent_rejections和最低阶段时长，引导模型改选更远目标。已有两条未来暂选且没有新增失败/文本变化时抑制重复请求，继续本地重算。

对同一30.48秒录音：改进前4条完成/8跳过/7次请求；两次新模型实测分别5完成/1跳过/5请求、6完成/1跳过/7请求，均0取消/0执行错误、GPU147/147。模型输出不同，这不是调度器单因素实验；固定旧候选及到达时间的回放仍4条虚拟下发，验证暂存候选可恢复，并未证明同候选执行数增加。comparison.json保留全部对照。

### 真机观察已验证的6条动作

```bash
bash ~/Desktop/GuideBot-真机回放.sh
```

本入口回放桌面演示的已保存时序（30.48秒/6条），不重新规划，不调用StepFun/DeepSeek。按Enter之前只读校验音频PCM指纹、当前资产/时长、原生轨迹和无重叠窗口，不初始化音频或运动。按Enter后使用现有MotionRuntime与隔离G1Speaker接管/准备neutral，以首次SDK提交时刻为播放原点执行；逐job核对原生完成。结束准备neutral并释放，Ctrl+C清理语音与运动。真机动作遵守原有0.3rad偏差等检查。

独立只读检查：`python tools/gesture/rehearse_stream_demo.py`。`--robot`才显示Enter启动门；输入非空内容取消。实际日志写入~/.local/state/guidebot/experiments/stream-rehearsal-*。这验证保存轨迹的实体效果，不代表重新实测在线规划。用户需让机器人站稳、关闭其他双臂控制程序，并留出手臂运动空间。

### 播放尾段补规划

重规划不再依赖时间戳版本增长：播放头按3秒分桶，未来计划不足、验证拒绝及状态变化可在最终对齐后触发。空结果连续出现时重试间隔1.5→3→6秒，已有两条未来动作且近期有覆盖时抑制重复。eligible_quotes含原文context/出现次数，eligible_repeated_quotes提供重复词组的全局occurrence，recent_validation_rejections反馈范围错误。

foxy-9dv5ruto长回复38.68秒离线按原始流重测：7条命令均原生完成、171/171对齐、3个候选跳过、0执行错误；后段约28.67/32.74/36.81秒有动作。时间戳完成后18.6/21.5/32.5秒仍有规划请求（这些请求可返回空，允许自然留白）。页面 http://localhost:8765/tail-replanning/index.html；真机效果需重启正式入口后由用户Enter验证。

### 低风险模型输入压缩（默认compact_v1）

保留全文引用和完整本地payload校验，仅压缩发给模型的视图：quotes列式可用引用表，repeated_quotes保留全文出现次数，frame_options把相同可用帧约束按unit分组；动作编号/最低时长表放在固定System后缀，有利于前缀缓存。全部活跃候选保留、已完成历史仅最近3条、拒绝反馈去重最多4条；过去时间戳和完整units留在本地。注意未知frame_options=[]允许先提待对齐单锚点，已知组choices=[]才是不允许。

本地input.json仍是完整状态，不代表发送体大小；model-input.json和messages.json才是实际紧凑输入，输出quote和本地原精度校验不变。相同9份历史输入离线估算286589→79524（-72.25%）。最终真实复测8请求，usage输入71431/输出632，12条原生离线完成，首动作4.01s，0执行错误；两轮早期说明歧义导致11.6s首动作的结果也保存在token-review/compact/live-trials.json。263项回归通过。模型自然度尚需人工检查，不据此声称全局质量更优。

当前Prompt导出：python tools/gesture/export_prompt.py --variant stream。离线成对统计：python tools/gesture/compare_compact_tokens.py --requests /path/to/planner-requests --output /tmp/compact-review（需已下载的官方V4 tokenizer；不调用API）。桌面成本报告~/Desktop/GuideBot-token-review/compact/report.md，回放http://localhost:8765/compact-input/index.html。
