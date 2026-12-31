"""Recognize an explicit opening instruction, without choosing paths or permissions."""

import re

NAME = r"[a-z0-9][a-z0-9_-]{0,62}"
_FLAGS = re.IGNORECASE | re.ASCII
_QUOTES = {"`": "`", '"': '"', "'": "'", "“": "”", "「": "」", "『": "』"}

# Capture the whole proposed target before validating it. An invalid path or a list
# of names must never turn into a partial match or a projectless request.
_ZH = re.compile(
    r"(?:请|麻烦)?你?(?:帮我|帮忙)?(?:在|到)[ \t]*+"
    r"(?:(?:本机|本地)上?[ \t]*+(?:的[ \t]*+)?)?(?:名为[ \t]*+)?"
    r"(?:(?:项目|仓库)([^\r\n。！？!?]+?)[中里内上]"
    r"|([^\r\n。！？!?]*?)(?:项目|仓库)[ \t]*[中里内上]?)"
)
_EN = re.compile(
    r"(?:please[ \t]+)?(?:(?:work[ \t]+)?in|use)[ \t]++(?:the[ \t]++)?(?:local[ \t]++)?"
    r"([^\r\n!?]*?)[ \t](?:projects?|repos?|repositor(?:y|ies))\b", _FLAGS,
)
_ACTION = re.compile(
    r"(?:请|帮我|帮忙|先|继续|直接|进行|开始|本地|重新|再|为我)*"
    r"(?:(?:以下|如下|下列)(?:工作|任务|改动|需求|操作)|"
    r"开发(?!者|人员|环境)|实现|完成|修复|修正|修改|改进|改造|调整|新增|增加|添加|更新|升级|优化|"
    r"创建|新建|编写|补充|重构|构建|部署|运行|执行|测试|检查|排查|查看|分析|审查|"
    r"定位|解决|验证|处理|支持|集成|配置|同步|删除|设计|编辑|启动|拉取|提交|做|写|跑|查|修|加|改|把|将)"
    r"|(?:(?:and|to|please|then)[ \t]+)*(?:add|implement|develop|build|create|write|"
    r"fix|repair|change|update|modify|improve|refactor|debug|run|test|check|review|"
    r"inspect|analyze|investigate|verify|deploy|work|make|remove|install)\b", _FLAGS,
)
_ROUTE = re.compile(
    r"(?:项目|project|云环境|cloud)[ \t]*[：:]|YOBIRU-|请在[^，。\r\n]*云环境", _FLAGS,
)
_JOIN = re.compile(
    r"(?:和|与|或|及|以及|、|and\b|or\b).{0,100}?(?:项目|仓库|project\b|repo(?:sitory)?\b)", _FLAGS,
)
_NEXT = re.compile(r"(?:并且?|同时|然后|另外|此外|[。；;，,\r\n]|\b(?:and|then)\b)[ \t]*"
                   r"(?:(?:[-*]|\d+[.、)])[ \t]*)?", _FLAGS)


def _location(text: str) -> tuple[str, str] | None:
    match = _ZH.match(text) or _EN.match(text)
    if not match:
        return None
    name = match[match.lastindex].strip().removesuffix("的").rstrip()
    if "云环境" in name:
        return None
    if len(name) >= 2 and _QUOTES.get(name[0]) == name[-1]:
        name = name[1:-1]
    alias = name.lower() if re.fullmatch(NAME, name, _FLAGS) else ""
    return alias, text[match.end():].lstrip(" \t\r\n,，:：")


def local_directive(text: str) -> str | None:
    """Return a lowercase alias, '' for an invalid directive, or None for ordinary text."""
    first = _location(text.lstrip())
    if first is None:
        return None
    name, task = first
    if _ROUTE.match(task):
        return ""
    if not _ACTION.match(task):
        return "" if _JOIN.match(task) else None
    # A later directive can veto an ambiguous request, never select its destination.
    # Bound each probe to a short clause so a long body takes linear time.
    for split in _NEXT.finditer(task):
        start = split.end()
        clause = task[start:start + 192].removeprefix("再")
        if _ROUTE.match(clause):
            return ""
        other = _location(clause)
        if other and other[0] != name and _ACTION.match(other[1]):
            return ""
    return name
