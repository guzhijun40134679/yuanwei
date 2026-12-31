"""找料提速：结果逐位不变；自己的查询向量不再让快照作废；向量矩阵和切词的进程内缓存不留删掉的东西；多线程不串。"""
import gc
import math
import os
import random
import subprocess
import sys
import threading
import types
import weakref
from collections import Counter
from fractions import Fraction

import pytest

from helpers import Scripted, Clock
from helpers2 import IDENT, fill
from yuanwei import Config, Memory
from yuanwei import loadcache as LC
from yuanwei import rank as RK
from yuanwei import reader as RD
from yuanwei import retrieve as RT
from yuanwei import vectors as VX
from yuanwei.deletion import DeletionService, legacy_conv_id
from yuanwei.errors import MissingVector

np = pytest.importorskip("numpy")

SRC = os.path.join(os.path.dirname(__file__), "..", "src")
CANARY = "zzqxcanary"
DOOMED = "海边暗号 %s 只在这段对话里说过" % CANARY
TEXTS_S1 = [DOOMED, "今天去了海边捡贝壳", "晚上吃了烤鱼，味道很好", "下周要开会讨论预算"]
TEXTS_S2 = ["周末爬山看日出", "预算批下来了，海边的行程照旧", "新买的相机很好用", "cherry pie recipe for the weekend"]
DOOMED_VEC = [9.0, -7.0, 3.0, 1.0]


@pytest.fixture(autouse=True)
def _fresh_cache(calibrated_test_vectors):
    LC.drop()
    yield
    LC.drop()


def vec(text):
    if CANARY in text and "只在这段" in text:
        return list(DOOMED_VEC)
    r = random.Random(VX.text_key(text))
    return [r.uniform(-1, 1) for _ in range(4)]


class Client:
    def __init__(self):
        self.down = False

    def embed_batch(self, texts):
        if self.down:
            raise VX.ServiceDown("关了")
        return [vec(t) for t in texts]


def open_mem(tmp_path, name="s.sqlite", **cfg):
    return Memory.open(str(tmp_path / name), "w", config=Config(retrieval="hybrid", index_version=2, **cfg), provider=Scripted("skip"), clock=Clock(),
                       vector_identity=IDENT, embed_client=Client())


def add_vectors(mem, texts=None):
    """给（指定的或全部）锚点登记向量。"""
    rows = [r[0] for r in mem.store.conn.execute("SELECT text FROM anchors").fetchall()]
    rows = rows if texts is None else [t for t in rows if any(x in t for x in texts)]
    VX.register(mem.store, IDENT, {t: vec(t) for t in rows})


def world(tmp_path, vectors=True, **cfg):
    mem = open_mem(tmp_path, **cfg)
    fill(mem, "S1", TEXTS_S1)
    fill(mem, "S2", TEXTS_S2, date="2027-03-01")
    if vectors:
        add_vectors(mem)
    return mem


def answer(mem, q):
    """一次读取里决定「交出什么」的全部东西。"""
    r = mem._reader.select(q)
    idx = r["snapshot"].index()
    table, hits = idx.candidates(q)
    return repr((r["table"], r["hits"], table, hits, sorted((k, sorted(v.items())) for k, v in idx.last_provenance.items()),
                 idx.rank(q), [x["msg_id"] for x in r["selected"]], r["material"], r.get("retrieval")))


def cold(mem, q):
    """什么缓存都不带的对照：同一个库重新打开。"""
    LC.drop()
    other = open_mem(__import__("pathlib").Path(mem.db_path).parent, **{"vector_fallback": mem.cfg.vector_fallback})
    try:
        return answer(other, q)
    finally:
        other.close()


def kept_matrices(*mems):
    """这几个库现在留着的矩阵。只看自己的库：别的测试留下的后台线程也在读它们自己的库，进程级的缓存里会有别人的。"""
    return [m for x in mems if x.db_path in LC._buckets for m, _rows in LC._buckets[x.db_path].matrices.values()]


