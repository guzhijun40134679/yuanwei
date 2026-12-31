"""读取：一次读取绑定一个截点，同一次读取里原话、挂接、检索池用同一份范围；一次读取全程沿用这次固定的范围，中途不重新取最新状态。

* 截点有两种格式（见 cuts.py）。新格式（默认）：原话按 seq ≤ raw_seq（已入库提交成功的原话，不等整理），整理按 created_seq ≤ org_seq（整理结果和收据一次提交就算，不等步结束）。
  旧格式 {vclock, org_seq}：原话按 visible_at ≤ vclock（所属的步结束时才有），照旧，不换算成新格式。
* 新话立刻能查：已入库的原话不等整理，按关键词（向量算好后也按向量）立即进检索；结果里没整理的原话在说明区标出（行带 unorganized），原话和材料正文不插字。
* 本轮排除：scoped(exclude) 给出一个读取视图，把可信接头绑定的「当前这一轮」消息整条从快照里拿掉（原话、锚点、统计池、向量候选池、前后句、同回补料、按编号取、挂接查询都看不到）。
  recall、便条和其他读取只排当前这一轮，同一会话里更早的原话（整理过的、没整理的，哪怕文字相同）照常可读。没有轮次上下文的读取（离线接口）不做本轮排除。续读游标里还没交的材料碰上要排除的消息，要求重新查询。
* 历史检索的统计池（BM25）和向量候选池只含截点内的、没被排除的原话，不先全量建索引再过滤。混合模式缺任何一条向量就整次报缺，不退回关键词。
* 出错不冒充空结果：缺向量、绑定不符、坏引用、坏游标、坏截点都返回可识别的错误。
"""
import json
import threading
import time
import uuid
import weakref

from . import cuts as CU
from . import encoding as EN
from . import loadcache as LC
from . import lstate as LS
from . import pack as PK
from . import rank as RK
from . import retrieve as RT
from . import vectors as VX
from . import relevance as RL
from . import view as LV
from . import when as WH
from .redact import redact_query
from .errors import BadCursor, BadCut, CursorExcluded, ExcludedThisTurn, MissingVector, NotFound, NotVisible, VectorIdentityMismatch
from .util import est_tokens_line

OPENING = PK.OPENING_PARTIAL


def attach_maps(state):
    """挂接 → 取材要用的两张表（取自研究的 maps_light，口径照读取约定 §3）：
    消息→主线：确定挂回（回的父主线）、总述、回待定；消息→回：只有确定挂回的算；可能挂回、主线待定、日常、不记都不算。返回 (tmap, m2o)。"""
    sent = LV.sentence_rows(state)
    occ_th = LS.occasion_thread(state)
    tmap, m2o = {}, {}
    for a in state["tables"]["attachments"]:
        msg = sent[a["sentence_id"]]["msg_id"]
        k = a["kind"]
        if k == "occasion":
            if a["confidence"] == "确定":
                m2o.setdefault(msg, set()).add(a["target_id"])
                tmap.setdefault(msg, set()).add(occ_th[a["target_id"]])
        elif k in ("thread_summary", "thread_pending"):
            tmap.setdefault(msg, set()).add(a["target_id"])
    return {m: frozenset(v) for m, v in tmap.items()}, m2o


