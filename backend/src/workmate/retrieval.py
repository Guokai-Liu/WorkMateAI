"""Offline, permission-first retrieval. No service calls or transferable search tokens."""

import json
import math
import re
import struct
import unicodedata
from dataclasses import dataclass, field

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from . import index_state, indexing
from .db import transaction
from .store import Problem, sql

TOP_K = 3
BUDGET = 6000
# Routing is intentionally broader than the two matters our fixtures can prove.
COMPUTER = r"笔记本电脑|笔记本|办公本|电脑|计算机|终端设备|laptop|computer"
SERVICE = r"内网|办公网|wifi|intranet"
POLICY = re.compile(
    r"制度|政策|规定|办法|规章|规程|员工手册|公司|单位|企业|知识库|policy|regulation|"
    r"报销|reimburse|采购|补贴|福利|考勤|加班|出差|入职|离职|转正|试用期|试岗期|劳动合同|劳动关系|劳动法|"
    r"年假|调休|休假|请假|病假|事假|婚假|产假|丧假|育儿假|假期|薪酬|社保|公积金|"
    r"报废|报损|报修|挂失|资产|借用|领用|配发|审批|申请条件|重复申请|年限|"
    r"换机|换新|换台|申请换|换一台|换个新|换领|换本|更换条件|办公设备|台式机|"
    r"无法上网|断网|上不了网"
)


def normalize(text: str) -> str:
    return re.sub(
        r"[\s\W_\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text).casefold()
    )


def requires_evidence(text: str) -> bool:
    value = normalize(text)
    # A supported matter always uses the local evidence channel, even when its
    # wording contains no generic word such as 制度 or 换机.
    if topic(text) in ("device", "network"):
        return True
    # Personal model recall and ordinary named-device chat stay free. Policy wins.
    if POLICY.search(value) or re.search(SERVICE, value):
        return True
    if re.search("办公.*无线网", value):
        return True
    # Route combinations, not isolated words like 试用 (software trials).
    if re.search("结婚|婚嫁|婚礼|生育|生产|生孩子|生小孩|分娩|生娃|生宝宝", value) and re.search(
        "休|放假|天假|假期", value
    ):
        return True
    if re.search("试用|试岗", value) and re.search(
        "员工|职员|职工|新人|新招|入司|受聘|劳动者|用人|雇员", value
    ):
        return True
    if "网络" in value and (
        topic(value) == "network" or re.search("办公|故障|不通|异常|连接|权限|密码", value)
    ):
        return True
    if "换" in value and re.search("年|个月", value):
        return True
    if re.search(COMPUTER, re.sub(rf"(?:{COMPUTER})(?:的|是)?(?:什么|哪个)?型号", "", value)):
        return True
    return bool(
        re.search(r"设备|新机|办公本|电脑|笔记本|机器|台式|终端", value)
        and re.search(
            r"换|更替|更新|处置|退役|淘汰|移交|交接|交给|交到|返还|回收|上交|归还|交还|退还|遗失|丢|借|申领|申请|赔偿|买断|报备|登记|满|用了|资格|多久",
            value,
        )
    )


def channel(text: str, hint: str | None) -> str:
    return "knowledge" if hint == "knowledge" or requires_evidence(text) else "chat"