@pytest.fixture
def builds(monkeypatch, tmp_path):
    """数建了几次索引。只数这条测试自己的库（补丁是全进程的，别的测试留下的后台线程也会建索引）。"""
    seen = []
    orig = RD.Reader.make_index

    def make(self, snap):
        if str(self.store.path).startswith(str(tmp_path)):
            seen.append(snap)
        return orig(self, snap)
    monkeypatch.setattr(RD.Reader, "make_index", make)
    return seen


# ---------------------------------------------------------------- 排名件逐位相同
def ref_rrf(kw, ve):
    score = {}
    for rank, (n, _) in enumerate(kw, 1):
        score[n] = score.get(n, Fraction(0)) + Fraction(1, 60 + rank)
    for rank, (n, _) in enumerate(ve, 1):
        score[n] = score.get(n, Fraction(0)) + Fraction(1, 60 + rank)
    return sorted(score.items(), key=lambda x: (-x[1], -x[0]))


def test_rrf_merge_is_exactly_the_plain_sum_including_exact_ties():
    rnd = random.Random(7)
    ties = 0
    for case in range(400):
        pool = list(range(rnd.randint(1, 400)))
        kw = [(n, 0.0) for n in rnd.sample(pool, rnd.randint(0, len(pool)))]
        ve = [(n, 0.0) for n in rnd.sample(pool, rnd.randint(0, min(50, len(pool))))]
        got, want = RK.rrf_merge(kw, ve), ref_rrf(kw, ve)
        assert got == want and [type(s) for _n, s in got] == [Fraction] * len(got), case
        ties += len(want) - len({s for _n, s in want})
    assert ties > 0
    # 同分而编号一大一小：两路都在的一行（1/61+1/61）对上……编号大的在前
    assert RK.rrf_merge([(1, 0), (2, 0)], [(2, 0), (1, 0)]) == ref_rrf([(1, 0), (2, 0)], [(2, 0), (1, 0)])
    assert RK.rrf_merge([(1, 0)], [(2, 0)]) == ref_rrf([(1, 0)], [(2, 0)]) == [(2, Fraction(1, 61)), (1, Fraction(1, 61))]
    assert RK.rrf_merge([(3, 0), (3, 0)], [(3, 0)]) == ref_rrf([(3, 0), (3, 0)], [(3, 0)])


def ref_bm25(pool, q_text):
    """改之前的 bm25_rank 原样抄一份（不走缓存那条路的任何函数）。"""
    n = len(pool)
    doc_tf, dls, df = [], [], Counter()
    for r in pool:
        toks = RK.tokenize(r.doc)
        tf = Counter(toks)
        doc_tf.append(tf)
        dls.append(len(toks))
        for t in tf:
            df[t] += 1
    avgdl = sum(dls) / n
    qterms = list(dict.fromkeys(RK.tokenize(q_text)))
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in qterms if df[t] > 0}
    scored = []
    for r, tf, dl in zip(pool, doc_tf, dls):
        s = 0.0
        for t in qterms:
            f = tf.get(t, 0)
            if f == 0:
                continue
            s += idf[t] * f * (1.2 + 1) / (f + 1.2 * (1 - 0.75 + 0.75 * dl / avgdl))
        if s > 0:
            scored.append((r.num, s))
    scored.sort(key=lambda x: (-x[1], -x[0]))
    return scored


def test_bm25_with_the_token_cache_gives_the_same_floats():
    class Row:
        def __init__(self, num, doc):
            self.num, self.doc = num, doc
    rnd = random.Random(3)
    words = ["海边", "贝壳", "预算", "相机", "cherry", "pie", "（助手问）", "（用户选）", "Ａ１", " ", "，"]
    pool = [Row(i, "".join(rnd.choice(words) for _ in range(rnd.randint(0, 12)))) for i in range(300)]
    bucket = LC.Bucket(("x",))
    stats = RK.pool_stats(pool, bucket)
    for q in ["海边贝壳", "cherry pie 预算", "没有的词", "", "相机相机 A1"]:
        want = ref_bm25(pool, q)
        assert RK.bm25_rank(pool, q) == want
        assert RK.bm25_rank(pool, q, cache=bucket) == want == RK.bm25_rank(pool, q, stats=stats) == RK.bm25_rank(pool, q, cache=bucket)
    assert bucket.terms and RK.bm25_rank(pool, "海边贝壳")
    assert any(c > 1 for tf, _n in bucket.terms.values() for c in tf.values())        # 有重复词的行在里面