class Snapshot:
    """某个截点上的只读世界（可以去掉一批要排除的消息）。"""

    def __init__(self, reader, cut, exclude=frozenset(), cache=None):
        self.reader, self.cut = reader, cut
        self.cache = cache                                                  # 这个库的读取缓存桶（在读库之前拿，见 Reader._sync）
        self._local = threading.local()                                     # 每个线程一份索引 view
        self._lock = threading.Lock()                                       # 核索引、建索引一次只让一个线程做
        self._vec_seen = None                                               # 上次被取用时向量表的条数
        self._reuse, self._backfill = 0, False                              # 换过几回新 view；下一次用索引前要不要看缺的向量补上没有
        self._cleared = False                                               # 这份快照上见过向量被清：以后每次都看有没有补回来
        st = reader.store
        with st.read_tx():                                                  # 原话、锚点、整理状态在同一个读事务里取：有删除的时候不能一半新一半旧
            self.del_ver = st.del_ver(reader.ns)                            # 取这批材料时的删除版本：之后要把它们写回库（续读游标）时带上
            if CU.is_v2(cut):
                st.check_cut_v2(reader.ns, cut)
                raw_rows = st.raw_messages(reader.ns, cut["raw_seq"])
                anchor_rows = st.raw_anchors(reader.ns, cut["raw_seq"], reader.index_version)
            else:
                st.check_cut_v1(reader.ns, cut)
                raw_rows = st.visible_messages(reader.ns, cut["vclock"])
                anchor_rows = st.visible_anchors(reader.ns, cut["vclock"], reader.index_version)
            self.state = LS.as_of(st.read_state(reader.ns), cut["org_seq"])
        raw_ids = {r["msg_id"] for r in raw_rows}
        if CU.is_v2(cut):                                              # 两个上界必须一致：整理记录引用的原话都在原话上界之内
            gone = {s["msg_id"] for s in self.state["tables"]["sentences"]} - raw_ids
            if gone:
                raise BadCut("截点的两个上界对不上：整理上界 %d 里的整理记录引用了 %d 条不在原话上界 %s 之内的原话" % (cut["org_seq"], len(gone), cut.get("raw_seq")))
        # 按本次截点的整理收据认；不能把“没有挂到主线”误当成“还没处理”。
        processed = {r["step_id"] for r in self.state["tables"]["receipts"] if r["kind"] == "step"}
        unorganized = {r["msg_id"] for r in raw_rows if r.get("is_long") or r.get("step_id") not in processed} if reader.cfg.organize else set()        # 整理关着：不挂「未整理」（没有「还没整理」这回事）
        self.exclude = frozenset(exclude or ())
        self.excluded = self.exclude & raw_ids                          # 真的在这个截点里、被拿掉的
        self.rows = []
        for r in raw_rows:
            if r["msg_id"] in self.excluded:
                continue
            date = WH.local_date(r["msg_time"])                         # 按这台电脑的时区；msg_time 原样留着
            self.rows.append({"msg_id": r["msg_id"], "session_id": r["session_id"], "seq": r["seq"], "role": r["role"], "date": date, "content": r["content"],
                              "msg_time": r["msg_time"], "fingerprint": r["fingerprint"], "is_long": r["is_long"], "redacted": r.get("redacted", 0),
                              "unorganized": r["msg_id"] in unorganized})
        self.by_id = {r["msg_id"]: r for r in self.rows}
        self.visible = set(self.by_id)
        self.anchors = RT.anchors_from_store_rows([a for a in anchor_rows if a["msg_id"] not in self.excluded])
        self._index = None
        self._maps = None

    def maps(self):
        if self._maps is None:
            self._maps = attach_maps(self.state)
        return self._maps

    def index(self):
        with self._lock:
            base = self._index
            backfill, self._backfill = self._backfill, False
            if base is not None and not self._still_good(backfill or self._cleared):
                base = self._index = None
            if base is None:
                base = self._index = self.reader.make_index(self)
        got = getattr(self._local, "view", None)
        if got is None or got[0] is not base or got[1] != self._reuse:
            got = self._local.view = (base, self._reuse, base.view())
        return got[2]

    def _still_good(self, backfill):
        """建好的索引还能不能接着用。在这次问题的向量写进库以后才核（和以前重建是同一个时点）。
        用着的向量少了（清过向量）：每次都核，清掉的不许接着用。
        当时缺的向量补上了没有：只在以前这时会重建的时候看（backfill），以前接着用旧索引的地方照旧接着用。
        表里别的行多了少了影响不到结果。"""
        base, store, fp = self._index, self.reader.store, self.reader.vector_fp
        if not fp or not base.hybrid:                                       # 这份索引不用向量
            return True
        held, missing = base.vector_needs()
        if held and len(store.vector_keys(fp, held)) != len(held):
            self._cleared = True
            return False
        return not (backfill and missing and store.vector_keys(fp, missing))

    def taken(self, count, renew):
        """又被取用了一次。renew＝以前这时会整个重建：记在索引上的这一次的东西从头记。"""
        if renew or count != self._vec_seen:
            self._vec_seen = count
            self._backfill = True
        if renew:
            self._reuse += 1
            base = self._index
            if base is not None:
                base._qfail = None


_READERS = weakref.WeakSet()


def purge_all(db_path=None):
    """删除以后：同进程里所有 Reader（同一个库的）清掉缓存的快照，连同这个库的切词和向量缓存。别的进程在下次读时发现删除版本变了会丢弃。"""
    with LC.lock:
        LC.drop(db_path)
        return _clear_snaps(db_path)


def _clear_snaps(db_path):
    n = 0
    with LC.lock:
        for r in list(_READERS):
            if db_path is None or getattr(r.store, "path", None) == db_path:
                r._snaps.clear()
                r._seen.clear()
                n += 1
    return n