# A match must consume the whole normalized question. An unknown subject, modifier
# or additional request invalidates the proposal, even alongside a known action.
_COMMON = (
    r"请问|请教|请|你好|咨询下|我想知道|我想|想要|想|告诉我|了解|咨询|一下|我们|我|本人|员工|公司|单位|企业|"
    r"办公|使用|现在|这个|这台|如何|怎么|怎样|什么|哪些|可以|能否|是否|和|以及|及|"
    r"是不是|有没有|需要|需|应该|必须|一定|肯定|直接|就|要|能|可|该|才|还是|是|的|了|"
    r"后|时|在|有|吗|么|呢|啊"
)
# Device proof is ordered: duration qualifies service *before* replacement.
# Borrowing can describe the existing asset, never a new action to authorize.
_ASSET = rf"(?:办公)?(?:{COMPUTER}|设备)"
_SUBJECT = rf"(?:同一台?|这台|本人在用的|领用的?|在用的?)?{_ASSET}"
_BORROWED = rf"(?:借来的?|借的|借用的?){_ASSET}"
_AGE = (
    r"(?:已经|已)?(?:使用|领用|用)?(?:了|满|达到)?"
    r"(?:多久|几年|多少年|几个月|多少个月|[0-9一二两三四五六七八九十百]+(?:年|个?(?:日历)?月))"
)
_CAN = r"(?:就|才|还)?(?:一定|肯定)?(?:能不能|能否|能|可以|可否|可|是否可以|是否能)"
_CHANGE = r"(?:直接)?(?:(?:再|重复|再次)?申请)?(?:换机|更换|替换|换新|换领|换)"
_REPLACEMENT = rf"(?:(?:{_SUBJECT}的?)?(?:申请)?换机|(?:申请)?(?:更换|换|替换){_ASSET}|{_SUBJECT}(?:更换|换新))"
_TERMS = (
    r"(?:的|申请)?(?:有|要|需要|需)?(?:满足|符合)?(?:哪些|什么)?"
    r"(?:条件|资格|标准|要求|限制|例外|规定|政策|规则|年限|门槛|适用范围|注意事项)"
    r"(?:是什么|有哪些|是多少|是多久|是几年)?"
)
_REVIEW = r"(?:申请)?(?:由|找|归)?(?:谁|it)(?:来|负责)?(?:审核|批准|审批)"
_DEVICE_QUESTIONS = (
    rf"{_REPLACEMENT}(?:{_TERMS}|{_REVIEW}|(?:能否|是否|会)自动获批)",
    rf"(?:{_SUBJECT}(?:{_AGE})?|{_BORROWED})(?:是不是)?{_CAN}{_CHANGE}",
    rf"{_SUBJECT}{_AGE}(?:后)?(?:就)?{_CHANGE}",
    rf"{_CAN}(?:申请)?(?:更换|换|替换){_ASSET}",
    rf"{_CAN}(?:申请)?换机",
    rf"(?:{_BORROWED}|{_SUBJECT}){_CAN}(?:重复|再|再次)申请(?:一台)?",
    rf"{_BORROWED}还(?:能|可以)申请一台",
)
_DEVICE_QUESTION = re.compile(
    r"(?:你好)?(?:请问|请教|咨询下|我想知道|想问一下)?(?:我们|我|本人|员工)?(?:公司|单位|企业)?的?"
    + "(?:"
    + "|".join(_DEVICE_QUESTIONS)
    + r")(?:吗|呢|么|啊)?"
)
_NETWORK_WORD = re.compile(
    rf"(?P<outage>断网|无法上网|上不了网)|(?P<network>{SERVICE}|网络)|"
    r"(?P<trouble>故障|连不上|连接不上|连接失败|不通|无法连接|无法访问|访问不了|"
    r"打不开|上不去|连接异常|异常|断了|自查|排查|诊断)|"
    rf"{COMPUTER}|办|处理|解决|步骤|方法|检查|自己|先|突然|出现|碰到|遇到|问题|{_COMMON}"
)


def concepts(pattern: re.Pattern[str], value: str) -> set[str]:
    found = set()
    pos = 0
    while pos < len(value):
        match = pattern.match(value, pos)
        if not match:
            return set()
        if match.lastgroup:
            found.add(match.lastgroup)
        pos = match.end()
    return found


# These fallbacks widen only to categories the two fictional documents actually
# contain. Compound questions, unknown asks and unrelated policy topics stay out.
_DEVICE_FALLBACK = re.compile(
    r"终端设备管理办法|第[一二三四1234]条|适用范围|适用于.{0,12}设备|"
    r"满期日|到期日|到期时间|年限计算|年限怎么算|年限如何算|第[三3]条|日历月|"
    r"性能问题|影响工作|说明.{0,8}问题|"
    r"对应月份|对应日期|没有这一天|没有对应日期|该月最后一天|最后一天|月末|月底|"
    r"换机.{0,12}(?:条件|要求|资格|例外|标准|规定|规则|政策|年限|期限|满期日|适用范围)|"
    r"(?:审批|审核).{0,12}(?:谁|由谁|自动获批|自动批准|当场|交付|还要|是否|通过.{0,8}交付)|"
    r"还要.{0,4}审核|自动获批|自动批准|当场交付|重复申请|"
    r"(?:需要|是否需要|要不要|是否要|会|还要|还|也|要).{0,4}(?:审核|审批)|"
    r"(?:审核|审批)(?:吗|呢)|(?:审核|审批)通过|审批后|批准后|获批|"
    r"(?:适用|适用对象).{0,8}(?:范围|设备|对象)"
)
_NETWORK_FALLBACK = re.compile(
    r"公共通知|通知.{0,8}为准|以什么为准|影响范围|更新时间|浏览器报错|验证码|反馈|"
    r"自查|排查|诊断|步骤|第[一二三四1234]步|第一步|第二步|第三步|英文提示|核对连接|网线|"
    r"(?:怎么|如何|怎样).{0,8}(?:排查|自查|检查|处理|解决|记录|反馈|连接|核对)"
)
_DEVICE_NEGATIVE = re.compile(
    r"借用|工作日|买断|报废|赔偿|报销|病假|年假|婚假|产假|陪产假|试用期|转正|离职|"
    r"丢失|遗失|挂失|电池|内存|屏幕|硬盘|迁移|归谁|归属|原因|密码|网址|链接|账号|设置|登录"
)
_NETWORK_NEGATIVE = re.compile(
    r"原因|谁负责|由谁负责|密码|网址|链接|账号|设置|登录|工作日|多久|多长时间|借用"
)

