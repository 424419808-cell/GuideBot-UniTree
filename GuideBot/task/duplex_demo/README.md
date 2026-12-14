# Task 4 小波语音路演 · P0

在仓库根目录执行。

```bash
conda activate GuideBot
python -m GuideBot.task.duplex_demo.task --check
python -m GuideBot.task.duplex_demo.task --diagnose-audio
```

按 Enter 启动，按 Ctrl+C 停止。同一终端可观察建连、播放和收听事件。日志和可选音轨保存在 `recordings/task4/`。开场使用固定中文文稿，由 Qwen 生成语音。开场或回答排空后，小波提示正在收听，此时直接提问即可。

入口从本目录读取 `config.json`、`prompt.md` 和 `narration.txt`，从现有 Qwen 凭据文件获取密钥。M260C 采集 16 kHz PCM，经 DPDFNet 和 AGC 后在收听阶段上传。Qwen Smart Turn V2 判停并自动回答，24 kHz 云端输出由 StreamingSpeaker 转换后送至 G1 扬声器。正常问答复用 WebSocket，连接中断时沿用 M260C 会话重连逻辑。回答生成与播放期间暂停上传，采集线程持续运行。

## 本轮验证

| 环节 | 方式与结果 |
| --- | --- |
| 启动 | 本地配置和 DPDFNet 模型路径检查通过。标准输入关闭时在 Enter 提示退出。 |
| 云端 | 真实 Qwen WebSocket 初始化收到 session.updated，确认 server_vad。此项使用文本配置，未发送音频。 |
| 问答 | 模拟开场和两轮问题复用同一连接，检查了首帧上传、过滤不匹配响应和播放完成后恢复收听。 |
| 回归 | 43 项专项测试通过。GuideBot 环境全量运行 931 项，3 项失败、7 项错误，涉及旧 tour 入口、Python 版本和题库相关测试。系统 Python 3.8 比赛资源预检、Task 4 编译检查及 git diff --check 通过。当前 GuideBot Conda 环境为 Python 3.10。 |
| 待真机验收 | 按 Enter 后在 G1 上检查开场报出“小波”、M260C 与扬声器的连续问答至少 10 轮、无唤醒词、正常问答期间连接保持，以及 Ctrl+C 后设备释放。 |
| 后续阶段 | 按任务要求，P0 真机通过后进入 P1，再依次验收 P2 和 P3。 |

代码审计见 [AUDIT.md](AUDIT.md)。

## 双词打断

开场和每轮回答播放期间，M260C 持续采音。StreamingSpeaker 提供扬声器参考，LocalVQE 处理回声，SeACo 在本机从处理后的声音中匹配完整短语“小波小波”。播报期间暂停向 Qwen 上传麦克风音频。匹配成功后，清掉本地待播音频并取消仍在生成的 Qwen 回复，然后用同一连接收听下一问。自然播完也会恢复收听，收听时直接提问即可。

真机复测保留 `--diagnose-audio`。在开场和回答期间先说单次“小波”或普通句子，再连续说“小波小波”。前两种输入应继续播报，双词应触发终端提示和停播。等终端提示正在收听后提问，再对下一轮回答重复。日志用 `demo.interrupted` 和 `client.playback.stopped` 核对触发及 SDK 停播，`wake-input` 音轨记录本地识别输入。

收听问题时启用 DPDFNet 降噪 → AGC2 自动增益 → 16 kHz PCM 上传。播报期间使用 AEC 后的声音进行双词识别。开启音频诊断后分别记录降噪后、AGC 后和实际上传音轨。