class Reader:
    def __init__(self, store, ns, cfg, index_version, vector_fp=None, embed_client=None, mapping=None, clock=None, finding=None, today=None):
        self.store, self.ns, self.cfg, self.index_version = store, ns, cfg, index_version
        self._finding = finding                                     # None＝按 cfg.search_version；给一个 rank.Finding 可以单独开关找法的某一项
        self.today = today                                          # 按时间找的参照日来源（返回 datetime.date 的函数）；None＝本机的今天
        self.vector_fp, self.embed_client = vector_fp, embed_client
        self.mp = mapping or EN.load_mapping()
        self.clock = clock
        self._snaps = {}                                            # 缓存键 → 快照
        self._seen = set()                                          # (缓存键, 向量条数)：以前快照按这个缓存，记着是为了知道「以前这时会不会重建」
        self.retrieval_log = []                                     # 混合模式每次选料用了什么检索（读取登记用）；scoped() 的视图共用同一个表
        _READERS.add(self)
        self.exclude = frozenset()                                  # 本轮排除：默认没有（没有轮次上下文的读取不做本轮排除）

    @property
    def finding(self):
        return self._finding if self._finding is not None else RK.finding(self.cfg.search_version)

    def query_text(self, query):
        """实际送进向量模型的查询文字（找法 2 且编码模型是 Qwen3-Embedding 时前面带检索提示）。补查询向量和建索引后取查询向量用的是同一段。"""
        if not self.finding.prefix or not self.vector_fp:
            return query
        return RK.query_prefix(self.store.identity(self.vector_fp)) + query

    # ---------------------------------------------------------------- 截点和快照
    def current_cut(self):
        """新格式的当下截点：原话上界和整理上界从同一次查询里取。"""
        return self.store.cut_v2(self.ns, self.index_version)

    def scoped(self, exclude):
        """一个排除了 exclude（消息编号集合）的读取视图；和原来的 Reader 共用库连接和快照缓存（缓存键带排除集合，不串）。"""
        r = Reader(self.store, self.ns, self.cfg, self.index_version, self.vector_fp, self.embed_client, self.mp, self.clock, self._finding, self.today)
        r.exclude = frozenset(exclude or ())
        r._snaps = self._snaps
        r._seen = self._seen
        r.retrieval_log = self.retrieval_log
        return r

    def _sync(self):
        """每次读之前认一下世代：别的进程删过东西（或库换了）就把进程里这个库的缓存全丢掉。返回这次读取用的缓存桶。"""
        path = getattr(self.store, "path", None)
        bucket, stale = LC.get(path, self.store.read_epoch())
        if stale:
            _clear_snaps(path)
        return bucket

    def snapshot(self, cut=None, exclude=None):
        cut = cut or self.current_cut()
        CU.check_shape(cut)
        ex = self.exclude if exclude is None else frozenset(exclude)
        v2 = CU.is_v2(cut)
        cache = self._sync()
        key = (CU.FORMAT if v2 else 1, cut["raw_seq"] if v2 else cut["vclock"], cut["org_seq"], cut["index_version"] if v2 else self.index_version, self.ns, self.index_version,
               self.cfg.retrieval, self.cfg.organize, self.vector_fp, ex, self.store.del_ver(self.ns), self.blocked_reason(), self.cfg.vector_fallback, self.cfg.relevance_floor,
               self.finding,                                        # 找法不同，索引（切词、向量取几个、前缀、按时间找）就不同
               time.localtime().tm_gmtoff)                          # 进程开着的时候用户换了时区：快照里的日期要重新算
        # 以前缓存键里还带向量条数（自己问一句就多一条查询向量，下一问整个重建），最多 5 个、满了全清。
        # 现在快照按不带条数的键复用（索引每次用之前核，见 Snapshot._still_good）；那套记账照旧留着：以前会重建的那一刻，把记在索引上的东西清掉。
        count = self.store.vector_count(self.vector_fp) if self.vector_fp else 0
        mark = (key, count)
        renew = mark not in self._seen
        if renew and len(self._seen) > 4:
            self._seen.clear()
            for k in [k for k in list(self._snaps) if k != key]:
                self._snaps.pop(k, None)
        snap = self._snaps.get(key)
        if snap is not None and snap.cache is not cache:           # 删除以前建的
            self._snaps.pop(key, None)
            snap = None
        if snap is None:
            snap = Snapshot(self, cut, ex, cache)
            snap._vec_seen = count
            if not self._register(key, snap, cache):      # 建的时候正好有删除：这份不留
                return snap
        else:
            snap.taken(count, renew)
        self._seen.add(mark)
        return snap

    def _register(self, key, snap, cache):
        """把快照放进缓存。「缓存还有效吗」和「放进去」在删除清理用的那把锁里一起做：清理要么在前（这里看得出来，不放），要么在后（把它清掉）。
        桶的世代还要和库里最新的对一次：清理跑完以后，旧世代的桶可能又被新建出来。在外层事务里读到的不一定是最新提交，这种时候不放。"""
        with LC.lock:
            if LC.current(getattr(self.store, "path", None)) is not cache:
                return False
            with self.store._gate():
                if self.store.conn.in_transaction or self.store.read_epoch() != cache.epoch:
                    return False
            self._snaps[key] = snap
            return True

    def _check_cursor_exclusion(self, d, pos):
        """续读游标里还没交的材料（从 pos 起的各条）碰上现在要排除的消息：旧游标不能绕过新的排除规则，要求重新查询，不悄悄重算剩下的页。"""
        if not self.exclude:
            return
        bad = [ch["msg_id"] for ch in d["chunks"][pos:] if ch["msg_id"] in self.exclude]
        if bad:
            raise CursorExcluded("续读游标里还没交的材料有 %d 条属于现在这一轮，不能继续用这个游标；请重新查询" % len(bad))

    def _check_relevance_cursor(self, data):
        """旧检索游标没有候选资格/来源绑定，不能绕过新门槛继续交材料。主动按编号读取不走此门。相关度下限关着（旧参照）时不查。"""
        if not self.cfg.relevance_floor:
            return
        if data.get("relevance_checked") is not True or any(not ch.get("retrieval_reason") for ch in data["chunks"]):
            raise BadCursor("这个检索游标没有相关度资格与来源绑定，请重新调用 recall 查询")

    def partial(self):
        return self.cfg.retrieval == "hybrid" and getattr(self.cfg, "vector_fallback", "strict") == "partial"

    def blocked_reason(self):
        """partial 模式下，整次读取都只用关键词的原因：向量服务的编码身份和配置里的对不上（identity_drift，补算的轻探发现的）。没有就是 None。"""
        if not self.partial() or not self.vector_fp:
            return None
        try:
            v = self.store.meta_get("vec_service")
            d = json.loads(v) if v else None
        except (ValueError, TypeError):
            return None
        if isinstance(d, dict) and d.get("state") == "drift" and d.get("fp") == self.vector_fp:
            return "identity_drift"
        return None

    def relevance_policy(self):
        if self.cfg.retrieval == "hybrid" and not self.vector_fp:
            raise VectorIdentityMismatch("混合模式需要配置向量的编码身份（vector_identity），现在没有")
        if not self.cfg.relevance_floor:
            return RL.off_status()
        if self.cfg.retrieval != "hybrid":
            return RL.keyword_status()
        identity = self.store.identity(self.vector_fp) if self.vector_fp else None
        return RL.resolve(identity, self.vector_fp, prompt=RK.query_prefix(identity) if self.finding.prefix else "")   # 实际带的是哪一版检索提示

    def embedder(self, cache=None):
        if self.cfg.retrieval != "hybrid" or self.relevance_policy()["status"] == "uncalibrated":
            return None
        if not self.vector_fp:
            raise VectorIdentityMismatch("混合模式需要配置向量的编码身份（vector_identity），现在没有")
        if self.partial():
            if self.blocked_reason():
                return None
            return RT.PartialCacheEmbedder(self.store, self.vector_fp, cache)
        return RT.CacheEmbedder(self.store, self.vector_fp, cache)

    def make_index(self, snap):
        """快照的索引：partial 模式下被拦住（identity_drift）就整次降成关键词，并带上原因。"""
        return RT.Index(snap.anchors, self.embedder(snap.cache), degraded=self.blocked_reason() if self.partial() else None, relevance_policy=self.relevance_policy(), tokens=snap.cache,
                        finding=self.finding, messages=snap.by_id, today=self.today)

    def _prepare_query_vector(self, query):
        """给查询算向量（缓存里没有才去连服务）。strict：出错照旧往外抛。partial：连不上、被拒、回应坏了都不报错，返回原因（service_down／query_vector_unavailable），这一次只用关键词。"""
        if self.cfg.retrieval == "hybrid" and self.relevance_policy()["status"] == "uncalibrated":
            return "semantic_uncalibrated"
        if self.cfg.retrieval == "hybrid" and self.embed_client is not None:
            from . import vectors as VX
            if not self.partial():
                VX.ensure_query_vectors(self.store, self.store.identity(self.vector_fp), [self.query_text(query)], self.embed_client)
                return None
            if self.blocked_reason():
                return None
            try:
                VX.ensure_query_vectors(self.store, self.store.identity(self.vector_fp), [self.query_text(query)], self.embed_client, keep_first=True)
            except VX.ServiceDown as e:
                return VX.down_reason(e)
            except VX.ProviderError:
                return "query_vector_unavailable"
        return None

    def _note_retrieval(self, idx, qreason):
        if self.cfg.retrieval != "hybrid":
            return None
        info = idx.info(qreason)
        self.retrieval_log.append(info)
        return info

    # ---------------------------------------------------------------- 参照档选料
    def select(self, query, total_budget=None, first_budget=None, cut=None):
        """参照档选料。返回 {"cut","snapshot","pack","selected"（按时间排的消息行）,"material"（编码后）}。没有可见原话或没有命中就是空选。"""
        query = redact_query(query)
        snap = self.snapshot(cut)
        total, first = self.cfg.read_budgets(total_budget, first_budget)
        qreason = self._prepare_query_vector(query)
        idx = snap.index()
        table, hits = idx.candidates(query)
        info = self._note_retrieval(idx, qreason)
        if not hits:
            return dict({"cut": snap.cut, "snapshot": snap, "pack": None, "selected": [], "material": None, "hits": hits, "table": table}, **({"retrieval": info} if info else {}))
        tmap, m2o = snap.maps()
        sidx = PK.SessionIndex(snap.rows)
        def pack(total, first):
            return PK.pack_reference(hits, sidx, snap.by_id, self.mp, tmap, m2o, snap.visible, idx.searcher(), query, first_budget=first, total_budget=total,
                                     nbr=self.cfg.neighbors, cap=self.cfg.pool_cap, ruler=self.cfg.ruler_version, provenance=idx.last_provenance if idx.provenance_on else None)
        pk = pack(total, first)
        if not pk["最终"]["选中"] and self.cfg.relaxable_budget(total_budget, total):       # 有相关候选、第一条整条就装不下：不带 budget 时自动放宽到 total_budget 再选一次
            total, first = self.cfg.read_budgets(self.cfg.total_budget)
            pk = pack(total, first)
        fin = pk["最终"]
        sel = sorted((pk["rows_by_id"][m] for m in fin["选中"]), key=lambda r: r["seq"])
        return dict({"cut": snap.cut, "snapshot": snap, "pack": pk, "selected": sel, "material": fin["材料"], "hits": hits, "table": table, "budget_total": total}, **({"retrieval": info} if info else {}))

    def select_multi(self, query, keywords=None, total_budget=None, first_budget=None, cut=None):
        """参照档选料加可选关键词（第二段）。没有有效的补充关键词时就是 select 本身。见 multi.select_multi。"""
        from . import multi
        if isinstance(query, str):
            query = redact_query(query)
        if isinstance(keywords, (list, tuple)):
            keywords = [redact_query(k) if isinstance(k, str) else k for k in keywords]
        return multi.select_multi(self, query, keywords, total_budget, first_budget, cut)

    def directory(self, cut=None, limit=2000):
        """主线目录（第二段，「只给目录」模式用）。见 directory.build_directory。没有主线、或上限小到连开头和结尾都放不下时返回 None。"""
        from . import directory
        return directory.build_directory(self, cut, limit)

    # ---------------------------------------------------------------- 分页渲染
    def _render_page(self, chunks, pos, off, last_key, first_page, limit_chars):
        """从 (pos, off) 起装一页：按消息装，一条消息放不下整条就按码点切。返回 (text, delivered, new_pos, new_off, new_last_key)。"""
        lines, delivered = [], []
        used = 0
        if first_page:
            lines += [OPENING, "【原文】"]
            used += len(OPENING) + len("【原文】") + 2
        i, o = pos, off
        while i < len(chunks):
            ch = chunks[i]
            enc = self.mp.encode(ch["content"])
            key = (ch["session_id"], ch["date"] or PK.NONE_DATE)
            head = []
            if key != last_key:
                head.append("会话 %s｜%s" % key)
            prefix = RL.quote_prefix(ch, PK.ROLE_CN[ch["role"]])
            room = limit_chars - used - sum(len(h) + 1 for h in head) - len(prefix) - 1
            rest = enc[o:]
            if room <= 0 and delivered:
                break
            take = rest if len(rest) <= room else rest[:max(1, room)]
            lines += head
            cont = o > 0
            lines.append(prefix + ("（续）" if cont else "") + take)
            used += sum(len(h) + 1 for h in head) + len(prefix) + len(take) + 1 + (3 if cont else 0)
            delivered.append({"msg_id": ch["msg_id"], "start": o, "end": o + len(take)})
            last_key = key
            if len(take) < len(rest):
                o += len(take)
                break
            i, o = i + 1, 0
            if used >= limit_chars:
                break
        return "\n".join(lines), delivered, i, o, last_key

    @staticmethod
    def _split_token(token):
        try:
            cid, pos, off = token.split(":")
            return cid, int(pos), int(off)
        except (ValueError, AttributeError):
            raise BadCursor("续读游标的格式不对：%r" % (token,))

    def recall(self, query, budget=None, cursor=None, cut=None, limit_chars=None):
        """查记忆（参照档）。第一次调用定下这份结果（工作区、截点、索引版本、查询和取材配置、选中的有序原话），存在库里不再改；
        游标＝「结果编号:下一页的起点」，用同一个游标重取得到同一页，不会换成最新截点。只记本页实际交出的。"""
        from . import ranked_pages as RP
        if cursor is not None:
            self._sync()                                             # 续读不一定建快照：删过东西的话，缓存在这里就丢
        if self.cfg.recall_ranked_pages:
            if cursor is not None:
                return RP.next_page(self, cursor, limit=limit_chars)
            if not isinstance(query, str) or not query.strip():
                raise ValueError("问题不能是空的")
            return RP.first(self, self.select(query, total_budget=budget, cut=cut), limit=limit_chars, query=redact_query(query))
        limit = limit_chars or self.cfg.page_chars_cap()
        if cursor is not None:
            cid, pos, off = self._split_token(cursor)
            cur = self.store.get_cursor(cid)
            if cur is None or cur["ns"] != self.ns or cur["kind"] != "recall":
                raise BadCursor("续读游标不存在，或不属于这个工作区的 recall：%s" % cursor)
            d = cur["data"]
            RP.validate(self, d, limit=limit_chars)
            limit = d["page_limit"]["chars"]
            self._check_relevance_cursor(d)
            if pos >= len(d["chunks"]) or off > len(d["chunks"][pos]["content"]):
                raise BadCursor("续读游标指到的位置不在这份结果里")
            self._check_cursor_exclusion(d, pos)
        else:
            if not isinstance(query, str) or not query.strip():
                raise ValueError("问题不能是空的")
            query = redact_query(query)
            sel = self.select(query, total_budget=budget, cut=cut)
            snap = sel["snapshot"]
            chunks = [_chunk(r) for r in sel["selected"]]
            d = {"query": query, "cut": snap.cut, "chunks": chunks, "delivered": {}, "budget": budget, "exclude": sorted(snap.excluded), "relevance_checked": True,
                 "config": {"retrieval": self.cfg.retrieval, "first_budget": self.cfg.first_budget, "total_budget": self.cfg.total_budget, "pool_cap": self.cfg.pool_cap,
                            "neighbors": self.cfg.neighbors, "index_version": self.index_version}}
            RP.bind(self, d, limit=limit)
            cid = uuid.uuid4().hex[:16]
            pos, off = 0, 0
            if not chunks:
                err = RP.oversize_empty(self, sel)
                if err is not None:
                    raise err
                self.store.put_cursor(cid, self.ns, "recall", self.clock() if self.clock else None, d, snap.del_ver)
                return {"cursor": None, "has_more": False, "text": "（没有找到相关记录）", "delivered": [], "cut": snap.cut, "selected_total": 0,
                        "stop_reason": "no_hits", "config": d["config"]}
            self.store.put_cursor(cid, self.ns, "recall", self.clock() if self.clock else None, d, snap.del_ver)
        first_page = (pos == 0 and off == 0)
        prev = d["chunks"][pos - 1 if off == 0 else pos] if (pos > 0 or off > 0) else None
        last_key = (prev["session_id"], prev["date"] or PK.NONE_DATE) if prev else None
        text, delivered, npos, noff, _lk = self._render_page(d["chunks"], pos, off, last_key, first_page, limit)
        d["delivered"]["%d:%d" % (pos, off)] = delivered            # 同一页重取覆盖同一个键，不重复登记
        self.store.update_cursor(cid, d)
        more = npos < len(d["chunks"])
        return {"cursor": "%s:%d:%d" % (cid, npos, noff) if more else None, "has_more": more, "text": text, "delivered": delivered, "cut": d["cut"],
                "selected_total": len(d["chunks"]), "config": d["config"]}

    # ---------------------------------------------------------------- get_messages
    def get_messages(self, ids=None, before=0, after=0, cursor=None, cut=None, encode=True, page_tokens=None):
        """按编号取原话，每页最多 get_messages_page_tokens 估算词元；放不下的条按码点切、给截断标志和游标。游标＝「结果编号:下一页的起点」，绑定消息身份、原话版本（指纹）、截点、码点范围。"""
        ruler = self.cfg.ruler_version
        limit = page_tokens or self.cfg.get_messages_page_tokens          # page_tokens：第二段按宿主单位核最终返回时缩小一页用；不给就是配置里的值
        if cursor is not None:
            self._sync()
            cid, pos, off = self._split_token(cursor)
            cur = self.store.get_cursor(cid)
            if cur is None or cur["ns"] != self.ns or cur["kind"] != "get_messages":
                raise BadCursor("续读游标不存在，或不属于这个工作区的 get_messages：%s" % cursor)
            d = cur["data"]
            if d.get("origin") == "note":
                self._check_relevance_cursor(d)
            if d.get("ruler") != self.cfg.ruler_version:                 # 游标记着分页时用的尺子版本：对不上、或旧游标没有这一项，明确拒绝，不静默换页界
                raise BadCursor("这个续读游标是按别的估算尺子分的页（游标尺子 %r，现在 %r），页界会变：请重新查（用消息编号重新调用 get_messages）" % (d.get("ruler"), self.cfg.ruler_version))
            if pos >= len(d["chunks"]) or off > len(d["chunks"][pos]["content"]):
                raise BadCursor("续读游标指到的位置不在这份结果里")
            self._check_cursor_exclusion(d, pos)
            for ch in d["chunks"]:                                   # 原话变了（指纹不同）就拒绝
                r = self.store.message_row(self.ns, ch["msg_id"])
                if r is None or r["fingerprint"] != ch["fingerprint"]:
                    raise BadCursor("游标绑定的原话 %s 的版本变了或不存在" % ch["msg_id"])
        else:
            if not ids:
                raise ValueError("要给消息编号")
            snap = self.snapshot(cut)
            chosen = []
            for mid in ids:
                row = self.store.message_row(self.ns, mid)
                if row is None:
                    raise NotFound("没有这条消息：%r" % (mid,))
                if mid in snap.excluded:
                    raise ExcludedThisTurn("消息 %r 属于当前这一轮，不作为历史交出" % (mid,))
                if mid not in snap.visible:
                    raise NotVisible("消息 %r 不在这次读取的截点里（%s），暂时不交" % (mid, "比截点的原话上界更晚入库" if CU.is_v2(snap.cut) else "所属的步在截点之后才结束"))
                chosen.append(mid)
            sidx = PK.SessionIndex(snap.rows)
            want = []
            for mid in chosen:
                sid, i = sidx.pos[mid]
                lst = sidx.by_session[sid]
                for j in range(max(0, i - before), min(len(lst), i + after + 1)):
                    if lst[j] not in want:
                        want.append(lst[j])
            want.sort(key=lambda m: snap.by_id[m]["seq"])
            chunks = [_chunk(snap.by_id[m]) for m in want]
            d = {"cut": snap.cut, "chunks": chunks, "exclude": sorted(snap.excluded), "ruler": self.cfg.ruler_version}
            cid = uuid.uuid4().hex[:16]
            pos, off = 0, 0
            self.store.put_cursor(cid, self.ns, "get_messages", self.clock() if self.clock else None, d, snap.del_ver)
        out, used, i, o = [], 0, pos, off
        while i < len(d["chunks"]):
            ch = d["chunks"][i]
            text = self.mp.encode(ch["content"]) if encode else ch["content"]
            rest = text[o:]
            head = RL.quote_prefix(ch, PK.ROLE_CN[ch["role"]])
            cost = est_tokens_line(head + rest, ruler)
            if used + cost <= limit:
                out.append(_mark({"msg_id": ch["msg_id"], "role": ch["role"], "session_id": ch["session_id"], "date": ch["date"], "text": rest, "range": [o, len(text)], "truncated": False}, ch))
                used += cost
                i, o = i + 1, 0
                continue
            room = limit - used
            if room <= est_tokens_line(head, ruler):
                if out:
                    break
                room = est_tokens_line(head, ruler) + 1
            lo, hi = 1, len(rest)
            while lo < hi:                                         # 二分：最长的、估算词元不超过 room 的前缀（至少一个字符，免得死循环）
                mid = (lo + hi + 1) // 2
                if est_tokens_line(head + rest[:mid], ruler) <= room:
                    lo = mid
                else:
                    hi = mid - 1
            n = lo
            out.append(_mark({"msg_id": ch["msg_id"], "role": ch["role"], "session_id": ch["session_id"], "date": ch["date"], "text": rest[:n], "range": [o, o + n], "truncated": True}, ch))
            o += n
            used += est_tokens_line(head + rest[:n], ruler)
            break
        more = i < len(d["chunks"])
        return {"messages": out, "truncated": more, "cursor": "%s:%d:%d" % (cid, i, o) if more else None, "cut": d["cut"], "encoded": bool(encode)}

    # ---------------------------------------------------------------- attachments
    def attachments(self, message_id, cut=None):
        snap = self.snapshot(cut)
        row = self.store.message_row(self.ns, message_id)
        if row is None:
            raise NotFound("没有这条消息：%r" % (message_id,))
        if message_id in snap.excluded:
            raise ExcludedThisTurn("消息 %r 属于当前这一轮，不作为历史交出" % (message_id,))
        if message_id not in snap.visible:
            raise NotVisible("消息 %r 不在这次读取的截点里（%s）" % (message_id, "比截点的原话上界更晚入库" if CU.is_v2(snap.cut) else "所属的步在截点之后才结束"))
        st = snap.state
        sents = [s for s in st["tables"]["sentences"] if s["msg_id"] == message_id]
        by_sent = {}
        for a in st["tables"]["attachments"]:
            by_sent.setdefault(a["sentence_id"], []).append(a)
        nm, tt = LV.names(st), LV.titles(st)
        occ_th = LS.occasion_thread(st)
        out = []
        for s in sorted(sents, key=lambda s: s["start"]):
            atts = []
            for a in by_sent.get(s["sentence_id"], []):
                d = {"kind": a["kind"], "target": a["target_id"], "confidence": a["confidence"], "candidates": list(a["candidates"]), "reason": a["reason"]}
                if a["kind"] == "occasion":
                    d["thread"] = occ_th.get(a["target_id"])
                    d["thread_name"] = nm.get(d["thread"])
                    d["occasion_title"] = tt.get(a["target_id"])
                elif a["kind"] in ("thread_summary", "thread_pending"):
                    d["thread_name"] = nm.get(a["target_id"])
                atts.append(d)
            out.append({"sentence_id": s["sentence_id"], "range": [s["start"], s["end"]], "text": s["text"], "role": s["role"], "attachments": atts})
        org = message_org_state(st, row)                      # 步的状态也按这个截点说，不读实时的 get_step
        if not self.cfg.organize and org["state"] in ("no_receipt_in_cut", "long_not_organized"):
            org = dict(org, text=OFF_TEXT)                    # 整理关着：没有整理结果就说「整理已关」，不说「尚无整理结果」
        step = {"step_id": org["step_id"], "state": org["state"]} if org["step_id"] else None       # 这一步在这个截点里已经有收据才算数；没有就不说它（封步本身不是截点里的事实）
        return {"message_id": message_id, "role": row["role"], "session_id": row["session_id"], "message_fingerprint": row["fingerprint"], "step": step,
                "cut": snap.cut, "sentences": out, "organization": org, "note": None if org["state"] == "processed" else org["text"]}