# A fallback may only consume words that belong to the two fictional documents
# or to ordinary question grammar. Unknown or other-policy content is left over
# and therefore cannot become a device/network query by mentioning a generic
# article number or 适用范围.
_DEVICE_SUBJECT = re.compile(
    rf"(?:{COMPUTER}|换机|换新|设备更换|更换电脑|设备|满期日|"
    r"领用日.{0,20}(?:满期|到期|对应月份|没有这一天|对应日期|最后一天|日历月))"
)
_DEVICE_WORDS = """
请问 请教 请 你好 咨询下 咨询 帮我 帮忙 帮 我想知道 我想了解 我想 想要 想 告诉我 了解 一下 我们 我 本人 员工 公司 单位 企业
现在 目前 这个 这台 这些 那种 哪种 什么 哪些 哪个 哪一天 哪天 几号 几月几日 多少 几 个 如何 怎么 怎样 怎么算 如何算 是否 是不是 能否 可否 能不能 可以 可 能 需不需要 需要 需 要不要 要 必须 应该 该 还 还要 再 也 都 就 才 还是 或者 以及 和 及 与 或
吗 呢 么 啊 的 了 得 地 中 里 内 外 之前 之后 以前 以后 时 时候 如果 假如 假设 若 当 从 自 到 至 起 止 以内 以上 以下 超过 不足 已经 已 待 正在
多久 多长时间 几天 什么时候 何时 最晚 最早 最迟 最多 最少 大约 大概 具体 通常 一般 全部 所有 每 各 该 这 那 本 其 该办法 本办法
规定 制度 办法 政策 规则 条款 条文 内容 要求 条件 资格 标准 范围 适用范围 适用 适用于 例外 情况
说明 提供 提交 填写 核对 查询 查 查看 申请 申请人 审核 审批 批准 获批 通过 自动 当场 交付 安排 负责 谁 由谁 找谁 部门 it
换机 换新 换一台 换个新 换领 换本 换电脑 更换电脑 更换 换
终端设备管理办法 终端设备 设备 办公电脑 办公本 办公笔记本电脑 办公笔记本 笔记本电脑 笔记本 电脑 计算机 laptop computer
领用日 领用日期 领用 发放日 起算日 起算 满期日 满期 年限 期限 日历月 月份 目标月份 对应月份 对应日期 没有这一天 没有对应日期 没有 无 这一天 最后一天 月末 月底 该月 日期 当月 次月 增加 加 算 计算 满 按 按照 依据 根据 个月
性能问题 性能 影响工作 影响 工作 问题 重复申请 重复 借来的 借用的 借用 管理 使用 用了 用 开始 结束 终止 期间 为止
符合 满足 具备 注意 优先级 先后 顺序 怎么样 怎么办 如何处理 处理 解决 意思 含义 机型 型号 种类 对象
到 到期 到期日 到期时间 年限计算 年限怎么算 年限如何算
"""


_NETWORK_WORDS = """
内网 办公网 网络 wifi intranet 无线网 网线 电脑 笔记本 计算机 终端 手机
无法上网 上不了网 断网 上网 连不上 连接不上 连接失败 无法连接 无法访问 访问不了 打不开 上不去 连接异常 异常 断了 不通
故障 问题 自查 排查 诊断 检查 步骤 方法 自己 先 突然 出现 碰到 遇到 办 处理 解决
公共通知 故障通知 通知 更新 时间 更新时间 范围 影响范围 影响 公共 以什么为准 为准 以 应该 已有 已经 已 首次 发现 询问 同区域 同事 同事 也 是否 访问
浏览器 浏览器报错 浏览器提示 报错 错误提示 错误 提示 英文提示 英文 列举 第一步 第二步 第三步 反馈 验证码 提供 不要 尝试 已尝试 向 it 说明 核对 连接 已插好 插好 已连接 确认 记录 受影响 区域 开始 结束
怎么办 怎么样 谁 问 要 做 到 时 时候 后 前 之前 之后 如果 若 当 从 到 至 起 止 中 里 内 外 请 每 各 该 这 那 本 其
说 对吗 对不对 内容 给 或 网络不可用 networkunavailable network 显示 必须 需要 需 能 可 可以 会 有 没有 无 怎么 如何 怎样 哪些 哪个 哪里 是 的 了 吗 呢 么 啊
回答 告诉 一下 帮忙 帮我 查 查询 查看 看 找 看 该 要 应该 时间 当时 当前 现在 现在 多久
"""


