"""Recognize a small set of unambiguous standalone requests before corpus access."""

import re

_GREETING = re.compile(r"(?:你好|您好|嗨|hi|hello|hey)[\s!！.。]*", re.IGNORECASE)
_OFF_TOPIC = re.compile(
    r"(?:请)?(?:给我)?(?:写一首(?:情诗|打油诗|儿歌)|讲个笑话|讲一个笑话|给我讲个笑话)"
    r"|(?:please )?(?:tell me a joke|write a (?:haiku|love poem)|what(?:'s| is) the weather(?: today)?)",
    re.IGNORECASE,
)


def standalone_scope_reply(question):
    text = question.strip().rstrip("。.!！?？").strip()
    if _GREETING.fullmatch(text) or _OFF_TOPIC.fullmatch(text):
        return "我可以根据库中的 SEC 财报回答公司、财年、经营情况和财务指标问题。"
    return None