def _chunk(r):
    ch = {"msg_id": r["msg_id"], "session_id": r["session_id"], "date": r["date"], "role": r["role"], "content": r["content"], "fingerprint": r["fingerprint"]}
    if r.get("redacted"):                                                  # 挡掉过密钥的原话：读取输出里标「挡掉 N 处」；没挡过的字节不变
        ch["redacted"] = r["redacted"]
    if r.get("retrieval_reason"):
        ch["retrieval_reason"] = dict(r["retrieval_reason"])
    if r.get("unorganized"):
        ch["unorganized"] = True
    return ch


def _mark(out, ch):
    if ch.get("unorganized"):
        out["unorganized"] = True
    if ch.get("retrieval_reason"):
        out["retrieval_reason"] = dict(ch["retrieval_reason"])
    if ch.get("redacted"):
        out["redacted"] = ch["redacted"]
    return out


OFF_TEXT = "整理已关，这条消息没有整理结果"
ORG_TEXTS = {
    "no_receipt_in_cut": "本截点尚无整理结果（所属的步的收据还没进这个截点）",
    "processed": "已处理",
    "processed_no_attach": "已处理，本条无挂接",
    "abandoned": "所属的步在本截点已整理放弃，没有挂接",
    "skipped_long": "超长跳过：这一步的消息都是超长条，不送去整理，只存全文和检索",
    "long_not_organized": "超长条不整理，只存全文和检索",
}


