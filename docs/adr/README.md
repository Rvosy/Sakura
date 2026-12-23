# 当前架构决策

换了形态、声音或模型，用户仍能和同一个角色接着聊。Sakura 把会话、数据和系统资源交给宿主，把生成回复、表现和语音等能力交给可替换的插件。

## 角色与交互

| 当前选择与理由 | 用户能看到的结果 | 主要规格 |
|---|---|---|
| [角色包保存资源，插件解释格式](composable-character-resources.md) | 分享角色能带走人设、形态和声音，接收者自己选择形态和语音引擎 | [角色](../specs/characters.md) |
| [桌宠用稳定锚点定位，系统处理鼠标命中](native-window-surface.md) | 换表情、缩放和显示长回复时角色不漂移，输入框仍可操作 | [窗口与表现](../specs/window-presentation.md) |
| [Core 统一受理，Assistant 负责生成](single-chat-boundary.md) | 桌面、手机和主动搭话共用当前角色的历史。回复先保存，开口时才同步字幕和表情 | [聊天](../specs/conversation.md)、[主动搭话](../specs/screen-awareness.md#主动搭话的体验)、[工具](../specs/tools-mcp.md) |
| [分开管理临时资源和持久记录](media-resource-ownership.md) | 语音失败仍能读文字，释放播放副本后仍能回放。已提交的图片可在历史中查看 | [语音](../specs/voice.md)、[历史图片](../specs/timeline-memory.md#timeline-记录) |
| [设置按用途组织，配置由使用方保存](settings-ownership.md) | 在功能页选声音和模型。测试新连接时保留其他未保存的输入 | [设置](../specs/settings.md)、[模型](../specs/model-services.md) |

## 扩展、恢复与交付

| 当前选择与理由 | 用户能看到的结果 | 主要规格 |
|---|---|---|
| [按依赖选择插件运行模式](process-plugin-isolation.md) | 安装扩展无需改动主程序的 Python 环境，轻量内置功能可以共用进程 | [插件](../specs/plugin-runtime.md) |
| [局部应用，失败后明确重试](explicit-lifecycle.md) | 切换角色复用引擎，旧截图和回复不会串到新会话。后台崩溃后保留草稿，不自动重发请求 | [切换角色](../specs/characters.md#保存应用与局部刷新)、[桌面运行时](../specs/desktop-runtime.md) |
| [由格式拥有者校验](validation-ownership.md) | 缺少某个表现插件时，仍可修改角色名，原有扩展资源随包保留 | [角色](../specs/characters.md)、[插件](../specs/plugin-runtime.md) |
| [程序和用户数据分开更新](data-preserving-updates.md) | 升级主程序保留角色、记录、配置和已安装的可选插件 | [发行与存储](../specs/release-storage.md) |
| [按操作记录步骤，保留原始错误](original-diagnostics.md) | 能查到哪一步失败、原因为何，日志写入失败也不影响聊天 | [诊断](../specs/diagnostics.md) |
| [公开资料与私人管理分开](public-private-services.md) | 管理端不可用时仍能读取已发布的更新资料，草稿不会提前推给用户 | [在线服务](../specs/services.md) |

[模块与源码入口](../development/architecture.md) · [决策改变时](../README.md#决策改变时)
