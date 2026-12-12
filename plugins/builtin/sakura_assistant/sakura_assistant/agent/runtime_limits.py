"""Agent 运行时限制常量和类型。

将 MAX_* 常量从 runtime.py 中提取出来，
让这些限制值可以被独立测试和引用。
"""

from __future__ import annotations

from collections.abc import Callable

from sakura_assistant.agent.actions import AgentProgress

from sakura_assistant_contract import (
    RuntimeLoopSettings, normalize_runtime_loop_settings,
    MAX_AGENT_STEPS_PER_TURN, MAX_TOOL_CALLS_PER_STEP, MAX_TOOL_CALLS_PER_TURN,
    MIN_AGENT_STEPS_PER_TURN, MAX_CONFIGURABLE_AGENT_STEPS_PER_TURN,
    MIN_TOOL_CALLS_PER_STEP, MAX_CONFIGURABLE_TOOL_CALLS_PER_STEP,
    MIN_TOOL_CALLS_PER_TURN, MAX_CONFIGURABLE_TOOL_CALLS_PER_TURN,
)

# 工具结果截断字符数
MAX_TOOL_RESULT_CHARS = 6000

# 进度回调类型
ProgressCallback = Callable[[AgentProgress], None]
