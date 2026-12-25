#!/usr/bin/env python3
"""Resolve 'my current X' references (company / residence / project / relationship /
investment style) from dated memory_states, so natural-language questions become
entity-aware without hardcoding names.

Only current (valid_to IS NULL) states are used; explicit past/other-company
phrases (那个公司/前公司/以前的公司/... ) are never expanded.
"""
import re
import sqlite3

_WS = re.compile(r"\s+")
_SUFFIXES = ("股份有限公司", "有限责任公司", "有限公司", "软件代理商", "软件代理", "代理商",
             "信息技术", "网络科技", "科技公司", "科技", "软件", "公司", "集团", "工作室")
_SKIP = {"产品线", "产品", "公司", "业务", "客户", "销售", "工作", "时候", "当前", "目前",
         "现在", "方向", "项目", "已经", "认为", "觉得", "正在", "重新", "评估"}
_NOT_CURRENT = re.compile(
    r"那个公司|那家公司|那个厂|(?<!目)前公司|上一家|上家|前一家|之前的公司|以前的公司|老公司|前东家"
    r"|以前的住处|之前住|以前住|当时住|之前公司|原来的公司"
)
_SLOTS = [
    ("company", re.compile(r"(?:目前|现在|当前|如今|我|我们|新|所在|入职|在职)的?公司|公司(?:的)?产品|现公司|在职公司"),
     "career", ("company", "role")),
    ("residence", re.compile(r"(?:我|目前|现在|当前)?(?:的)?(?:住址|住处|住在哪|住哪|住在哪里|租房|公寓|家在)|搬(?:到|去)哪"),
     "life", ("residence", "city")),
    ("project", re.compile(r"(?:我|目前|现在|当前)(?:的)?(?:项目|主线|方向|在做什么|做什么项目)|手里的项目"),
     "project", None),
    ("relationship", re.compile(r"(?:我|目前|现在)(?:的)?(?:对象|女朋友|男朋友|感情|恋爱|伴侣)|恋爱对象"),
     "relationship", None),
    ("investment", re.compile(r"(?:投资风格|投资理念|投资策略|仓位策略|怎么投资|投资哲学)"
                              r"|(?:投资|量化|交易|仓位|价值投资|炒股).{0,5}(?:怎么看|怎么想|观点|看法|态度|风格|策略|理念)"),
     "investment", None),
]


def extract_terms(value, limit=24):
    out = []
    for chunk in re.split(r"[｜|，,；;：:、（）()\s/]+", str(value or "")):
        chunk = chunk.strip("。.；;：:·-—")
        if not (2 <= len(chunk) <= 14) or chunk.isdigit():
            continue
        cands = [chunk]
        cur = chunk
        for suf in _SUFFIXES:
            if cur.endswith(suf) and len(cur) - len(suf) >= 2:
                cur = cur[: -len(suf)]
                cands.append(cur)
        for c in cands:
            if c not in out and c not in _SKIP:
                out.append(c)
    return [x for x in out if len(x) >= 2 and not (len(x) <= 2 and x.isascii())][:limit]


def context_slots(db, query):
    """Return matching current-state slots for this query: [{slot,domain,key,value,effective_from}]."""
    qc = _WS.sub("", (query or "").lower())
    if not qc or _NOT_CURRENT.search(qc):
        return []
    out = []
    for name, cue, domain, keys in _SLOTS:
        if not cue.search(qc):
            continue
        try:
            if keys:
                ph = ",".join("?" for _ in keys)
                rows = db.execute(
                    f"select domain,key,value,effective_from from memory_states "
                    f"where valid_to is null and domain=? and key in ({ph}) order by effective_from desc",
                    (domain, *keys),
                ).fetchall()
            else:
                rows = db.execute(
                    "select domain,key,value,effective_from from memory_states "
                    "where valid_to is null and domain=? order by effective_from desc", (domain,)
                ).fetchall()
        except sqlite3.Error:
            rows = []
        for r in rows:
            get = (lambda k, i: r[k]) if hasattr(r, "keys") else (lambda k, i, r=r: r[i])
            out.append({"slot": name, "domain": get("domain", 0), "key": get("key", 1),
                        "value": get("value", 2) or "", "effective_from": get("effective_from", 3)})
    return out


def context_terms(db, query):
    terms = []
    for s in context_slots(db, query):
        for t in extract_terms(s["value"]):
            if t not in terms:
                terms.append(t)
    return terms[:24]


def has_past_intent(query):
    q = str(query or "")
    past = re.search(r"之前|以前|过去|当时|原先|曾经|原来|上一次|上次|之前那个", q)
    now = re.search(r"现在|目前|当前|如今|眼下", q)
    return bool(past) and not bool(now)