# ---------------------------------------------------------------- 向量矩阵
def plain_matrix(store, fp, texts):
    keys = [VX.text_key(t) for t in texts]
    got = store.get_vectors(fp, set(keys))
    return RK.l2_normalize(np.asarray([got[k] for k in keys], dtype=float))


def test_doc_matrix_is_bit_identical_fresh_and_patched_and_reads_only_the_new_rows(tmp_path, monkeypatch):
    mem = open_mem(tmp_path)
    fp = mem.vector_fp
    texts = ["句子 %d" % i for i in range(1300)]
    rnd = random.Random(1)
    VX.register(mem.store, IDENT, {t: [rnd.uniform(-3, 3) * 10 ** rnd.randint(-3, 3) for _ in range(4)] for t in texts})
    asked = []
    orig = mem.store.vector_blobs
    monkeypatch.setattr(mem.store, "vector_blobs", lambda f, shas: (asked.extend(shas), orig(f, shas))[1])
    bucket = mem._reader._sync()
    first = texts[:1200] + texts[5:9] + [texts[0]]                     # 有重复的文字
    a = RT.CacheEmbedder(mem.store, fp, bucket).doc_matrix(first)
    assert a.tobytes() == plain_matrix(mem.store, fp, first).tobytes() and fp in bucket.matrices and not a.flags.writeable
    del asked[:]
    second = list(reversed(texts[3:])) + [texts[7]]
    b = RT.CacheEmbedder(mem.store, fp, bucket).doc_matrix(second)
    assert b.tobytes() == plain_matrix(mem.store, fp, second).tobytes()
    assert sorted(asked) == sorted(VX.text_key(t) for t in texts[1200:])          # 只从库里补没有的
    raw = RT.CacheEmbedder(mem.store, fp).embed(first)
    assert raw.tobytes() == np.asarray([mem.store.get_vectors(fp, {VX.text_key(t)})[VX.text_key(t)] for t in first], dtype=float).tobytes()


def test_a_removed_or_replaced_row_throws_the_kept_matrix_away(tmp_path):
    mem = open_mem(tmp_path)
    fp = mem.vector_fp
    texts = ["甲", "乙", "丙"]
    VX.register(mem.store, IDENT, {t: vec(t) for t in texts})
    bucket = mem._reader._sync()
    RT.CacheEmbedder(mem.store, fp, bucket).doc_matrix(texts)
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha=?", (VX.text_key("甲"),))
    mem.store.put_vectors(fp, {VX.text_key("甲"): [0.5, 0.5, 0.5, 0.25]})          # 同一个键，换了值
    got = RT.CacheEmbedder(mem.store, fp, bucket).doc_matrix(texts)
    assert got.tobytes() == plain_matrix(mem.store, fp, texts).tobytes()
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha=?", (VX.text_key("丙"),))
    with pytest.raises(MissingVector):
        RT.CacheEmbedder(mem.store, fp, bucket).doc_matrix(texts)
    assert fp not in bucket.matrices


def test_missing_vectors_are_reported_in_the_same_words_as_before(tmp_path):
    mem = open_mem(tmp_path)
    VX.register(mem.store, IDENT, {"有": vec("有")})
    texts = ["有", "缺一", "缺二", "缺一"]
    with pytest.raises(MissingVector) as e:
        RT.CacheEmbedder(mem.store, mem.vector_fp).doc_matrix(texts)
    assert str(e.value) == "缺向量：2 条文字在缓存里没有（不退回关键词、不退回假向量、不联网），例如 '缺一'"
    assert RT.CacheEmbedder(mem.store, mem.vector_fp).have(texts) == [True, False, False, False]


