"""Extractive Mock proposals and a fail-closed verifier for the two fixture families."""

import re
from dataclasses import dataclass, field

from .retrieval import Hit, Selection, normalize, topic

DENIED = "这条回答的依据当前不可用。请重新核对权限和有效制度。"
CALENDAR_QUESTION = re.compile(
    r"满期日|到期日|到期时间|年限计算|年限怎么算|年限如何算|第[三3]条|"
    r"没有对应日期|没有这一天|对应日期|对应月份|目标月份|该月最后一天|最后一天|月末|月底|"
    r"领用日.{0,16}(?:满期|到期|日期|月份|日历月|哪一天|哪天|几号|怎么算|如何算)"
)


def asks_calendar(question: str) -> bool:
    return bool(CALENDAR_QUESTION.search(normalize(question)))


REFUSALS = {
    "no_evidence": "没有可核实的有效依据，无法回答这个问题。",
    "low_relevance": "没有与问题匹配的有效依据，无法据此作答。",
    "insufficient": "缺少完整的适用条件、例外或操作依据，暂时无法判断。",
    "conflict": "可用资料之间存在冲突，请联系 IT 核对后再判断。",
    "unavailable": "暂时无法核对依据，请稍后再试。",
    "invalid": "回答未通过原文核验，暂时无法提供结论。",
}


@dataclass(frozen=True)
class Claim:
    version_id: str
    generation: int
    chunk_id: str
    start: int
    quote: str = field(repr=False)
    statement: str = field(repr=False)


def paragraph(hit: Hit, quote: str) -> Claim:
    return Claim(hit.vid, hit.generation, hit.chunk_id, hit.text.index(quote), quote, quote)


def propose(selection: Selection, question: str | None = None) -> tuple[Claim, ...]:
    """The local mock can only propose passages. It cannot grant access or write."""
    calendar = selection.topic == "device" and question is not None and asks_calendar(question)
    claims = []
    for hit in sorted(selection.hits, key=lambda h: h.ordinal):
        if not hit.headings:
            continue
        if not re.search("适用范围|换机条件|第[一二三]步", hit.headings[-1]) and not (
            calendar and hit.ordinal == 4 and hit.headings[-1] == "第三条 年限计算"
        ):
            continue
        for part in hit.text.split("\n\n")[1:]:
            if part.strip():
                claims.append(paragraph(hit, part))
    return tuple(claims)


def sections(
    selection: Selection, question: str | None = None
) -> tuple[tuple[Hit, str], ...] | None:
    # Restrict proof to known clause structures. Unknown qualifications fail closed.
    # Extra sections may override the rule even if outside the ranking window.
    if selection.source_size != 4:
        return None
    chunks = {h.ordinal: h for h in selection.hits}
    if (
        not {1, 2, 3, 4} <= chunks.keys()
        or len({(h.vid, h.generation) for h in chunks.values()}) != 1
    ):
        return None
    scope, terms, calendar = (chunks[i] for i in (2, 3, 4))
    if selection.topic == "device":
        if (
            chunks[1].text
            != "# 终端设备管理办法（虚构示例）\n\n以下条款仅用于企知助手离线演示，不代表任何真实单位的制度。"
        ):
            return None
        if not all(
            h.headings and h.headings[-1] == heading
            for h, heading in zip(
                (scope, terms, calendar),
                ("第一条 适用范围", "第二条 换机条件与例外", "第三条 年限计算"),
                strict=True,
            )
        ):
            return None
        applicability = "本办法适用于员工本人领用并在用的办公笔记本电脑。"
        if scope.text != "## 第一条 适用范围\n\n" + applicability:
            return None
        parts = terms.text.split("\n\n")
        if len(parts) != 4 or parts[0] != "## 第二条 换机条件与例外":
            return None
        _, condition, exception, approval = parts
        rule = re.fullmatch(
            r"申请条件：从领用日起满 ([1-9][0-9]{0,2}) 个日历月（([一二三四五六七八九十])年），且设备仍由本人在用。申请人须说明影响工作的性能问题。",
            condition,
        )
        if not rule:
            return None
        months, years = rule.groups()
        if int(months) != 12 * ("一二三四五六七八九十".index(years) + 1):
            return None
        if (
            exception
            != "例外：同一设备已有待审批或已批准的换机申请时，不得重复申请。借用设备不适用本条。"
        ):
            return None
        if approval != f"满{years}年不等于自动获批。申请由 IT 审核，审批通过后另行安排交付。":
            return None
        calendar_body = (
            f"领用日加 {months} 个日历月为满期日。目标月份没有对应日期时取该月最后一天。"
        )
        if calendar.text != f"## 第三条 年限计算\n\n{calendar_body}":
            return None
        required = (
            (scope, applicability),
            (terms, condition),
            (terms, exception),
            (terms, approval),
        )
        if question is not None and asks_calendar(question):
            required += ((calendar, calendar_body),)
        return required
    if selection.topic == "network":
        if (
            chunks[1].text
            != "《内网故障自查》（虚构示例）\n\n本指引仅用于企知助手离线演示，不代表真实企业的网络配置。"
        ):
            return None
        steps = (
            (
                "第一步 确认影响范围",
                "记录首次发现异常的时间，询问同区域同事是否也无法访问内网。\n若已有公共故障通知，以通知中的范围和更新时间为准。",
            ),
            (
                "第二步 核对连接",
                "确认网线已插好或已连接办公 Wi-Fi。记录浏览器提示，例如 Network unavailable。",
            ),
            (
                "第三步 反馈",
                "如问题仍在，请向 IT 说明影响范围、错误提示和已尝试的步骤。不要提供密码或验证码。",
            ),
        )
        for hit, (heading, text) in zip((scope, terms, calendar), steps, strict=True):
            if (
                hit.text != f"【{heading}】\n\n{text}"
                or not hit.headings
                or heading not in hit.headings[-1]
            ):
                return None
        return tuple((chunks[i], text) for i, (_, text) in enumerate(steps, 2))
    return None


def verify(
    selection: Selection,
    draft: tuple[Claim, ...],
    *,
    question: str,
    include_calendar: bool = False,
) -> tuple[str, str]:
    if selection.reason != "ok":
        return selection.reason, REFUSALS[selection.reason]
    # Authentic quotes do not establish relevance to this request.
    if selection.topic not in ("device", "network") or topic(question) != selection.topic:
        return "low_relevance", REFUSALS["low_relevance"]
    # The frozen Bailian payload has four device blocks. New local knowledge
    # answers opt into the third-article calendar clause explicitly.
    required = sections(selection, question if include_calendar else None)
    if required is None:
        return "insufficient", REFUSALS["insufficient"]
    if type(draft) is not tuple or len(required) != len(draft):
        return "invalid", REFUSALS["invalid"]
    for claim, (hit, quote) in zip(draft, required, strict=True):
        if (
            type(claim) is not Claim
            or type(claim.generation) is not int
            or type(claim.start) is not int
            or claim != paragraph(hit, quote)
        ):
            return "invalid", REFUSALS["invalid"]
    return "ok", render(selection.topic, required)


def render(kind: str, required: tuple[tuple[Hit, str], ...]) -> str:
    intro = (
        "**年限只是申请条件之一，不能据此保证换机。** 个人资格还需核实。"
        if kind == "device"
        else "**内网故障自查步骤**"
    )
    return intro + "\n\n" + "\n\n".join(f"{n}. {quote}" for n, (_, quote) in enumerate(required, 1))
