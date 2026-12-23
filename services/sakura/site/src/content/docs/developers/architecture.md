---
title: 技术架构
description: Tauri Shell、Python Core Host 与插件进程的职责。
---

Tauri Shell 管理窗口、系统资源和 Python Core Host 的生命周期。Core 受理对话，管理本地数据和插件调用。轻量内置插件可以在 Core 中运行，内置 MCP 和用户安装的插件各自使用独立进程。

源码入口、模块关系和对话链路见[架构总览](https://github.com/Rvosy/Sakura/blob/main/docs/development/architecture.md)。各模块的职责、流程、数据归属和失败行为见[模块规格 Spec](https://github.com/Rvosy/Sakura/blob/main/docs/specs/README.md)，当前架构选择及理由见[架构决策 ADR](https://github.com/Rvosy/Sakura/blob/main/docs/adr/README.md)。

使用指南和公开接口从[文档总览](https://github.com/Rvosy/Sakura/blob/main/docs/README.md)进入。

开发环境与测试命令统一维护在 [贡献指南](https://github.com/Rvosy/Sakura/blob/main/.github/CONTRIBUTING.md)和 [Harness 指南](https://github.com/Rvosy/Sakura/blob/main/harness/README.md)。
