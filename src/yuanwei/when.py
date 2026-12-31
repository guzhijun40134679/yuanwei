"""按时间找（找法版本 2）用的日期解析：原话里写明的日期、问句里点的时间。纯标准库，不读库、不读文件。

认得的式样：
* 英文（研究版原样）：2026-11-24、November 24, 2026、24 Nov 2026、November 24、November 2026、Q4 2026、单独的月份名（要大写开头，避开 may 这类常用词）。
* 中文明写的：2026年11月24日／号、11月24日／号、2026年11月（份）、11月（份）、去年／今年／明年11月（24日／号）；月和日可以是阿拉伯数字或中文数字（十一月二十四号）。
  「三个月」「上个月」「昨天」「上周」「一月一次」这类不认。
全部用 re.ASCII：汉字不算「单词字符」，「在2026-11-24那天」也认得出。

一条解析结果是 (类型 "d"｜"m", 年或 None, 月, 日或 None, 相对年 -1｜0｜1 或 None)。没写年的：消息里说到的取离那条消息日期最近的一年；
问句里的取离今天最近的一年，这一次整个落在将来时，把最近已过去的那一次也算上。"""
import calendar
import datetime as dt
import re

_MN = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
       "november": 11, "december": 12, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12}
_MONP = r"(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\.?"

_CN = "0-9一二三四五六七八九十〇零两"
_M = r"(1[0-2]|0?[1-9]|十[一二]|十|[一二三四五六七八九])"
_D = r"(3[01]|[12]\d|0?[1-9]|三十一|三十|二十[一二三四五六七八九]?|十[一二三四五六七八九]?|[一二三四五六七八九])"
# 数字和「年、月、日、号、月份」之间可以隔空白（半角空格、制表、全角空格、不换行空格；不跨行）
_BLANK = " \t\u3000\u00a0"
_S = "[" + _BLANK + "]*"
_G = "[\\s\u3000\u00a0]*"                                      # 「去年」「年」「月」和后面数字之间：原来就可以跨行，照旧
# 没写年的月：前面不能紧挨着别的数字（「五六月」不认成六月）
_HEAD = r"(?<![" + _CN + r".])"
# 也不能是我们认不出年份的「25年3月」「前年3月」「后年3月」（中间隔了空白也算）
_ODD_YEAR = re.compile("(?:[" + _CN + "]" + _S + "年|[前后]年)" + _S + "$")
_DAY = _G + _D + _S + r"[日号]"

