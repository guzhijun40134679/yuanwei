"""检索：截点内的锚点 → 关键词排名［＋可选向量排名］→ 融合名次的候选全表 → 按消息去重的命中序。

关键词模式只用标准库（不导入 NumPy）：候选＝BM25 全部正分锚点。
混合模式：关键词全部正分候选 ＋ 向量池内前 50 个锚点，RRF（k＝60）合并；缺向量直接报 MissingVector，不悄悄退成关键词。
BM25 的统计池和向量候选池是同一个池，而且只含这次截点内可见的锚点。
"""
import copy
import types

from . import loadcache as LC
from . import rank as RK
from . import relevance as RL
from . import when as WH
from .errors import MissingVector, VectorIdentityMismatch
from .util import est_tokens_line  # noqa: F401
from . import vectors as VX


class Anchor:
    """锚点。.doc＝要分词的文字，.num＝order（同分时 num 大的在前）。"""
    __slots__ = ("anchor_id", "order", "text", "msg_id", "seq", "start", "end", "role", "date")

    def __init__(self, anchor_id, order, text, msg_id, seq, start, end, role=None, date=None):
        self.anchor_id, self.order, self.text, self.msg_id, self.seq, self.start, self.end = anchor_id, order, text, msg_id, seq, start, end
        self.role, self.date = role, date

    @property
    def doc(self):
        return self.text

    @property
    def num(self):
        return self.order


def anchors_from_store_rows(rows):
    return [Anchor(r["anchor_id"], r["ord"], r["text"], r["msg_id"], r["seq"], r["start"], r["end"]) for r in rows]