def test_over_the_limit_nothing_is_kept_and_the_answer_is_the_same(tmp_path, monkeypatch):
    mem = world(tmp_path)
    want = answer(mem, "海边的预算")
    assert kept_matrices(mem)
    LC.drop()
    mem._reader._snaps.clear()
    monkeypatch.setattr(LC, "MATRIX_LIMIT", 100)
    assert answer(mem, "海边的预算") == want
    assert not kept_matrices(mem)


def test_the_limit_counts_the_matrices_of_all_libraries_together(tmp_path, monkeypatch):
    one = world(tmp_path)
    (tmp_path / "b").mkdir()
    two = world(tmp_path / "b")
    answer(one, "海边")
    size = LC._buckets[one.db_path].matrices[one.vector_fp][0].nbytes
    monkeypatch.setattr(LC, "MATRIX_LIMIT", size + size // 2)                     # 放得下一份，放不下两份
    LC.drop()
    one._reader._snaps.clear()
    answer(one, "海边")
    answer(two, "海边")
    assert [m.nbytes for m in kept_matrices(one, two)] == [size] and kept_matrices(two)


# ---------------------------------------------------------------- 快照复用
@pytest.mark.parametrize("fallback", ["strict", "partial"])
def test_new_query_vectors_do_not_rebuild_the_snapshot(tmp_path, builds, fallback):
    mem = world(tmp_path, vector_fallback=fallback)
    first = mem._reader.select("海边")["snapshot"]
    n = mem.store.vector_count(mem.vector_fp)
    got = {q: answer(mem, q) for q in ["预算定了吗", "相机", "cherry pie", "没人提过的事"]}
    assert mem.store.vector_count(mem.vector_fp) == n + 4                        # 四个新问题各添了一条查询向量
    assert mem._reader.snapshot() is first and len(builds) == 1
    for q, a in got.items():
        assert cold(mem, q) == a, q


def test_missing_sentences_rebuild_only_when_their_vectors_arrive(tmp_path, builds):
    mem = world(tmp_path, vectors=False, vector_fallback="partial")
    add_vectors(mem, ["海边", "预算"])
    a = answer(mem, "相机好用吗")
    assert '"hybrid_partial"' in repr(a).replace("'", '"')
    answer(mem, "爬山")                                                          # 只多了查询向量：不重建
    assert len(builds) == 1
    add_vectors(mem, ["相机"])
    b = answer(mem, "相机好用吗")
    assert len(builds) == 2 and b != a and b == cold(mem, "相机好用吗")


def test_a_question_that_is_itself_a_sentence_without_vector_is_picked_up(tmp_path, builds):
    mem = world(tmp_path, vectors=False, vector_fallback="partial")
    add_vectors(mem, ["海边"])
    answer(mem, "海边")
    sentence = mem.store.conn.execute("SELECT text FROM anchors WHERE text LIKE '%相机%'").fetchone()[0]
    a = answer(mem, sentence)                                                    # 问的这句和库里缺向量的一句一字不差
    assert a == cold(mem, sentence)


def test_from_no_vectors_at_all(tmp_path, builds):
    mem = world(tmp_path, vectors=False, vector_fallback="partial")
    assert "no_vectors_yet" in answer(mem, "海边")
    answer(mem, "预算")
    assert len(builds) == 1
    add_vectors(mem)
    assert answer(mem, "海边") == cold(mem, "海边")
    assert "no_vectors_yet" not in answer(mem, "海边")


def test_vectors_cleared_under_a_kept_snapshot_are_noticed(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    a = answer(mem, "海边的预算")
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha=?", (VX.text_key(mem.store.conn.execute("SELECT text FROM anchors WHERE text LIKE '%相机%'").fetchone()[0]),))
    answer(mem, "另一个问题")                                                     # 条数又加回去了（删一条、添一条查询向量）
    b = answer(mem, "海边的预算")
    assert b != a and "hybrid_partial" in b and b == cold(mem, "海边的预算")


def test_removing_the_last_row_is_noticed_although_count_and_rowid_come_back(tmp_path):
    """删掉最后一行、再添一行：条数和最大 rowid 都和原来一样（SQLite 会重用），照样得看出来。"""
    mem = world(tmp_path, vectors=False, vector_fallback="partial")
    add_vectors(mem, ["海边", "预算", "爬山", "烤鱼", "cherry", "新买的"])
    add_vectors(mem, ["相机"])
    for q in ("头一问", "第二问"):
        mem._reader._prepare_query_vector(q)
    answer(mem, "头一问")
    last = VX.text_key(mem.store.conn.execute("SELECT text FROM anchors WHERE text LIKE '%相机%' LIMIT 1").fetchone()[0])
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha IN (?, ?)", (last, VX.text_key("第二问")))
    VX.register(mem.store, IDENT, {"添一行甲": vec("添一行甲"), "添一行乙": vec("添一行乙")})
    assert answer(mem, "头一问") == cold(mem, "头一问")


def test_after_vectors_were_cleared_their_return_is_seen_even_when_the_count_comes_back(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    for q in ("甲问", "乙问"):
        mem._reader._prepare_query_vector(q)
    answer(mem, "甲问")
    text = mem.store.conn.execute("SELECT text FROM anchors WHERE text LIKE '%相机%' LIMIT 1").fetchone()[0]
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha=?", (VX.text_key(text),))
    assert "hybrid_partial" in answer(mem, "甲问")
    VX.register(mem.store, IDENT, {text: vec(text)})                             # 补回来，同时少一条查询向量：条数和刚才一样
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha=?", (VX.text_key("乙问"),))
    again = answer(mem, "甲问")
    assert "hybrid_partial" not in again and again == cold(mem, "甲问")


def test_a_label_left_on_the_index_goes_away_when_the_old_code_would_have_rebuilt(tmp_path, builds):
    """以前按（缓存键, 向量条数）存快照，超过 5 个全清；清了以后同一个问题拿到的是新索引，挂着的原因就没了。记账照旧。"""
    mem = world(tmp_path, vector_fallback="partial")
    answer(mem, "海边")
    mem._reader.embed_client.down = True
    assert mem._reader.select("服务关着时问的")["retrieval"]["used"] == "keyword_fallback"
    assert mem._reader.select("海边")["retrieval"]["used"] == "keyword_fallback"
    ids = [r[0] for r in mem.store.conn.execute("SELECT msg_id FROM messages ORDER BY seq").fetchall()]
    for i in range(5):                                                           # 五种不同的本轮排除：以前会把缓存挤满清掉
        mem._reader.scoped({ids[i]}).snapshot()
    assert mem._reader.select("海边")["retrieval"]["used"] == "hybrid"


def test_strict_still_reports_a_new_sentence_without_vector(tmp_path):
    mem = world(tmp_path)
    answer(mem, "海边")
    mem.record("h", "S3", "n1", "user", "刚刚新说的一句，还没有向量", time="2027-04-01")
    with pytest.raises(MissingVector):
        mem._reader.select("海边")
    add_vectors(mem)
    assert answer(mem, "海边") == cold(mem, "海边")


def test_the_reason_for_a_missing_query_vector_is_kept_exactly_as_long_as_before(tmp_path, builds):
    """以前：这个原因记在索引上，向量条数没变就还是同一个索引（下一问还带着它），条数变了换新索引。照旧，不顺手改。"""
    mem = world(tmp_path, vector_fallback="partial")
    answer(mem, "海边")
    mem._reader.embed_client.down = True
    assert mem._reader.select("服务关着时问的")["retrieval"]["used"] == "keyword_fallback"
    mem._reader.embed_client.down = False
    assert mem._reader.select("服务好了以后问的")["retrieval"]["used"] == "keyword_fallback"
    assert mem._reader.select("再问一句")["retrieval"]["used"] == "hybrid"
    assert len(builds) == 1


def test_new_messages_patch_the_kept_matrix_and_give_the_cold_answer(tmp_path, monkeypatch):
    mem = world(tmp_path, vector_fallback="partial")
    answer(mem, "海边的预算")
    for i, t in enumerate(["海边又去了一次", "预算又改了"]):
        mem.record("h", "S3", "n%d" % i, "user", t, time="2027-04-01")
    add_vectors(mem, ["又去了", "又改了"])
    asked = []
    orig = mem.store.vector_blobs
    monkeypatch.setattr(mem.store, "vector_blobs", lambda f, shas: (asked.extend(shas), orig(f, shas))[1])
    a = answer(mem, "海边的预算")
    assert len([k for k in asked if k != VX.text_key("海边的预算")]) == 2         # 文档向量只读了两条新句子（另一条是问题自己的）
    assert a == cold(mem, "海边的预算")


# ---------------------------------------------------------------- 删掉的东西不留在内存里
def reachable(*roots):
    """从这些对象顺着引用走得到的全部字符串和数组（不走进模块、类、函数、假服务、假模型）。"""
    seen, strs, arrays, stack = set(), [], [], list(roots)
    skip = (type, types.ModuleType, types.FunctionType, types.MethodType, Client, Scripted)
    while stack:
        o = stack.pop()
        if id(o) in seen or isinstance(o, skip):
            continue
        seen.add(id(o))
        if isinstance(o, (str, bytes)):
            strs.append(o if isinstance(o, str) else o.decode("utf-8", "replace"))
        elif isinstance(o, np.ndarray):
            arrays.append(o)
        else:
            stack.extend(gc.get_referents(o))
    return strs, arrays


def left_behind(mem):
    gc.collect()
    mine = [r for r in list(RD._READERS) if r.store.path == mem.db_path]
    strs, arrays = reachable(mem, LC._buckets.get(mem.db_path), *mine)
    doomed = np.asarray(DOOMED_VEC) / np.linalg.norm(DOOMED_VEC)
    vectors = [a for a in arrays if a.ndim >= 1 and a.shape[-1] == 4 and np.any(np.all(np.isclose(a.reshape(-1, 4), doomed), axis=1))]
    return [s for s in strs if CANARY in s], vectors


def warm(mem):
    q = "海边暗号"
    r = mem._reader.select(q)
    idx = r["snapshot"].index()
    idx.candidates(q)
    from yuanwei import note as NT
    NT.analyze(mem._reader, q, mem.cfg)
    text, vectors = left_behind(mem)
    assert text and vectors                                                      # 对照：删之前扫得到，扫描不是空转
    b = LC._buckets[mem.db_path]
    assert any(CANARY in k for k in b.terms) and CANARY in b.vocab and mem.vector_fp in b.matrices
    return [weakref.ref(x) for x in (r["snapshot"], idx, b.matrices[mem.vector_fp][0])]


def assert_gone(mem, refs):
    text, vectors = left_behind(mem)
    assert not text, text[:3]
    assert not vectors
    assert [r() for r in refs] == [None] * len(refs)


def test_delete_in_this_process_leaves_nothing_in_memory(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    refs = warm(mem)
    r = DeletionService(mem.db_path, config_dir=mem.config_dir, clock=mem.clock).delete_conversation(legacy_conv_id("h", "S1", ""))
    assert r.counts["messages"] == 4
    assert_gone(mem, refs)                                                       # 删完当场就没有，不用等下一次读
    mem._reader.select("海边")
    assert_gone(mem, refs)


DELETER = """
import sys
sys.path.insert(0, sys.argv[1])
from yuanwei.deletion import DeletionService, legacy_conv_id
r = DeletionService(sys.argv[2], config_dir=sys.argv[3]).delete_conversation(legacy_conv_id("h", "S1", ""))
print(r.counts["messages"])
"""


@pytest.mark.parametrize("how", ["recall", "old_cursor", "note"])
def test_delete_by_another_process_is_dropped_at_the_next_read(tmp_path, how):
    mem = world(tmp_path, vector_fallback="partial")
    ids = [r[0] for r in mem.store.conn.execute("SELECT msg_id FROM messages ORDER BY seq").fetchall()]
    cursor = mem._reader.get_messages(ids, page_tokens=30)["cursor"]
    assert cursor
    refs = warm(mem)
    out = subprocess.run([sys.executable, "-B", "-c", DELETER, SRC, mem.db_path, mem.config_dir], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "4", out.stderr
    if how == "recall":
        mem._reader.select("预算")
    elif how == "note":
        from yuanwei import note as NT
        NT.analyze(mem._reader, "预算", mem.cfg)
    else:
        from yuanwei.errors import HistoryDeleted
        with pytest.raises(HistoryDeleted):
            mem._reader.get_messages(cursor=cursor)
    assert_gone(mem, refs)


def test_pruning_other_identities_drops_the_caches(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    answer(mem, "海边")
    mat = weakref.ref(LC._buckets[mem.db_path].matrices[mem.vector_fp][0])
    DeletionService(mem.db_path, config_dir=mem.config_dir, clock=mem.clock).prune_vectors("0" * 64)
    gc.collect()
    assert mem.db_path not in LC._buckets and mat() is None and not mem._reader._snaps


def test_a_read_that_overlaps_a_delete_is_not_kept(tmp_path, monkeypatch):
    mem = world(tmp_path, vector_fallback="partial")
    orig = RD.Snapshot.__init__

    def init(self, reader, *a, **kw):
        orig(self, reader, *a, **kw)
        if reader.store.path == mem.db_path:
            RD.purge_all(mem.db_path)                                                # 建快照的当口，别的线程删完了、清过了
    monkeypatch.setattr(RD.Snapshot, "__init__", init)
    snap = mem._reader.snapshot()
    snap.index().candidates("海边")
    ref = weakref.ref(snap)
    assert not mem._reader._snaps and mem.db_path not in LC._buckets
    del snap
    gc.collect()
    assert ref() is None


def test_a_snapshot_of_a_dropped_bucket_is_never_served_again(tmp_path):
    """删除和建快照撞在一起时，快照可能在清完以后才放进缓存：它属于被丢掉的桶，下一次读不许再用它。"""
    mem = world(tmp_path, vector_fallback="partial")
    old = mem._reader.snapshot()
    LC.drop(mem.db_path)
    assert mem._reader.snapshot() is not old


def test_a_read_still_holding_the_bucket_keeps_nothing_after_a_delete(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    warm(mem)
    bucket = LC._buckets[mem.db_path]                                            # 正在进行中的读取手里拿着它
    DeletionService(mem.db_path, config_dir=mem.config_dir, clock=mem.clock).delete_conversation(legacy_conv_id("h", "S1", ""))
    assert not bucket.terms and not bucket.vocab and not bucket.matrices


# ---------------------------------------------------------------- 多线程
def test_each_thread_keeps_its_own_provenance_on_a_shared_snapshot(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    for q in ("海边", "cherry"):
        mem._reader._prepare_query_vector(q)
    snap = mem._reader.snapshot()
    idx = snap.index()
    idx.candidates("海边")
    mine = dict(idx.last_provenance)
    other = []

    def work():
        j = mem._reader.snapshot().index()
        j.candidates("cherry")
        other.append(dict(j.last_provenance))
    t = threading.Thread(target=work)
    t.start()
    t.join()
    assert other and other[0] != mine
    assert idx.last_provenance == mine and snap.index() is idx


def test_many_threads_reading_and_asking_new_questions_get_the_serial_answers(tmp_path):
    mem = world(tmp_path, vector_fallback="partial")
    qs = ["海边", "预算", "相机", "cherry pie", "爬山日出", "烤鱼", "开会", "暗号"]
    LC.drop()
    want = {q: answer(mem, q) for q in qs}
    mem._reader._snaps.clear()
    LC.drop()
    mem.store.conn.execute("DELETE FROM vectors WHERE text_sha IN (%s)" % ",".join("?" * len(qs)), [VX.text_key(q) for q in qs])
    bad = []

    def work(seed):
        order = qs * 6
        random.Random(seed).shuffle(order)
        for i, q in enumerate(order):
            try:
                if answer(mem, q) != want[q]:
                    bad.append((q, "不同"))
                if i % 17 == seed % 17:
                    RD.purge_all(mem.db_path)
            except BaseException as e:                                           # noqa: BLE001
                bad.append((q, repr(e)))
    ts = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not bad, bad[:5]