def _token_pattern(words: str, extras: list[str]) -> re.Pattern[str]:
    common = [token for token in _COMMON.split("|") if token]
    literals = set(words.split()) | set(common)
    literal = [re.escape(token) for token in sorted(literals, key=len, reverse=True)]
    return re.compile("|".join(literal + extras))


_DEVICE_TOKEN = _token_pattern(
    _DEVICE_WORDS,
    [
        r"第[0-9一二三四五六七八九十]+(?:条|款|项|章|节)",
        r"(?:[0-9]+|[一二两三四五六七八九十百几]+)(?:个)?(?:日历)?(?:月|年)",
    ],
)
_NETWORK_TOKEN = _token_pattern(
    _NETWORK_WORDS,
    [r"第[0-9一二三四五六七八九十]+(?:条|步|款|项|章|节)"],
)


def _covered(value: str, pattern: re.Pattern[str]) -> bool:
    position = 0
    while position < len(value):
        match = pattern.match(value, position)
        if not match:
            return False
        position = match.end()
    return True


def _fallback_topic(value: str) -> str:
    device_claim = (
        bool(_DEVICE_FALLBACK.search(value))
        and bool(_DEVICE_SUBJECT.search(value))
        and not _DEVICE_NEGATIVE.search(value)
    )
    device = device_claim and _covered(value, _DEVICE_TOKEN)
    network = (
        bool(_NETWORK_FALLBACK.search(value))
        and not _NETWORK_NEGATIVE.search(value)
        and _covered(value, _NETWORK_TOKEN)
    )
    if device_claim and network:
        return "unsupported"
    if device:
        return "device"
    if network and re.search(SERVICE, value):
        return "network"
    return "unsupported"


def topic(text: str) -> str:
    value = normalize(text)
    if _DEVICE_QUESTION.fullmatch(value):
        return "device"
    network = concepts(_NETWORK_WORD, value)
    if (
        ("outage" in network or {"network", "trouble"} <= network)
        and not _NETWORK_NEGATIVE.search(value)
        and _covered(value, _NETWORK_TOKEN)
    ):
        return "network"
    return _fallback_topic(value)


@dataclass(frozen=True)
class Hit:
    vid: str
    generation: int
    chunk_id: str
    ordinal: int
    text: str = field(repr=False)
    headings: tuple[str, ...] = field(repr=False)
    score: float
    neighbor: bool = False


@dataclass(frozen=True)
class Selection:
    reason: str
    topic: str
    hits: tuple[Hit, ...] = ()
    source_size: int = 0


def allowed(db: Connection, owner: str) -> list[dict]:
    now = index_state.utc_now()
    return [
        dict(r)
        for r in sql(
            db,
            """SELECT v.id,p.generation,g.manifest,v.raw_sha256
      FROM read_scope s JOIN employee e ON e.id=s.employee_id AND e.active=1
      JOIN document d ON d.scope=s.scope
      JOIN publication p ON p.document_id=d.id AND p.version_id=d.active_version_id
      JOIN document_version v ON v.id=p.version_id AND v.document_id=d.id
      JOIN index_generation g ON g.document_id=d.id AND g.version_id=v.id AND g.generation=p.generation
      WHERE s.employee_id=? AND g.status='ready'
        AND NOT EXISTS(SELECT 1 FROM it_staff WHERE employee_id=e.id)
        AND NOT EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=v.id)
        AND (v.effective_from IS NULL OR v.effective_from<=?)
        AND (v.effective_to IS NULL OR v.effective_to>?)
        AND g.profile=? AND g.algorithm=? AND g.dimension=? AND g.encoding=? AND g.normalization=?
      ORDER BY v.id""",
            owner,
            now,
            now,
            *index_state.PROFILE.values(),
        ).mappings()
    ]