def message_org_state(state, row):
    """一条消息在某个截点上的整理状态（只看这个截点里的收据和挂接，不读实时的步状态）。
    状态：no_receipt_in_cut（收据还没进截点）、processed（已处理，有挂接）、processed_no_attach（已处理，本条无挂接）、
    abandoned（整理放弃）、skipped_long（整步超长跳过）、long_not_organized（超长条不整理）。超长跳过和整理放弃分开说。"""
    tables = state["tables"]
    sid = row.get("step_id")
    rc = None
    if sid:
        for r in tables["receipts"]:
            if r.get("step_id") == sid and (r["kind"] == "step" or r.get("op") in ("abandon_step", "skip_step")):
                rc = r
                break
    if rc is not None and rc["kind"] == "op" and rc.get("op") == "skip_step":
        code = "skipped_long"
    elif row.get("is_long"):
        code = "long_not_organized"
    elif rc is None:
        code = "no_receipt_in_cut"
    elif rc["kind"] == "op":
        code = "abandoned"
    else:
        sids = {s["sentence_id"] for s in tables["sentences"] if s["msg_id"] == row["msg_id"]}
        code = "processed" if any(a["sentence_id"] in sids for a in tables["attachments"]) else "processed_no_attach"
    return {"state": code, "text": ORG_TEXTS[code], "step_id": rc["step_id"] if rc else None, "receipt_commit_seq": rc["commit_seq"] if rc else None}
