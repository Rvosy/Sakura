# Sakura 文档

Sakura 让你把喜欢的角色带到桌面。先[导入角色、接通模型](guide/setup.md)，就可以用文字聊天。角色如何看屏幕、说话、记住对话或调用工具，取决于启用的插件和配置。

## 了解系统与模块

| 入口 | 内容 |
|---|---|
| [架构决策 ADR](adr/README.md) | 为什么这样设计，用户应当看到什么效果 |
| [模块规格 Spec](specs/README.md) | 各模块在正常、失败、取消和切换时应有的行为 |
| [架构与模块关系](development/architecture.md) | 一轮对话如何经过各模块，数据归谁，源码在哪里 |

## 使用指南

| 文档 | 内容 |
|---|---|
| [安装与首次配置](guide/setup.md) | 各平台安装、源码启动、首次使用与更新 |
| [模型服务](guide/models.md) | 连接、模型选择、密钥与请求故障 |
| [聊天与语音](guide/chat.md) | 截图、主动搭话、历史、上下文和语音 |
| [角色与外观](guide/characters.md) | 导入、工坊、布局与桌面交互 |
| [插件与资源](guide/plugins.md) | 安装、更新、设置、资源与联网工具 |
| [数据管理](guide/data.md) | 数据目录、备份、导入导出与清理 |
| [故障排查](guide/diagnostics.md) | 按操作步骤定位失败与读取日志 |
| [隐私政策](guide/privacy.md) | 模型与插件的数据流向、统计开关与保存期限 |
| [Code signing policy](guide/code-signing.md) | 签名状态、维护职责与发行范围 |

## 开发接口与维护

| 文档 | 内容 |
|---|---|
| [贡献指南](../.github/CONTRIBUTING.md) | 开发环境、目录与提交 |
| [界面设计规范](development/ui-design.md) | 设置页与角色工坊的视觉约定，以及聊天记录和日志的设计边界 |
| [Plugin API v4](development/plugin-sdk.md) | 清单、通用接口、设置贡献与最小插件 |
| [插件能力接入](development/plugin-recipes.md) | 模型、Assistant、语音、MCP 等公共服务接口 |
| [角色与表现接口](development/characters.md) | 资源格式、渲染与工坊编辑器接入 |
| [发行操作](development/release.md) | 构建、更新签名、发布正文与镜像 |
| [在线服务运维](development/services.md) | 服务构建、部署模板、备份与诊断导出 |
| [诊断接入](development/diagnostics.md) | 日志入口和错误传递示例 |
| [测试入口](../harness/README.md) | 选择并执行相关验证 |

## 决策改变时

先确认原来想保住的体验。规格与源码不一致时，沿相关提交查到后续修复，再从实际入口和回归测试核对。比如合成可以提前，字幕仍要等角色开口。只看合成调度，很容易漏掉[展示时序](specs/window-presentation.md#一条回复的展示流程)。

- 只换实现时，更新受影响的源码入口和接口示例。普通修复保留原有要求，用回归测试验证。
- 确认行为改变时，改写所属 Spec 中的场景和预期结果，同步相关使用说明与官网摘要。
- 跨模块取舍改变时，更新对应 ADR 的理由和代价。只有独立的新决策才另开一篇。

旧方案留在 Git，已发布版本见 [Releases](https://github.com/Rvosy/Sakura/releases)。[当前发行说明](CHANGELOG.md) · [协作约定](../AGENTS.md) · [项目主页](../README.md)
