"""检索的排名件：分词、BM25（统计只在传进来的池上算）、向量源、RRF 合并（取自研究的 甲离线、乙离线）。
基础包只用标准库；向量（NumPy）只在用到时才导入。"""
import math
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from fractions import Fraction
from typing import NamedTuple

from . import asked as AS

BM25_K1 = 1.2
BM25_B = 0.75
RRF_K = 60
VEC_TOPN = 50

# 找法版本 2 的常量（研究版原样，逐字）
STOPWORDS = frozenset("""a about above after again against all am an and any are aren as at be because been before being below between both but by can
could couldn did didn do does doesn doing don down during each few for from further had hadn has hasn have haven having he her here hers herself
him himself his how i if in into is isn it its itself just ll me might more most must my myself no nor not now o of off on once only or other
our ours ourselves out over own re s same she should shouldn so some such t than that the their theirs them themselves then there these they
this those through to too under until up ve very was wasn we were weren what when where which while who whom why will with won would wouldn
y you your yours yourself yourselves m d also get got really like just yeah ok okay""".split())
QUERY_PREFIX = "Instruct: Given a question about the user, retrieve past conversation messages from the user that help answer it\nQuery: "


class Finding(NamedTuple):
    """找法的四个开关。Config.search_version 换成它；要单独开关某一项，直接构造一个（见 Reader(finding=…)）。"""
    prefix: bool = False                # 查询向量的输入前加检索提示（只在编码模型是 Qwen3-Embedding 时真的加）
    stopwords: bool = False             # BM25 去英文常用词（原话和问句都去）
    vec_topn: int = VEC_TOPN            # 向量取前几
    time_routes: bool = False           # 问句点了时间时，多查「那段时间写的」「正文说到那段时间的」两个小池


FINDING_1 = Finding()                                   # 找法 1：现行
FINDING_2 = Finding(True, True, 200, True)              # 找法 2


def finding(version):
    return FINDING_2 if version == 2 else FINDING_1


def query_prefix(identity):
    """查询向量前加的那段字：按编码身份里的模型名认 Qwen3-Embedding（不分大小写）；认不出就不加。"""
    model = identity.get("model") if isinstance(identity, dict) else None
    return QUERY_PREFIX if isinstance(model, str) and "qwen3-embedding" in model.lower() else ""


def _np():
    import numpy as np
    return np


def tokenize(text):
    """施工单 §3.4：NFKC＋小写；汉字段取相邻两字（单字段取这一字）；[0-9a-z]+ 取整段；其余分隔。
    0.1.0a8：先把提问卡回答的标签字样（「（助手问）」「（用户选）」等）换成空格，免得问话里有「助手」「用户」「选项」就命中每一条提问卡；没有标签的字逐字不变。"""
    t = unicodedata.normalize("NFKC", AS.strip_tags(text)).lower()
    out = []
    for m in re.finditer(r"[一-鿿]+|[0-9a-z]+", t):
        seg = m.group(0)
        if "一" <= seg[0] <= "鿿":
            if len(seg) == 1:
                out.append(seg)
            else:
                out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
        else:
            out.append(seg)
    return out


def doc_terms(text, cache=None, stop=False):
    """一段文字的 ({词项: 次数}, 词项数)。cache＝loadcache.Bucket 时按文字留着下次用；返回的字典只读。
    stop＝True 去掉英文常用词（词项数是去掉以后的）；两种结果分两处留着，不串。"""
    held = None if cache is None else (cache.stop_terms if stop else cache.terms)
    got = held.get(text) if held is not None else None
    if got is None:
        toks = tokenize(text)
        if stop:
            toks = [t for t in toks if t not in STOPWORDS]
        if cache is not None:
            toks = [cache.vocab.setdefault(t, t) for t in toks]
        got = (dict(Counter(toks)), len(toks))
        if held is not None:
            held[text] = got
    return got


def pool_stats(pool, cache=None, stop=False):
    """BM25 在一个池上的统计：(每行的词项次数, 每行的词项数, 文档频率, 平均长度)。只跟池里的文字有关，和问题无关。"""
    doc_tf = []
    dls = []
    df = Counter()
    for r in pool:
        tf, dl = doc_terms(r.doc, cache, stop)
        doc_tf.append(tf)
        dls.append(dl)
        df.update(tf.keys())
    return doc_tf, dls, df, (sum(dls) / len(pool) if pool else 0)


