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


# A no-search reply can state a capability or missing input, never a filing finding.
NO_SEARCH = {
    "unsupported": "本应用可核对已披露的财报事实和受限计算，无法提供实时行情、估值或未来价格预测。",
    "insufficient": "本轮没有检索年报，现有信息不足以核实这项请求。",
    "scope": "当前资料范围内无法确定符合要求的年报，请确认公司、报告财年和版本。",
}
# Compatibility for older planners without a typed reason.
_ABSENCE = re.compile(
    r"(?:未|不|没有|并未)(?:明确|单独|公开|直接|予以)?(?:披露|列示|给出|提供|提及|包含|找到|含有|列出|涉及|记载)|"
    r"(?:年报|财报|报告|文件|表格|公司)(?:中|里|内|并|仅|没有|缺少|不存在)|"
    r"\b(?:filing|report|company)\b.{0,40}\b(?:is|has|does|lacks?|no|doesn't|didn't|did)\b|"
    r"\bnot (?:separately )?(?:disclos\w*|report\w*|provid\w*|includ\w*|contain\w*|mention\w*)",
    re.IGNORECASE,
)


def unsearched_limits(limitations):
    """Keep capability or scope reasons. Rephrase unverified absence as a knowledge limit."""
    kept = []
    removed = 0
    for item in limitations:
        for sentence in re.split(r"(?<=[。！？；])|(?<=[.!?])\s+", item):
            sentence = sentence.strip()
            if not sentence:
                continue
            capability = re.match(
                r"(?:本(?:系统|应用|服务)|我(?:们)?|the (?:application|service)|we)\s*(?:不提供|不支持|无法提供|"
                r"does not provide|do not provide)|(?:用户|您|你)(?:尚)?(?:未提供|没有提供)", sentence, re.IGNORECASE,
            )
            if _ABSENCE.search(sentence, capability.end() if capability else 0):
                removed += 1
            else:
                kept.append(sentence)
    if not removed:
        return limitations, 0
    if not kept:
        kept.append(NO_SEARCH["insufficient"])
    return list(dict.fromkeys(kept)), removed