class Index:
    """截点内的索引。embedder＝None 是关键词模式；否则是混合模式（embedder.embed(texts) 返回二维数组，缺向量时抛 MissingVector）。
    embedder.partial 为真（vector_fallback＝partial）：池里有向量的锚点走「关键词＋向量」，没有的只靠关键词；查询向量算不出、没有 NumPy，这一次只用关键词；
    这些都不报错，而是记在 info() 里（读取登记用）。向量齐全时和原来逐字节相同。
    finding＝找法的四个开关（rank.Finding；不给就是找法 1）。按时间找要 messages（消息编号 → 带 date、content 的行）；today＝参照日的来源（不给就是本机的今天，每次现取，不存下来）。"""

    def __init__(self, anchors, embedder=None, degraded=None, relevance_policy=None, tokens=None, finding=None, messages=None, today=None):
        self.tokens = tokens                           # 切词缓存（loadcache.Bucket）；None＝每次现切
        self.finding = finding if finding is not None else RK.FINDING_1
        self.messages, self.today = messages, today
        if self.finding.time_routes and messages is None:
            raise ValueError("按时间找要传 messages")
        self.missing_docs = []                         # 建索引时还没有向量的锚点文字（partial）
        self._shared = {}                              # 只跟池有关、几个 view 共用的东西（BM25 统计）
        self._base = None
        self.pool = sorted(anchors, key=lambda a: a.order)
        self.by_order = {a.order: a for a in self.pool}
        if len(self.by_order) != len(self.pool):
            raise ValueError("池内 order 有重复")
        self.relevance_policy = relevance_policy or (RL.resolve(getattr(embedder, "identity", None), getattr(embedder, "fp", None)) if embedder is not None else RL.keyword_status())
        self.last_provenance = {}
        self.provenance_on = self.relevance_policy["status"] != "off"   # 相关度下限关着（旧参照）：不筛候选、不记来源
        self.embedder = embedder
        self.partial = bool(getattr(embedder, "partial", False))
        self.degraded = degraded or ("semantic_uncalibrated" if self.relevance_policy["status"] == "uncalibrated" else None)  # 整次降成关键词的原因（identity_drift 等）：传进来的
        self._qfail = None                             # 这个索引上查询向量算不出的原因
        self._vec_pool = self.pool
        self._vs = None
        if embedder is not None and self.pool and self.degraded is None:
            if self.partial:
                have = embedder.have([a.doc for a in self.pool])
                self._vec_pool = [a for a, h in zip(self.pool, have) if h]
                self.missing_docs = [a.doc for a, h in zip(self.pool, have) if not h]
            if self._vec_pool:
                try:
                    self._vs = RK.VectorSource(embedder, types.SimpleNamespace(rows=self._vec_pool), topn=self.finding.vec_topn,
                                               prefix=RK.query_prefix(getattr(embedder, "identity", None)) if self.finding.prefix else "")
                except ImportError:
                    if not self.partial:
                        raise
                    self.degraded, self._vec_pool = "numpy_missing", self.pool

    @property
    def hybrid(self):
        return self.embedder is not None

    def view(self):
        """同一个池和同一份文档向量，各记各的这一次的东西（来源记录、查询向量、查询向量算不出的原因）。快照给每个线程一份。"""
        v = copy.copy(self)
        v._base = self
        v.last_provenance = {}
        v._vs = self._vs.view() if self._vs is not None else None
        return v

    def vector_needs(self):
        """(索引用着的向量键, 建索引时缺向量的键)。快照复用前核这两样。"""
        got = self._shared.get("needs")
        if got is None:
            held = {VX.text_key(a.doc) for a in self._vec_pool} if self._vs is not None else set()
            got = self._shared["needs"] = (held, {VX.text_key(t) for t in self.missing_docs})
        return got

    def _query_unavailable(self):
        self._qfail = "query_vector_unavailable"
        if self._base is not None:                     # 快照没换之前，这个原因照旧挂在这个索引上
            self._base._qfail = self._qfail

    def rank(self, query):
        """{"kw","vec","merged"}：关键词全部正分候选；向量池内前 topn（关键词模式为空）；融合（RRF，同分 order 大的在前）。池为空都是空表。
        按时间找开着而且问句点了时间：两个小池各自再排一遍关键词和向量，和原来两路一起合排；只在小池向量里出现的补进 vec 的末尾。没点时间就和不开一样。"""
        if not self.pool:
            return {"kw": [], "vec": [], "merged": []}
        stop = self.finding.stopwords
        stats = self._shared.get("bm25")
        if stats is None:
            stats = self._shared["bm25"] = RK.pool_stats(self.pool, self.tokens, stop)
        kw = RK.bm25_rank(self.pool, query, stats=stats, stop=stop)
        vec = self._vec_rank(query)
        specs = WH.query_specs(query, (self.today or WH.today)()) if self.finding.time_routes else ()
        if not specs:
            return {"kw": kw, "vec": vec, "merged": RK.rrf_merge(kw, vec)}
        more, extra, known = [], [], {n for n, _ in vec}
        for sub in self._time_pools(specs):
            if not sub:
                continue
            sub_vec = self._vec_rank_sub(sub, query)
            more += [RK.bm25_rank(sub, query, cache=self.tokens, stop=stop), sub_vec]
            for n, score in sub_vec:
                if n not in known:
                    known.add(n)
                    extra.append((n, score))
        return {"kw": kw, "vec": vec + extra, "merged": RK.rrf_merge(kw, vec, *more)}

    def _time_pools(self, specs):
        """(那段时间写的锚点, 正文说到那段时间的锚点)。两张日期表第一次用到才建（没点时间的查询不付这个钱），几个 view 共用，跟着索引丢。"""
        table = self._shared.get("when")
        if table is None:
            written, said = {}, {}
            for mid in {a.msg_id for a in self.pool}:
                row = self.messages[mid]
                day = WH.written_date(row["date"])
                if day is not None:
                    written[mid] = day
                got = WH.mentions(row["content"], day, self.tokens)
                if got:
                    said[mid] = got
            table = self._shared["when"] = (written, said)
        written, said = table
        months = {}
        wrote = {m for m, day in written.items() if any(WH.day_ok(s, day) for s in specs)}
        spoke = {m for m, got in said.items() if any(WH.mention_ok(s, x, months) for s in specs for x in got)}
        return [a for a in self.pool if a.msg_id in wrote], [a for a in self.pool if a.msg_id in spoke]

    def _vec_rank_sub(self, sub, query):
        """小池的向量路：没有向量的锚点跳过；查询向量算不出时同 _vec_rank（partial 记下、只靠关键词；strict 照旧抛）。"""
        if self._vs is None:
            return []
        try:
            return self._vs.rank([a for a in sub if a.num in self._vs.num_index], query)
        except MissingVector:
            if not self.partial:
                raise
            self._query_unavailable()
            return []

    def _vec_rank(self, query):
        if self._vs is None:
            return []
        if not self.partial:
            return self._vs.rank(self.pool, query)
        try:
            return self._vs.rank(self._vec_pool, query)
        except MissingVector:
            self._query_unavailable()
            return []

    def info(self, qreason=None):
        """这一次读取用了什么检索：{"used": keyword｜hybrid｜hybrid_partial｜keyword_fallback, "reason", "pool", "with_vector", "missing"}。登记用，不进材料正文。"""
        n = len(self.pool)
        if self.embedder is None and self.degraded is None:
            return {"used": "keyword", "reason": None, "pool": n, "with_vector": 0, "missing": 0}
        reason = self.degraded or qreason or self._qfail
        w = len(self._vec_pool) if (self._vs is not None) else 0
        if reason:
            out = {"used": "keyword_fallback", "reason": reason, "pool": n, "with_vector": w, "missing": n - w}
            if self.relevance_policy["status"] == "uncalibrated":
                out["relevance"] = dict(self.relevance_policy)
            return out
        if n and w == 0:
            return {"used": "keyword_fallback", "reason": "no_vectors_yet", "pool": n, "with_vector": 0, "missing": n}
        if w < n:
            return {"used": "hybrid_partial", "reason": "vectors_missing", "pool": n, "with_vector": w, "missing": n - w}
        return {"used": "hybrid", "reason": None, "pool": n, "with_vector": w, "missing": 0}

    def candidates(self, query):
        """候选全表 [[名次, 锚点编号, 关键词名次, 向量名次]]（按融合名次）和按消息去重的命中序。"""
        r = self.rank(query)
        kw_rank = {n: i for i, (n, _) in enumerate(r["kw"], 1)}
        vec_rank = {n: i for i, (n, _) in enumerate(r["vec"], 1)}
        table, order, seen = [], [], set()
        self.last_provenance = {}
        scores = dict(r["vec"])
        floor = self.relevance_policy["threshold"]
        for pos, (o, _s) in enumerate(r["merged"], 1):
            if not self.provenance_on:                                   # 小修 31 之前的取材：融合名次里的全部都进候选
                a = self.by_order[o]
                table.append([pos, a.anchor_id, kw_rank.get(o), vec_rank.get(o)])
                if a.msg_id not in seen:
                    seen.add(a.msg_id)
                    order.append(a.msg_id)
                continue
            keyword = o in kw_rank
            score = scores.get(o)
            if not keyword and (floor is None or score is None or score < floor):
                continue
            a = self.by_order[o]
            reason = {"kind": "keyword" if keyword else "semantic", "score": score, "vector_fp": self.relevance_policy["vector_fp"]}
            self.last_provenance[a.msg_id] = RL.merge_reason(self.last_provenance.get(a.msg_id), reason)
            table.append([pos, a.anchor_id, kw_rank.get(o), vec_rank.get(o)])
            if a.msg_id not in seen:
                seen.add(a.msg_id)
                order.append(a.msg_id)
        return table, order

    def vector_sims(self, query):
        """便条的向量判据用：{消息编号: (该消息所有锚点里与查询向量余弦的最大值, 有没有锚点在向量前 topn 里)}。关键词模式返回空字典。缺向量照样报 MissingVector。"""
        if self._vs is None:
            return {}
        vs = self._vs
        try:
            q = vs.query_vec(query)
            top = {o for o, _ in vs.rank(self._vec_pool, query)}
        except MissingVector:
            if not self.partial:
                raise
            self._query_unavailable()
            return {}
        out = {}
        for a in self._vec_pool:
            sim = float(vs.doc_vecs[vs.num_index[a.num]] @ q)
            cur = out.get(a.msg_id)
            out[a.msg_id] = (sim if cur is None else max(cur[0], sim), (cur[1] if cur else False) or a.num in top)
        return out

    def searcher(self):
        """回内再搜用的检索器：关键词模式只有 BM25；混合模式用索引已经取好的文档向量和查询向量（partial：没有向量的锚点、算不出的查询向量都跳过，只靠关键词）。"""
        from .pack import ReSearcher
        if self._vs is None:
            return ReSearcher(self.pool, tokens=self.tokens, stop=self.finding.stopwords)
        vs = self._vs
        if not self.partial:
            return ReSearcher(self.pool, lambda a: vs.doc_vecs[vs.num_index[a.num]], vs.query_vec, tokens=self.tokens, stop=self.finding.stopwords)

        def qv(text):
            try:
                return vs.query_vec(text)
            except MissingVector:
                self._query_unavailable()
                return None
        return ReSearcher(self.pool, lambda a: vs.doc_vecs[vs.num_index[a.num]] if a.num in vs.num_index else None, qv, partial=True, tokens=self.tokens, stop=self.finding.stopwords)


