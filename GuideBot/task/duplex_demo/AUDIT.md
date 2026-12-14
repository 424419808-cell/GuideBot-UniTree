# Task 4 开发前审计

审计基线为本地 main 的 `adab25cacaaec740c58bee784b9b5cb3bff1056f`。

| 代码位置 | 调用关系及现状 | Task 4 实施建议 |
| --- | --- | --- |
| [m260c.py](../../conversation/m260c.py#L274) `M260CSession._capture`、`_process_capture_packet` | 串口 16 kHz 音频进入 CaptureWorker，经 mix_microphones、Frontend.process 后入 input_queue。采集和处理前后比较 frontend snapshot 及 speaker processing_token。 | 复用采集和队列，上传前再校验帧。 |
| [m260c.py](../../conversation/m260c.py#L728) `M260CSession._turns` | 普通听说转换把前端设为 off，只有 listen 且未等待回答时才 append。reply/drain 处理回答及播放尾部，导览可使用 tour_playback 唤醒打断。串口线程与云端上传是两层。 | P0 独立控制半双工，后续把上传与播放状态解耦。 |
| [frontend.py](../../conversation/processing/frontend.py#L23) `Frontend` | tour 为真才创建 PlaybackEcho。listen 执行可选 DPDFNet 和 AGC，tour_playback 执行 AEC。Frontend.close 关闭回声引擎。 | P1 增加默认关闭的独立创建选项及 duplex 模式。 |
| [reference.py](../../conversation/processing/reference.py#L12) `PlaybackEcho`；[m260c.py](../../conversation/m260c.py#L232) `_speaker_reference`、`_playback_event` | 成功送帧接入参考，但由 `_is_narration_audio` 过滤，基类以 idle_after_reply 为条件。Qwen 继承这一路径。PlaybackEcho 按流维护参考，停止时裁剪时间线。 | P1 接入所有 Demo 播放，覆盖自然排空与显式停止，防止流之间继承参考。 |
| [playback.py](../../conversation/playback.py#L206) `StreamingSpeaker.interrupt`、`cancel`、`_run` | interrupt 清队列并推进 generation，cancel 按响应删除且在队首时推进 generation。工作线程看到 generation 变化后调用 PlayStop。playback.stopped 记录 RPC 返回时间，drained_estimated 依据本地时钟。 | P2 用响应 ID 阻止迟到包复活，分别记录停止请求、RPC 和实测声学停止。 |
| [protocol.py](../../conversation/providers/qwen/protocol.py#L135) `QwenDialogue.initialize`、`send`、`recv` | session.update 确认 server_vad 或 smart_turn_v2。自动模式使用 append，手动模式才显式 commit。response.cancel 由 response_active 控制。committed 记录输入 item_id，created 将其关联到 response_id，音频按 response_id 输出，缺失时回退当前 ID。 | P0 使用 server_vad；P2 用响应 ID 和本地代次守卫取消及播放，保留当前输入缓冲。 |
| [session.py](../../conversation/providers/qwen/session.py#L323) `QwenM260CSession._connected_dialog`、[m260c.py](../../conversation/m260c.py#L432) `stop` | Qwen 上下文管理 WebSocket 初始化与关闭。M260C 停止时取消传输并等待采集，再关闭播放、诊断和前端。 | 复用建连和资源回收，独立会话避免进入声纹和比赛业务。 |
| [main.py](../../../main.py)、[launcher.py](../../../runtime/app/launcher.py#L27)、[runtime.py](../runtime.py#L420) | 主入口将比赛参数限定为 Task 1–3。CompetitionSession 编排任务、导航与语音运行，TaskConversation 负责会话启停。 | Task 4 使用独立 Python 模块入口。 |
