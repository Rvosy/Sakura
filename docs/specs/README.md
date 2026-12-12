# 模块规格

从下表找到模块的职责、输入输出、数据归属和失败行为。查实现看[模块目录](../development/architecture.md#模块目录)，查设计理由看[架构决策](../adr/README.md)。

## 模块入口

| 模块 | 本页回答的问题 | 主要关联模块 |
|---|---|---|
| [桌面运行时](desktop-runtime.md) | 怎样启动和停止 Core，如何通信、恢复和回收进程 | 插件、设置、诊断、发行 |
| [插件运行](plugin-runtime.md) | 怎样安装、加载、提供服务和局部重载 | 所有插件能力、设置、发行 |
| [设置](settings.md) | 谁保存字段，草稿如何提交，变化何时生效 | 模型、插件、角色 |
| [聊天与 Assistant](conversation.md) | 谁受理和取消一轮，如何调用模型工具并提交结果 | 模型、历史、工具、语音、表现 |
| [模型服务](model-services.md) | 连接与密钥怎样管理，模型如何选择和调用 | 设置、Assistant、记忆 |
| [历史与记忆](timeline-memory.md) | 历史事实、动态上下文和长期记忆如何区分与协作 | 聊天、角色、设置、工具 |
| [角色与工坊](characters.md) | 角色、资源、草稿与本机偏好如何保存和分享 | 设置、插件、表现、语音 |
| [窗口与表现](window-presentation.md) | 怎样同步呈现段落，处理透明区域、锚点和平台效果 | 角色、语音、桌面运行时 |
| [语音](voice.md) | 录音识别、合成、播放与历史音频由谁负责 | 角色、聊天、设置、设备 |
| [SakuraTTS](sakuratts.md) | 整合包、运行设备、休眠、预加载与更新提醒如何工作 | TTS Hub、角色、设置、诊断 |
| [屏幕感知](screen-awareness.md) | 手动截图与定时观察怎样进入本轮对话 | 桌面采集、聊天、模型、历史 |
| [工具与 MCP](tools-mcp.md) | 工具如何执行，MCP 连接与消费者如何分工 | Assistant、插件、资源、诊断 |
| [诊断](diagnostics.md) | 日志、原始错误、Trace 与统计如何关联和保留 | 所有操作、在线服务 |
| [发行与存储](release-storage.md) | 更新哪些文件，如何保留已有数据与恢复失败 | 运行时、插件、角色、服务 |
| [在线服务](services.md) | 公开资料、发布草稿、诊断接收和控制台如何协作 | 发行、诊断、官网 |

[插件 SDK](../development/plugin-sdk.md) · [能力接入](../development/plugin-recipes.md) · [角色接口](../development/characters.md) · [决策改变时](../README.md#决策改变时)