class CacheEmbedder:
    """从库里的向量缓存取向量（按「实际送进模型的文字」和编码身份认）。缺任何一条就报 MissingVector。
    cache＝loadcache.Bucket 时，文档向量矩阵在上限内留在进程里，下一次建索引只从库里补没有的。"""

    def __init__(self, store, fp, cache=None):
        self.store, self.fp, self.cache = store, fp, cache
        self.identity = store.identity(fp)
        if store.identity(fp) is None:
            raise VectorIdentityMismatch("库里没有编码身份 %s… 的向量缓存" % fp[:10])
        self.missing_texts = []
        self.partial = False

    def have(self, texts):
        """每条文字在缓存里有没有向量（partial 用）。只查键，不读向量。"""
        keys = [VX.text_key(t) for t in texts]
        got = self.store.vector_keys(self.fp, set(keys))
        return [k in got for k in keys]

    def embed(self, texts):
        """和库里一字不差的向量（float64，没归一化），一行一条文字。"""
        import numpy as np
        if not texts:
            return np.asarray([], dtype=float)
        return self._load(np, texts, [VX.text_key(t) for t in texts], None, False)[0]

    def doc_matrix(self, texts):
        """建索引用：归一化好的文档向量矩阵（只读），和 l2_normalize(self.embed(texts)) 逐位相同。"""
        import numpy as np
        if not texts:
            return RK.l2_normalize(self.embed(texts))
        keys = [VX.text_key(t) for t in texts]
        entry = self.cache.matrices.get(self.fp) if self.cache is not None else None
        if entry is not None:
            now = self.store.vector_rowids(self.fp)
            if any(now.get(sha) != rowid for sha, (_i, rowid) in entry[1].items()):    # 有行被删过或换过：整份不要
                self.cache.matrices.pop(self.fp, None)
                entry = None
        out, rows = self._load(np, texts, keys, entry, True)
        out.flags.writeable = False
        if self.cache is not None and rows is not None:
            LC.keep_matrix(self.store.path, self.cache, self.fp, out, rows)
        return out

    def _load(self, np, texts, keys, entry, normalize):
        """返回 (矩阵, {文字哈希: (行号, rowid)} 或 None)。entry＝进程里留着的那一份，里面有的行直接抄。"""
        where = {}
        for i, k in enumerate(keys):
            where.setdefault(k, []).append(i)
        out, rows, dim = None, {}, None
        todo = list(where)
        if entry is not None:
            old, old_rows = entry
            src, dst, todo = [], [], []
            for k, at in where.items():
                hit = old_rows.get(k)
                if hit is None:
                    todo.append(k)
                    continue
                rows[k] = (at[0], hit[1])
                dst.extend(at)
                src.extend([hit[0]] * len(at))
            if dst:
                dim = old.shape[1]
                out = np.empty((len(keys), dim), dtype=np.float64)
                for j in range(0, len(dst), 4096):
                    out[dst[j:j + 4096]] = old[src[j:j + 4096]]
        for batch in self.store.vector_blobs(self.fp, todo):
            if not batch:
                continue
            if dim is None:
                dim = len(batch[0][2]) // 8
            if not dim or any(len(b) != dim * 8 for _k, _r, b in batch):
                return self._load_as_lists(np, texts, keys, normalize), None       # 库里的向量长短不一：照原来的办法走（该报什么错报什么错）
            m = np.frombuffer(b"".join(b for _k, _r, b in batch), dtype=np.float64).reshape(len(batch), dim)
            if normalize:
                m = RK.l2_normalize(m)                                             # 逐行归一，分批和整份算出来逐位相同
            if out is None:
                out = np.empty((len(keys), dim), dtype=np.float64)
            dst, src = [], []
            for j, (k, rowid, _b) in enumerate(batch):
                at = where[k]
                rows[k] = (at[0], rowid)
                dst.extend(at)
                src.extend([j] * len(at))
            out[dst] = m[src]
        if len(rows) != len(where):
            self._missing(texts, keys, rows)
        keep = self.cache is not None and len(keys) * dim * 8 <= LC.MATRIX_LIMIT
        return out, (rows if keep else None)

    def _load_as_lists(self, np, texts, keys, normalize):
        got = self.store.get_vectors(self.fp, set(keys))
        if any(k not in got for k in keys):
            self._missing(texts, keys, got)
        m = np.asarray([got[k] for k in keys], dtype=float)
        return RK.l2_normalize(m) if normalize else m

    @staticmethod
    def _missing(texts, keys, got):
        miss = [t for t, k in zip(texts, keys) if k not in got]
        raise MissingVector("缺向量：%d 条文字在缓存里没有（不退回关键词、不退回假向量、不联网），例如 %r" % (len(set(miss)), miss[0][:40]))


class PartialCacheEmbedder(CacheEmbedder):
    """vector_fallback＝partial：Index 先用 have() 挑出有向量的锚点，只给它们取向量；查询向量没有时 embed 照样报 MissingVector，由 Index 接住、降成关键词。"""

    def __init__(self, store, fp, cache=None):
        super().__init__(store, fp, cache)
        self.partial = True