_PATS = [(kind, re.compile(pat, re.ASCII)) for kind, pat in (
    ("iso", r"\b(20\d\d)-(\d\d)-(\d\d)\b"),
    ("cn_rel", r"(去年|今年|明年)" + _G + _M + _S + r"月(?:" + _DAY + "|" + _S + "份)?"),
    ("cn_ymd", r"(?<!\d)(20\d\d)" + _S + "年" + _G + _M + _S + "月" + _DAY),
    ("cn_ym", r"(?<!\d)(20\d\d)" + _S + "年" + _G + _M + _S + r"月(?:" + _S + "份)?"),
    ("cn_md", _HEAD + _M + _S + "月" + _DAY),
    ("cn_m", _HEAD + r"(?!一" + _S + "月" + _S + r"[一两二三四五六七八九十]+" + _S + r"[次回])" + _M + _S + r"月(?:" + _S + "份)?"),
    ("mdy", r"\b" + _MONP + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)\b"),
    ("dmy", r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MONP + r",?\s+(20\d\d)\b"),
    ("md", r"\b" + _MONP + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b"),
    ("my", r"\b" + _MONP + r",?\s+(20\d\d)\b"),
    ("q", r"\bQ([1-4])\s*(20\d\d)\b|\b(20\d\d)\s*Q([1-4])\b"),
    ("m", r"\b" + _MONP + r"\b"),
)]
# 句首的 May 后面跟着人称或指示代词（May I…、May we…）是客气的问法，不是五月
_MAY_ASK = re.compile("[" + _BLANK + r"]+(?:i|we|you|he|she|they|it|this|that|these|those|the|there|my|our|your|his|her|their)\b", re.ASCII | re.IGNORECASE)
_BEFORE_SENTENCE = _BLANK + "\"'“”‘’(（[【*_>#-"                  # 句首前面可以垫着的空白、引号、括号、列表记号
_SENTENCE_END = ".!?。！？…\r\n]】"


def _polite_may(text, x):
    head = text[:x.start()].rstrip(_BEFORE_SENTENCE)
    return (not head or head[-1] in _SENTENCE_END) and _MAY_ASK.match(text, x.end()) is not None


_REL = {"去年": -1, "今年": 0, "明年": 1}
# 消息开头的时间戳（研究版同样去掉开头那个方括号）：只去掉里面带 YYYY-MM-DD 的，「[11月24日周会]」这类标题不去
_STAMP = re.compile(r"^\[(?=[^\]]*\d{4}-\d{2}-\d{2})[^\]]{10,40}\]\s*", re.ASCII)


def today():
    """参照日：查询那一刻本机的今天。每次现算。"""
    return dt.date.today()


def _num(s):
    if s.isdigit():
        return int(s)
    units = "一二三四五六七八九"
    head, ten, tail = s.partition("十")
    if not ten:
        return units.index(s) + 1
    return (units.index(head) + 1 if head else 1) * 10 + (units.index(tail) + 1 if tail else 0)


def found(text):
    """文字里写明的日期：[(类型, 年或 None, 月, 日或 None, 相对年或 None)]；季度给三个月。前面的式样先吃掉，后面的不重复算。"""
    out, t = [], text or ""
    whole = t                                                   # 看前文用原来的字（认走的日期在 t 里会变成空格）
    for kind, pat in _PATS:
        for x in list(pat.finditer(t)):
            g = x.groups()
            if kind in ("cn_md", "cn_m") and _ODD_YEAR.search(whole, max(0, x.start() - 40), x.start()):
                continue
            if kind == "m" and g[0] == "May" and _polite_may(whole, x):
                continue
            if kind == "iso":
                out.append(("d", int(g[0]), int(g[1]), int(g[2]), None))
            elif kind == "cn_rel":
                out.append(("d" if g[2] else "m", None, _num(g[1]), _num(g[2]) if g[2] else None, _REL[g[0]]))
            elif kind == "cn_ymd":
                out.append(("d", int(g[0]), _num(g[1]), _num(g[2]), None))
            elif kind == "cn_ym":
                out.append(("m", int(g[0]), _num(g[1]), None, None))
            elif kind == "cn_md":
                out.append(("d", None, _num(g[0]), _num(g[1]), None))
            elif kind == "cn_m":
                out.append(("m", None, _num(g[0]), None, None))
            elif kind == "mdy":
                out.append(("d", int(g[2]), _MN[g[0].lower()], int(g[1]), None))
            elif kind == "dmy":
                out.append(("d", int(g[2]), _MN[g[1].lower()], int(g[0]), None))
            elif kind == "md":
                if not 1 <= int(g[1]) <= 31:
                    continue
                out.append(("d", None, _MN[g[0].lower()], int(g[1]), None))
            elif kind == "my":
                out.append(("m", int(g[1]), _MN[g[0].lower()], None, None))
            elif kind == "q":
                q, y = (int(g[0]), int(g[1])) if g[0] else (int(g[3]), int(g[2]))
                out += [("m", y, 3 * (q - 1) + k, None, None) for k in (1, 2, 3)]
            else:
                out.append(("m", None, _MN[g[0].lower()], None, None))
            t = t[:x.start()] + "\n" * (x.end() - x.start()) + t[x.end():]        # 认走的部分填换行：数字和单位不会跨过它拼起来
    return tuple(out)


def _date(y, m, d):
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def _nearest(m, d, ref):
    """没写年的：ref 的前一年、这一年、后一年里离 ref 最近的那一年；只说月的按那个月 15 号量远近。
    2 月 29 日不是年年有：前后各看 8 年，取有这一天的里面最近的。都没有给 None。"""
    best, span = None, 8 if (m, d) == (2, 29) else 1
    for y in range(ref.year - span, ref.year + span + 1):
        c = _date(y, m, d or 15)
        if c is None:
            continue
        dist = abs((c - ref).days)
        if best is None or dist < best[0]:
            best = (dist, y)
    return None if best is None else best[1]


def query_specs(text, ref):
    """问句里点到的时间 → ((类型, 年, 月, 日或 None), …)，去重、按文字排序；没点时间是空元组。ref＝参照日。"""
    out = set()
    for kind, y, m, d, rel in found(text):
        if y is not None:
            out.add((kind, y, m, d))
            continue
        if rel is not None:
            out.add((kind, ref.year + rel, m, d))
            continue
        y = _nearest(m, d, ref)
        if y is None:
            continue
        out.add((kind, y, m, d))
        start = _date(y, m, d or 1)
        if start is not None and start > ref:                    # 这一次整个落在将来：最近已过去的那一次也算上
            for past in range(ref.year, ref.year - 9, -1):
                c = _date(past, m, d or 1)
                if c is not None and c <= ref:
                    out.add((kind, past, m, d))
                    break
    return tuple(sorted(out, key=str))


def local_stamp(ts):
    """带时区的时间戳（Z 或 ±hh:mm）换成这台电脑本地时区的写法；本来就是本地时区的、不带时区的、纯日期、读不了的，原样交回。和 today() 用的是同一个时区。
    原始时间戳不改：只在要取日期、比先后的时候换。"""
    if not isinstance(ts, str) or len(ts) <= 10:
        return ts
    try:
        got = dt.datetime.fromisoformat(ts)
        if got.tzinfo is None:
            return ts
        here = got.astimezone()
    except (ValueError, OverflowError, OSError):
        return ts
    return ts if here.utcoffset() == got.utcoffset() else here.isoformat()


def local_date(ts):
    """时间戳在这台电脑本地时区里的日期（YYYY-MM-DD 那十个字）；不到十个字的、没有的给 None。"""
    if not isinstance(ts, str) or len(ts) < 10:
        return None
    return local_stamp(ts)[:10]


def written_date(date):
    """快照行里的 date（YYYY-MM-DD 或 None）→ datetime.date；没有或读不成日期给 None（这条不进「那段时间写的」池）。"""
    if not date:
        return None
    try:
        return dt.date.fromisoformat(date)
    except ValueError:
        return None


def mentions(content, written, cache=None):
    """一条消息正文说到的日期 → ((年, 月, 日或 None), …)。written＝这条消息的日期（datetime.date 或 None）：没写年、写「去年」的靠它补年，没有就不算。
    cache＝loadcache.Bucket 时，解析结果按文字留着（和切词缓存一起丢）。"""
    got = cache.dates.get(content) if cache is not None else None
    if got is None:
        got = found(_STAMP.sub("", content or ""))
        if cache is not None:
            cache.dates[content] = got
    out = set()
    for _kind, y, m, d, rel in got:
        if y is None:
            if written is None:
                continue
            y = written.year + rel if rel is not None else _nearest(m, d, written)
            if y is None:
                continue
        out.add((y, m, d))
    return tuple(sorted(out, key=str))


def day_ok(spec, day):
    """一个日子算不算落在 spec 说的时间里。按天说的前后各留一天。"""
    kind, y, m, d = spec
    if kind == "d":
        c = _date(y, m, d)
        return c is not None and abs((day - c).days) <= 1
    return day.month == m and day.year == y


def mention_ok(spec, mention, months):
    """正文说到的 (年, 月, 日或 None) 和 spec 对不对得上。只说到月的：那个月里有一天对得上就算。months＝这一次查询里的小缓存。"""
    y, m, d = mention
    if d:
        c = _date(y, m, d)
        return c is not None and day_ok(spec, c)
    key = (spec, y, m)
    got = months.get(key)
    if got is None:
        got = months[key] = (1 <= m <= 12 and 1 <= y <= 9999
                             and any(day_ok(spec, dt.date(y, m, x)) for x in range(1, calendar.monthrange(y, m)[1] + 1)))
    return got
