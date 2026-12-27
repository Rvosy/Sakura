import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenAwarenessSettings:
    enabled: bool = True
    check_interval_minutes: int = 20
    cooldown_minutes: int = 10
    screen_context_batch_limit: int = 6
    screen_context_resolution: str = "fullscreen"
    away_minutes: int = 5

    def normalized(self):
        return self

    def allows_screen_context(self):
        return self.enabled

    def values(self):
        return {"enabled": self.enabled, "checkIntervalMinutes": self.check_interval_minutes,
                "cooldownMinutes": self.cooldown_minutes, "batchLimit": self.screen_context_batch_limit,
                "resolution": self.screen_context_resolution, "awayMinutes": self.away_minutes}

    @classmethod
    def parse(cls, values):
        defaults = cls().values()
        settings = {key: values.get(key, value) for key, value in defaults.items()}
        if type(settings["enabled"]) is not bool:
            raise ValueError("SCREEN_AWARENESS_SETTINGS_INVALID")
        for key, maximum in (("checkIntervalMinutes", 120), ("cooldownMinutes", 120), ("batchLimit", 20)):
            if type(settings[key]) is not int or not 1 <= settings[key] <= maximum:
                raise ValueError("SCREEN_AWARENESS_SETTINGS_INVALID")
        if type(settings["awayMinutes"]) is not int or not 0 <= settings["awayMinutes"] <= 120:
            raise ValueError("SCREEN_AWARENESS_SETTINGS_INVALID")
        if settings["resolution"] not in {"fullscreen", "720p", "1080p", "2160p"}:
            raise ValueError("SCREEN_AWARENESS_SETTINGS_INVALID")
        return cls(settings["enabled"], settings["checkIntervalMinutes"], settings["cooldownMinutes"],
                   settings["batchLimit"], settings["resolution"], settings["awayMinutes"])


def settings_descriptor():
    descriptor = {"sectionId": "screen_awareness", "title": "主动屏幕感知", "order": 50, "presentation": {"component": "form", "alignedUnits": True, "inlineDescriptions": True},
            "fields": [
                {"key": "enabled", "label": "启用主动屏幕感知", "type": "boolean", "default": True,
                 "description": "定时截屏，让角色结合屏幕内容主动搭话。"},
                {"key": "cooldownMinutes", "label": "搭话间隔", "unit": "分钟", "type": "integer", "default": 10, "minimum": 1, "maximum": 120,
                 "description": "从首张截图开始计时，等待结束后发起主动对话。",
                 "enabledWhen": {"field": "enabled", "equals": "true"}},
                {"key": "checkIntervalMinutes", "label": "截图间隔", "unit": "分钟", "type": "integer", "default": 20, "minimum": 1, "maximum": 120,
                 "description": "空闲时候的截图等待时间，也是两次截图的最短间隔。",
                 "enabledWhen": {"field": "enabled", "equals": "true"}},
                {"key": "batchLimit", "label": "截图上限", "unit": "张", "type": "integer", "default": 6, "minimum": 1, "maximum": 20,
                 "description": "角色单次查看的截图数量上限。超出时保留最新截图，无需攒满。",
                 "enabledWhen": {"field": "enabled", "equals": "true"}},
                {"key": "resolution", "label": "截图分辨率", "tooltip": "发送前按比例缩小，不放大截图", "type": "select", "default": "fullscreen",
                 "enabledWhen": {"field": "enabled", "equals": "true"},
                 "options": [{"value": value, "label": label} for value, label in
                             (("fullscreen", "全屏分辨率"), ("720p", "720p"), ("1080p", "1080p"), ("2160p", "2160p"))]},
            ]}

    if sys.platform == "win32":
        descriptor["fields"].append({
            "key": "awayMinutes", "label": "离开暂停", "unit": "分钟", "type": "integer",
            "default": 5, "minimum": 0, "maximum": 120,
            "description": "连续无键鼠输入达到此时长后暂停截图和搭话，恢复输入后重新计时。设为 0 关闭。",
            "enabledWhen": {"field": "enabled", "equals": "true"},
        })
    return descriptor