def bm25_rank(pool, q_text, cache=None, stats=None, stop=False):
    """返回 [(行号, 分数)]：分数高在前，同分行号大的在前；得分为 0 的行不进候选。
    文档数、平均长度、IDF 只在 pool 上算。cache＝切词结果的缓存；stats＝这个 pool 已经算好的 pool_stats（给了就不重算）；stop＝问句和原话都去英文常用词（给了 stats 时它得是同样算的）。"""
    N = len(pool)
    if N == 0:
        return []
    doc_tf, dls, df, avgdl = stats if stats is not None else pool_stats(pool, cache, stop)
    if avgdl == 0:
        return []
    qterms = []
    seen = set()
    for t in tokenize(q_text):
        if t not in seen and not (stop and t in STOPWORDS):
            seen.add(t)
            qterms.append(t)
    idf = {t: math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5)) for t in qterms if df[t] > 0}
    scored = []
    for r, tf, dl in zip(pool, doc_tf, dls):
        s = 0.0
        for t in qterms:
            f = tf.get(t, 0)
            if f == 0:
                continue
            s += idf[t] * f * (BM25_K1 + 1) / (f + BM25_K1 * (1 - BM25_B + BM25_B * dl / avgdl))
        if s > 0:
            scored.append((r.num, s))
    scored.sort(key=lambda x: (-x[1], -x[0]))
    return scored


def l2_normalize(m):
    np = _np()
    m = np.asarray(m, dtype=np.float64)
    n = np.linalg.norm(m, axis=-1, keepdims=True)
    n = np.where(n == 0, 1.0, n)
    return m / n


class VectorSource:
    """给一串的全部行预先算向量（每行一次），查询向量按文本缓存。排名只在池内做。topn＝取前几；prefix＝查询向量的输入前加的字（只加在查询上）。"""

    def __init__(self, embedder, strand, topn=VEC_TOPN, prefix=""):
        self.embedder, self.topn, self.prefix = embedder, topn, prefix
        self.num_index = {r.num: i for i, r in enumerate(strand.rows)}
        texts = [r.doc for r in strand.rows]
        direct = getattr(embedder, "doc_matrix", None)          # 库里缓存的向量：直接给归一化好的矩阵（不经过 Python 列表）
        self.doc_vecs = direct(texts) if direct is not None else l2_normalize(embedder.embed(texts))
        self._q = {}

    def view(self):
        """共用文档向量、各记各的查询向量。"""
        v = object.__new__(VectorSource)
        v.embedder, v.num_index, v.doc_vecs, v._q = self.embedder, self.num_index, self.doc_vecs, {}
        v.topn, v.prefix = self.topn, self.prefix
        return v

    def query_vec(self, text):
        if text not in self._q:
            self._q[text] = l2_normalize(self.embedder.embed([self.prefix + text]))[0]
        return self._q[text]

    def rank(self, pool, q_text):
        """返回池内前 topn（找法 1 是 50）：[(行号, 相似度)]，相似度高在前，同分行号大的在前。"""
        if not pool:
            return []
        q = self.query_vec(q_text)
        idx = [self.num_index[r.num] for r in pool]
        sims = self.doc_vecs[idx] @ q
        nums = _np().array([r.num for r in pool])
        order = _np().lexsort((-nums, -sims))[:self.topn]
        return [(int(nums[i]), float(sims[i])) for i in order]


_TERM = {}                                              # 名次 → Fraction(1, 60＋名次)；只是数，没有任何内容


def _term(rank):
    f = _TERM.get(rank)
    if f is None:
        f = _TERM[rank] = Fraction(1, RRF_K + rank)
    return f


def _order(x):
    return (-x[1], -x[0])


def rrf_merge(kw_list, vec_list, *more):
    """合并名单 RRF：分数＝Σ 1/(60＋名次)，KW 用全部、VEC 用前 topn，名次从 1 起；用 Fraction 精确求和；
    分数高在前，同分时行号大的在前。只在一路出现的行只算一项。more＝按时间找多出来的名单（和 VEC 一样逐项加）。

    算法：只在关键词一路的行，分数按名次严格递减，本来就排好了；只有向量一路碰到的那几十行要算和、要排，再按精确分数插进去。"""
    others = (vec_list,) + more
    in_vec = {n for lst in others for n, _ in lst}
    mixed, rest = {}, []
    seen = set()
    for rank, (n, _) in enumerate(kw_list, 1):
        if n in seen:                                   # 同一行在关键词名单里出现两次（正常不会）：走逐项相加的老办法
            return _rrf_plain(kw_list, *others)
        seen.add(n)
        if n in in_vec:
            mixed[n] = _term(rank)
        else:
            rest.append((n, _term(rank)))
    for lst in others:
        for rank, (n, _) in enumerate(lst, 1):
            mixed[n] = mixed.get(n, Fraction(0)) + _term(rank)
    out, lo = [], 0
    for item in sorted(mixed.items(), key=_order):
        hi = bisect_left(rest, _order(item), lo=lo, key=_order)
        out += rest[lo:hi]
        out.append(item)
        lo = hi
    out += rest[lo:]
    return out


def _rrf_plain(*lists):
    score = {}
    for lst in lists:
        for rank, (n, _) in enumerate(lst, 1):
            score[n] = score.get(n, Fraction(0)) + Fraction(1, RRF_K + rank)
    return sorted(score.items(), key=_order)
