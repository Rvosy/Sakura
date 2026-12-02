from __future__ import annotations

from sakura_assistant_contract import ScreenObservation


SCREEN_OBSERVATION_IMAGE_DETAIL = "high"


def build_screen_observation_user_message(
    text: str,
    observation: ScreenObservation,
) -> dict[str, object]:
    """构造 OpenAI 兼容的多模态用户消息。"""
    prompt_text = (
        f"{text.strip()}\n\n"
        f"当前屏幕截图信息：{observation.width}x{observation.height}，"
        f"捕获时间 {observation.captured_at}，屏幕 {observation.screen_name}。"
    ).strip()
    return {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": prompt_text,
            },
            {
                "type": "image_url",
                "image_url": {
                    "url": observation.data_url,
                    "detail": SCREEN_OBSERVATION_IMAGE_DETAIL,
                },
            },
        ],
    }


def build_screen_observation_batch_user_message(
    text: str,
    observations: tuple[ScreenObservation, ...],
) -> dict[str, object]:
    """构造按捕获时间排序的主动截图多模态消息。"""
    if not observations:
        raise ValueError("screen observation batch must not be empty")
    content: list[dict[str, object]] = [{"type": "text", "text": text.strip()}]
    for observation in observations:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": observation.data_url, "detail": SCREEN_OBSERVATION_IMAGE_DETAIL},
            }
        )
    return {"role": "user", "content": content}


def build_manual_screen_observation_batch_user_message(
    text: str,
    observations: tuple[ScreenObservation, ...],
) -> dict[str, object]:
    """构造按用户添加顺序排列的手动截图多模态消息。"""
    if not observations:
        raise ValueError("manual screen observation batch must not be empty")
    details = "\n".join(
        f"截图 {index}：{observation.width}x{observation.height}，"
        f"捕获时间 {observation.captured_at}，屏幕 {observation.screen_name}。"
        for index, observation in enumerate(observations, start=1)
    )
    prompt_text = f"{text.strip()}\n\n以下手动框选截图按添加顺序排列：\n{details}".strip()
    content: list[dict[str, object]] = [{"type": "text", "text": prompt_text}]
    content.extend(
        {
            "type": "image_url",
            "image_url": {"url": observation.data_url, "detail": SCREEN_OBSERVATION_IMAGE_DETAIL},
        }
        for observation in observations
    )
    return {"role": "user", "content": content}
