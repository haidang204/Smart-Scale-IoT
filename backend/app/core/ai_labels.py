import re


# Class names supplied by the active YOLO11n NCNN model, in model order.
AI_LABELS = (
    "banana", "carrot", "chilli", "cucumber", "mango", "tomato",
)
AI_LABEL_SET = frozenset(AI_LABELS)


def normalize_ai_label(value: str) -> str:
    return re.sub(r"\s+", "_", value.strip().lower())