def passages(db: Connection, source: dict) -> list[dict]:
    vid = source["id"]
    version = dict(
        sql(
            db,
            """SELECT v.*,d.scope,d.title,d.category FROM document_version v
             JOIN document d ON d.id=v.document_id WHERE v.id=?""",
            vid,
        )
        .mappings()
        .one()
    )
    gen = source["generation"]
    indexing.verify(indexing.manifest(db, version, gen) == source["manifest"])
    return [
        dict(r)
        for r in sql(
            db,
            """SELECT c.*,i.vector,i.generation
              FROM chunk c JOIN index_entry i ON i.version_id=c.version_id
              AND i.chunk_id=c.id AND i.ordinal=c.ordinal
              WHERE c.version_id=? AND i.generation=? ORDER BY c.ordinal""",
            vid,
            gen,
        ).mappings()
    ]


def unit(values: tuple[float, ...]) -> tuple[float, ...]:
    length = math.hypot(*values)
    if len(values) != 16 or not math.isfinite(length) or not length:
        raise ValueError("invalid offline vector")
    return tuple(x / length for x in values)


def cosine(query: tuple[float, ...], vector: bytes) -> float:
    return math.sumprod(unit(query), unit(struct.unpack("<16d", vector)))


def anchors(kind: str, chunks: list[dict]) -> list[dict]:
    if kind == "device":
        return [c for c in chunks if re.search("换机|设备更换|更换电脑", c["text"])]
    if kind == "network":
        return [c for c in chunks if re.search("内网|网线|Wi-Fi", c["text"], re.IGNORECASE)]
    return []


def rank(rows: list[dict], query: tuple[float, ...], k: int) -> list[tuple[float, dict]]:
    scores = sorted(
        ((cosine(query, c["vector"]), c) for c in rows), key=lambda pair: (-pair[0], pair[1]["id"])
    )
    seen = set()
    top = []
    for score, c in scores:
        if c["text_sha256"] not in seen:
            top.append((score, c))
            seen.add(c["text_sha256"])
        if len(top) == k:
            break
    return top


def select(
    db: Connection, sources: list[dict], question: str, k: int = TOP_K, budget: int = BUDGET
) -> Selection:
    kind = topic(question)
    if not sources:
        return Selection("no_evidence", kind)
    if not 1 <= k <= 10 or not 0 < budget <= BUDGET:
        raise ValueError("invalid retrieval budget")
    if kind == "unsupported":
        return Selection("low_relevance", kind)
    matches = []
    for source in sources:
        chunks = passages(db, source)
        if relevant := anchors(kind, chunks):
            matches.append((source, chunks, relevant))
    if not matches:
        return Selection("low_relevance", kind)
    if len({s["raw_sha256"] for s, _, _ in matches}) > 1:
        return Selection("conflict", kind)
    _, chunks, relevant = matches[0]
    # An offline codebook maps the topic to the centroid of matching authorized anchors.
    vectors = [struct.unpack("<16d", c["vector"]) for c in relevant]
    query = unit(tuple(map(math.fsum, zip(*vectors, strict=True))))
    top = rank(chunks, query, k)
    if not top or top[0][0] < 0.15:
        return Selection("low_relevance", kind)
    hits = []
    seen = set()

    def add(score: float, c: dict, neighbor: bool) -> bool:
        nonlocal budget
        if c["text_sha256"] in seen:
            return True
        size = len(c["text"].encode()) + 64
        if size > budget:
            return False
        budget -= size
        seen.add(c["text_sha256"])
        hits.append(
            Hit(
                c["version_id"],
                c["generation"],
                c["id"],
                c["ordinal"],
                c["text"],
                tuple(json.loads(c["headings"])),
                score,
                neighbor,
            )
        )
        return True

    for score, c in top:
        if not add(score, c, False):
            return Selection("insufficient", kind)
    for _, c in top:
        for i in (c["ordinal"] - 2, c["ordinal"]):
            if 0 <= i < len(chunks) and not add(
                cosine(query, chunks[i]["vector"]), chunks[i], True
            ):
                return Selection("insufficient", kind)
    return Selection("ok", kind, tuple(hits), len(chunks))


def retrieve(engine: Engine, owner: str, question: str, **options: int) -> Selection:
    try:
        with transaction(engine) as db:
            scope = allowed(db, owner)
            result = select(db, scope, question, **options)
        # Never release an old WAL snapshot after a concurrent permission change.
        with transaction(engine) as db:
            if allowed(db, owner) != scope:
                return Selection("no_evidence", result.topic)
        return result
    except Problem, SQLAlchemyError, ValueError, TypeError, struct.error, OverflowError:
        return Selection("unavailable", topic(question))
