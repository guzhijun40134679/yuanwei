"""找法版本 2：去英文常用词、向量取前 200、查询向量加检索提示（只对 Qwen3-Embedding）、问句点了时间就另查两个小池。四项各自能开关。全部自造数据。"""
import datetime as dt
import gc
import weakref

import numpy as np
import pytest

from helpers import Clock, Scripted, make_mem
from helpers2 import IDENT, fill
from test_recall_load import reachable
from yuanwei import Config, Memory
from yuanwei import loadcache as LC
from yuanwei import note as NT
from yuanwei import rank as RK
from yuanwei import relevance as RL
from yuanwei import retrieve as RT
from yuanwei import vectors as VX
from yuanwei import when as WH
from yuanwei.deletion import DeletionService, legacy_conv_id
from yuanwei.errors import MissingVector

D = dt.date
QIDENT = dict(IDENT, model="text-embedding-qwen3-embedding-0.6b")


class Client:
    """假向量服务：记下每一批送进来的文字；向量按文字里带的记号给（没有记号的给同一个方向）。"""

    def __init__(self):
        self.sent, self.down = [], False

    def embed_batch(self, texts):
        if self.down:
            raise VX.ServiceDown("向量服务出错：URLError")
        self.sent.append(list(texts))
        return [vec(t) for t in texts]


def vec(t):
    for mark, v in (("甲向", [1.0, 0.0, 0.0, 0.0]), ("乙向", [0.0, 1.0, 0.0, 0.0])):
        if mark in t:
            return v
    return [1.0, 0.2, 0.1, 0.1]


def calibrate(monkeypatch, ident, threshold=-1.0):
    monkeypatch.setitem(RL.CALIBRATIONS, RL.model_key(ident), {"threshold": threshold, "vector_fps": [VX.identity_fp(ident)], "evidence": "synthetic-fixture-only"})


def keyword(tmp_path, texts, dates=None, **cfg):
    cfg.setdefault("search_version", 2)
    mem = make_mem(tmp_path, provider=Scripted("skip"), **cfg)
    fill(mem, "S1", texts, dates=dates)
    return mem


def hybrid(tmp_path, texts, ident=QIDENT, dates=None, client=None, today=None, vectors=True, **cfg):
    cfg.setdefault("search_version", 2)
    client = client or Client()
    mem = Memory.open(str(tmp_path / "h.sqlite"), "w", config=Config(retrieval="hybrid", index_version=2, **cfg), provider=Scripted("skip"), clock=Clock(), vector_identity=ident,
                      embed_client=client, today=today)
    fill(mem, "S1", texts, dates=dates)
    if vectors:
        register(mem, ident)
    return mem, client


def register(mem, ident=QIDENT):
    VX.register(mem.store, ident, {a.text: vec(a.text) for a in mem._reader.snapshot().anchors})


def index(mem):
    return mem._reader.snapshot().index()


def ready(mem, *queries):
    """直接调索引以前，先照 select 的做法把查询向量补进缓存。"""
    for q in queries:
        mem._reader._prepare_query_vector(q)
    return index(mem)


def nums(mem, ranked):
    """[(order, 分)] → 原话文字，方便看。"""
    idx = index(mem)
    return [mem._reader.snapshot().by_id[idx.by_order[n].msg_id]["content"] for n, _ in ranked]


def said(mem, idx, table):
    by = {a.anchor_id: a.msg_id for a in idx.pool}
    return [mem._reader.snapshot().by_id[by[row[1]]]["content"] for row in table]


# ================================================================== 四个开关和版本号
def test_version_numbers_translate_into_the_four_switches():
    assert RK.finding(1) == RK.finding(None) == RK.Finding(False, False, 50, False)
    assert RK.finding(2) == RK.Finding(True, True, 200, True)


def test_each_switch_can_be_set_alone_and_the_snapshot_cache_never_mixes_them(tmp_path):
    mem = keyword(tmp_path, ["预算批下来了", "明天去爬山"], search_version=None)
    base = index(mem)
    assert base.finding == RK.FINDING_1
    for alone in (RK.Finding(prefix=True), RK.Finding(stopwords=True), RK.Finding(vec_topn=200), RK.Finding(time_routes=True)):
        mem._reader._finding = alone
        got = index(mem)
        assert got.finding == alone and got is not base
    mem._reader._finding = None
    assert index(mem).finding == RK.FINDING_1


def test_search_version_in_config_reaches_the_index_and_scoped_views(tmp_path):
    mem = keyword(tmp_path, ["预算批下来了"])
    assert index(mem).finding == RK.FINDING_2
    ex = mem._reader.scoped({"m-none"})
    assert ex.finding == RK.FINDING_2 and ex.snapshot().index().finding == RK.FINDING_2


# ================================================================== 去英文常用词
STOPPY = ["what about the of and then there was", "penguin feeding schedule", "今天聊预算"]


def test_stopwords_are_removed_from_documents_and_question_only_when_on(tmp_path):
    mem = keyword(tmp_path, STOPPY)
    q = "what about the penguin"
    assert nums(mem, index(mem).rank(q)["kw"]) == ["penguin feeding schedule"]
    mem._reader._finding = RK.Finding()
    assert set(nums(mem, index(mem).rank(q)["kw"])) == {"penguin feeding schedule", STOPPY[0]}
    assert nums(mem, index(mem).rank("预算")["kw"]) == ["今天聊预算"]                                # 中文不受影响


def test_length_after_removing_stopwords_is_what_enters_bm25(tmp_path):
    mem = keyword(tmp_path, ["penguin zoo", "the penguin of the and then there was about zoo", "unrelated words here"])
    on = index(mem).rank("penguin")["kw"]
    assert len(on) == 2 and on[0][1] == on[1][1]                                                  # 去掉以后两条一样长
    mem._reader._finding = RK.Finding()
    off = index(mem).rank("penguin")["kw"]
    assert off[0][1] > off[1][1]


def test_the_two_versions_do_not_share_the_tokenizer_cache(tmp_path):
    mem = keyword(tmp_path, STOPPY, search_version=1)
    q = "what about the penguin"
    first = index(mem).rank(q)
    mem._reader._finding = RK.FINDING_2
    v2 = index(mem).rank(q)
    bucket = LC.current(mem.db_path)
    assert bucket.terms[STOPPY[0]][1] == 8 and bucket.stop_terms[STOPPY[0]][1] == 0
    mem._reader._finding = None
    mem._reader._snaps.clear()                                                                    # 逼着重建：从切词缓存里再拿一次
    assert index(mem).rank(q) == first and first["kw"] != v2["kw"]


def test_stopwords_reach_the_search_inside_one_occasion(tmp_path):
    mem = keyword(tmp_path, STOPPY)
    ids = list(mem._reader.snapshot().by_id)
    assert [m for m, _ in index(mem).searcher().detail(ids, "what about the")["kw"]] == []
    mem._reader._finding = RK.Finding()
    assert index(mem).searcher().detail(ids, "what about the")["kw"]


def test_the_stopword_list_is_the_research_one():
    assert len(RK.STOPWORDS) == 159 and {"the", "ok", "yeah", "m", "d", "really"} <= RK.STOPWORDS and "penguin" not in RK.STOPWORDS


# ================================================================== 向量取前 200
def test_vector_route_takes_200_instead_of_50_and_the_note_top_flag_follows(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, ["第%d条流水" % i for i in range(230)])
    v2 = ready(mem, "甲向")
    assert len(v2.rank("甲向")["vec"]) == 200 and sum(1 for _, top in v2.vector_sims("甲向").values() if top) == 200
    mem._reader._finding = RK.Finding(prefix=True, stopwords=True, time_routes=True)               # 只把这一项关掉
    v1 = ready(mem, "甲向")
    assert len(v1.rank("甲向")["vec"]) == 50 and sum(1 for _, top in v1.vector_sims("甲向").values() if top) == 50


# ================================================================== 查询向量加检索提示
def test_qwen3_gets_the_prompt_on_the_question_only(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, client = hybrid(tmp_path, ["预算批下来了", "相机很好用"])
    mem._reader.select("预算呢")
    assert client.sent == [[RK.QUERY_PREFIX + "预算呢"]]                                             # 只送问句，而且带提示；取查询向量时缓存里找到同一段，不再送第二次
    assert RK.QUERY_PREFIX == "Instruct: Given a question about the user, retrieve past conversation messages from the user that help answer it\nQuery: "
    client.sent.clear()
    mem._reader.select_multi("相机呢", ["器材"])
    assert [sorted(b) for b in client.sent] == [sorted([RK.QUERY_PREFIX + "相机呢", RK.QUERY_PREFIX + "器材"])]       # 一批补齐，每段都带提示
    client.sent.clear()
    mem._reader._finding = RK.Finding(stopwords=True, vec_topn=200, time_routes=True)              # 只关提示
    mem._reader.select("预算呢")
    assert client.sent == [["预算呢"]]


def test_qwen3_prompt_is_also_used_by_the_search_inside_one_occasion_and_by_the_note(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, client = hybrid(tmp_path, ["预算批下来了", "相机很好用"])
    ids = list(mem._reader.snapshot().by_id)
    NT.analyze(mem._reader, "预算吗", mem.cfg)
    index(mem).searcher().detail(ids, "预算吗")
    assert client.sent == [[RK.QUERY_PREFIX + "预算吗"]]


@pytest.mark.parametrize("model,want", [("qwen3-embedding:0.6b", True), ("Qwen3-Embedding-0.6B-Q8_0", True), ("text-embedding-QWEN3-EMBEDDING-0.6b", True),
                                        ("qwen2-embedding", False), ("bge-m3", False), ("m", False), (None, False)])
def test_prompt_is_chosen_by_the_model_name_in_the_encoding_identity(model, want):
    assert RK.query_prefix({"model": model}) == (RK.QUERY_PREFIX if want else "")
    assert RK.query_prefix(None) == ""


def test_another_model_gets_the_bare_question(tmp_path, monkeypatch):
    calibrate(monkeypatch, IDENT)
    mem, client = hybrid(tmp_path, ["预算批下来了"], ident=IDENT)
    mem._reader.select("预算呢")
    assert client.sent == [["预算呢"]] and index(mem)._vs.prefix == ""


def test_version_1_never_adds_the_prompt(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, client = hybrid(tmp_path, ["预算批下来了"], search_version=1)
    mem._reader.select("预算呢")
    assert client.sent == [["预算呢"]]


# ================================================================== 日期解析
@pytest.mark.parametrize("text,want", [
    ("2026-11-24", [("d", 2026, 11, 24, None)]),
    ("在2026-11-24那天", [("d", 2026, 11, 24, None)]),
    ("November 24, 2026", [("d", 2026, 11, 24, None)]),
    ("24th Nov 2026", [("d", 2026, 11, 24, None)]),
    ("on November 24th", [("d", None, 11, 24, None)]),
    ("November 2026", [("m", 2026, 11, None, None)]),
    ("Q4 2026", [("m", 2026, 10, None, None), ("m", 2026, 11, None, None), ("m", 2026, 12, None, None)]),
    ("back in March", [("m", None, 3, None, None)]),
    ("2026年11月24日", [("d", 2026, 11, 24, None)]),
    ("2026年11月24号开会", [("d", 2026, 11, 24, None)]),
    ("11月24日", [("d", None, 11, 24, None)]),
    ("十一月二十四号", [("d", None, 11, 24, None)]),
    ("三月三十一日", [("d", None, 3, 31, None)]),
    ("十月十号", [("d", None, 10, 10, None)]),
    ("2026年11月", [("m", 2026, 11, None, None)]),
    ("2026年11月份", [("m", 2026, 11, None, None)]),
    ("11月份", [("m", None, 11, None, None)]),
    ("三月那次", [("m", None, 3, None, None)]),
    ("去年11月", [("m", None, 11, None, -1)]),
    ("今年十一月二十四号", [("d", None, 11, 24, 0)]),
    ("明年11月24日", [("d", None, 11, 24, 1)]),
    ("明年11月份", [("m", None, 11, None, 1)]),
])
def test_dates_that_are_read(text, want):
    assert list(WH.found(text)) == want


@pytest.mark.parametrize("text", ["一月一次", "一月两次的体检", "三个月", "过了3个月", "上个月", "昨天", "上周", "这个月", "每月", "五六月份", "三四月", "25年3月", "二零二五年三月", "前年3月", "后年三月",
                                  "you may go", "march on", "3.5月龄", "第3季度"])
def test_words_that_are_not_read_as_dates(text):
    assert WH.found(text) == ()


def test_year_of_a_yearless_question_is_the_nearest_to_today_and_a_future_one_also_looks_back():
    year_end = D(2026, 12, 29)
    assert WH.query_specs("三月那次", year_end) == (("m", 2026, 3, None), ("m", 2027, 3, None))
    assert WH.query_specs("January 5", year_end) == (("d", 2026, 1, 5), ("d", 2027, 1, 5))
    assert WH.query_specs("11月24日", year_end) == (("d", 2026, 11, 24),)                              # 最近的那次已经过去
    assert WH.query_specs("十二月", D(2026, 1, 10)) == (("m", 2025, 12, None),)
    assert WH.query_specs("三月", D(2026, 3, 10)) == (("m", 2026, 3, None),)                           # 这个月正在过，不算将来
    assert WH.query_specs("去年11月", year_end) == (("m", 2025, 11, None),)
    assert WH.query_specs("明年11月", year_end) == (("m", 2027, 11, None),)                            # 明说了明年：不再往回找
    assert WH.query_specs("今年三月", year_end) == (("m", 2026, 3, None),)
    assert WH.query_specs("上个月的预算", year_end) == ()


def test_dates_said_in_a_message_are_completed_from_the_message_date(tmp_path):
    wrote = D(2026, 1, 5)
    assert WH.mentions("12月28日交稿", wrote) == ((2025, 12, 28),)
    assert WH.mentions("去年3月开始的", wrote) == ((2025, 3, None),)
    assert WH.mentions("12月28日交稿", None) == () and WH.mentions("2025年12月28日交稿", None) == ((2025, 12, 28),)
    assert WH.mentions("[2026-01-05 10:00] 3月开会", wrote) == ((2026, 3, None),)                        # 开头的时间戳不算正文说到的
    assert WH.mentions("[2026-01-05T10:00:00Z] 好的", wrote) == ()
    assert WH.mentions("[2026年3月24日周会纪要]：照旧", wrote) == ((2026, 3, 24),)                          # 标题不是时间戳
    bucket = LC.Bucket(("x",))
    assert WH.mentions("3月见", wrote, bucket) == ((2026, 3, None),) and list(bucket.dates) == ["3月见"]
    assert WH.mentions("3月见", D(2025, 2, 1), bucket) == ((2025, 3, None),)                              # 缓存的是没补年的结果：另一个日期照样补对


# ================================================================== 按时间找
def timeline(n=8):
    """前面一堆都提到预算的话（4 月以后写的），最后两条分别是：3 月写的、正文说到 11 月 24 日的。"""
    texts = ["预算讨论第%d次，预算预算预算" % i for i in range(n)] + ["那回随口提了一句预算这件事情以后再慢慢商量吧", "说好2026-11-24交预算给财务那边再看一看有没有问题"]
    dates = ["2026-05-%02d" % (i + 1) for i in range(n)] + ["2026-03-12", "2026-06-02"]
    return texts, dates


def test_without_a_time_in_the_question_the_result_is_exactly_the_same_and_no_table_is_built(tmp_path):
    texts, dates = timeline()
    mem = keyword(tmp_path, texts, dates=dates)
    on = index(mem)
    got = on.rank("预算的事")
    cand = on.candidates("预算的事")
    assert "when" not in on._shared
    mem._reader._finding = RK.Finding(prefix=True, stopwords=True, vec_topn=200)                   # 只关按时间找
    off = index(mem)
    assert off.rank("预算的事") == got and off.candidates("预算的事") == cand
    assert off.last_provenance == on.last_provenance


def test_hybrid_without_a_time_in_the_question_is_exactly_the_same(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    texts, dates = timeline(60)
    mem, _ = hybrid(tmp_path, texts, dates=dates)
    on = ready(mem, "预算的事")
    got, cand = on.rank("预算的事"), on.candidates("预算的事")
    mem._reader._finding = RK.Finding(prefix=True, stopwords=True, vec_topn=200)
    off = ready(mem, "预算的事")
    assert off.rank("预算的事") == got and off.candidates("预算的事") == cand


@pytest.mark.parametrize("q,marker", [("三月那次的预算", "那回随口"), ("十一月二十四号的预算", "说好2026-11-24")])
def test_a_time_in_the_question_lifts_what_was_written_then_or_speaks_of_then(tmp_path, q, marker):
    texts, dates = timeline()
    mem = keyword(tmp_path, texts, dates=dates)
    mem._reader.today = lambda: D(2026, 9, 1)
    mem._reader._snaps.clear()
    on = nums(mem, index(mem).rank(q)["merged"])
    mem._reader._finding = RK.Finding(stopwords=True)
    off = nums(mem, index(mem).rank(q)["merged"])
    place = lambda lst: next(i for i, t in enumerate(lst) if t.startswith(marker))       # noqa: E731
    assert place(off) > 0 and place(on) == 0 and sorted(on) == sorted(off)


def test_written_time_comes_from_the_message_date_not_from_the_text(tmp_path):
    mem = keyword(tmp_path, ["[2026-03-05T09:00:00Z] 提到预算一次", "提到预算两次预算", "没有日期的预算"], dates=["2026-07-01", "2026-03-20", "下午说的"])
    idx = index(mem)
    wrote, spoke = idx._time_pools(WH.query_specs("三月", D(2026, 9, 1)))
    by = mem._reader.snapshot().by_id
    assert [by[a.msg_id]["content"] for a in wrote] == ["提到预算两次预算"] and spoke == []


def test_reference_day_is_read_at_every_query_and_is_not_kept_in_the_snapshot(tmp_path):
    day = {"v": D(2026, 4, 1)}
    mem, _ = hybrid(tmp_path, ["预算甲乙丙丁戊己庚辛", "预算预算预算", "预算预算"], ident=IDENT, dates=["2026-03-10", "2027-05-01", "2027-05-02"], today=lambda: day["v"])
    idx = ready(mem, "三月的预算")
    first = nums(mem, idx.rank("三月的预算")["merged"])
    day["v"] = D(2029, 4, 1)                                                                      # 过了几年：同一份快照，三月指别的年份了
    assert index(mem) is idx
    later = nums(mem, idx.rank("三月的预算")["merged"])
    assert first[0] == "预算甲乙丙丁戊己庚辛" and later != first


def test_without_injection_the_reference_day_is_the_machine_today(tmp_path, monkeypatch):
    mem = keyword(tmp_path, ["预算"])
    seen = []
    monkeypatch.setattr(WH, "today", lambda: seen.append(1) or D(2026, 9, 1))
    index(mem).rank("三月的预算")
    assert seen == [1] and Memory.open(str(tmp_path / "o.sqlite"), "w")._reader.today is None


def test_dates_are_cached_in_the_bucket_by_message_text(tmp_path):
    texts, dates = timeline(2)
    mem = keyword(tmp_path, texts, dates=dates)
    index(mem).rank("三月")
    assert set(LC.current(mem.db_path).dates) == set(texts)


def extra_world(tmp_path, monkeypatch, threshold):
    """只有 3 月那条的向量和问句不同向：主向量路（只取 1 个）轮不到它，小池里轮得到；它没有一个关键词。"""
    calibrate(monkeypatch, QIDENT, threshold)
    mem, _ = hybrid(tmp_path, ["甲向的流水账", "乙向的另一件事"], dates=["2026-07-01", "2026-03-10"])
    mem._reader._finding = RK.Finding(vec_topn=1, time_routes=True)
    mem._reader.today = lambda: D(2026, 9, 1)
    mem._reader._snaps.clear()
    return mem


def test_what_only_the_time_pool_vectors_found_becomes_a_candidate_with_its_source_noted(tmp_path, monkeypatch):
    mem = extra_world(tmp_path, monkeypatch, -1.0)
    idx = ready(mem, "甲向 三月")
    r = idx.rank("甲向 三月")
    assert [t for t in nums(mem, r["vec"])] == ["甲向的流水账", "乙向的另一件事"]                              # 主池前 1 在前，小池多出来的接在后面
    table, hits = idx.candidates("甲向 三月")
    assert "乙向的另一件事" in said(mem, idx, table)
    other = next(m for m in hits if mem._reader.snapshot().by_id[m]["content"] == "乙向的另一件事")
    assert idx.last_provenance[other]["kind"] == "semantic"


def test_the_relevance_floor_still_applies_to_what_the_time_pool_added(tmp_path, monkeypatch):
    mem = extra_world(tmp_path, monkeypatch, 0.9)
    idx = ready(mem, "甲向 三月")
    assert "乙向的另一件事" in nums(mem, idx.rank("甲向 三月")["vec"])
    table, _ = idx.candidates("甲向 三月")
    assert "乙向的另一件事" not in said(mem, idx, table)


def test_partial_with_the_vector_service_down_uses_keywords_in_the_time_pools_too(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    texts, dates = timeline()
    mem, client = hybrid(tmp_path, texts, dates=dates, vector_fallback="partial", today=lambda: D(2026, 9, 1))
    client.down = True
    mem._reader.embed_client = VX.GuardedClient(client, 30, clock=lambda: 0.0)
    r = mem.recall("三月那次的预算")
    assert r["delivered"] and mem._reader.retrieval_log[-1]["used"] == "keyword_fallback" and mem._reader.retrieval_log[-1]["reason"] == "service_down"
    idx = index(mem)
    got = idx.rank("三月那次的预算")
    assert got["vec"] == [] and nums(mem, got["merged"])[0].startswith("那回随口") and idx._qfail == "query_vector_unavailable"


def test_partial_time_pools_skip_anchors_without_a_vector_and_still_find_them_by_keyword(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, ["三月写的旧话预算"], dates=["2026-03-02"], vector_fallback="partial", today=lambda: D(2026, 9, 1))
    mem.record("h", "S2", "n1", "user", "三月补记的新话预算", time="2026-03-20")                              # 没有向量
    idx = ready(mem, "三月的预算")
    r = idx.rank("三月的预算")
    assert nums(mem, r["vec"]) == ["三月写的旧话预算"] and sorted(nums(mem, r["merged"])) == ["三月写的旧话预算", "三月补记的新话预算"]
    wrote, _ = idx._time_pools(WH.query_specs("三月", D(2026, 9, 1)))
    assert len(wrote) == 2 and len(idx._vec_rank_sub(wrote, "三月的预算")) == 1


def test_strict_keeps_raising_for_a_missing_query_vector_including_in_the_time_pools(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, ["三月的预算"], dates=["2026-03-02"], today=lambda: D(2026, 9, 1))
    mem._reader.embed_client = None
    idx = index(mem)
    with pytest.raises(MissingVector):
        mem._reader.select("三月那笔钱")
    wrote, _ = idx._time_pools(WH.query_specs("三月", D(2026, 9, 1)))
    with pytest.raises(MissingVector):
        idx._vec_rank_sub(wrote, "没缓存过的问题")


def test_pools_of_more_lists_merge_exactly_like_the_plain_sum():
    import random
    rng = random.Random(7)
    for _ in range(200):
        lists = [[(n, 0.0) for n in rng.sample(range(40), rng.randint(0, 25))] for _ in range(rng.randint(2, 6))]
        assert RK.rrf_merge(*lists) == RK._rrf_plain(*lists)


# ================================================================== 删掉以后内存里找不到
CANARY = "紫檀木匣子暗号"


@pytest.mark.parametrize("version", [1, 2])
def test_delete_leaves_nothing_in_snapshots_date_cache_or_tokenizer_caches(tmp_path, monkeypatch, version):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, ["别的预算"], dates=["2026-03-01"], vector_fallback="partial", search_version=version, today=lambda: D(2026, 9, 1))
    for i, t in enumerate(["%s 是三月定的" % CANARY, "the %s on 11月24日" % CANARY]):
        mem.record("h", "S2", "c%d" % i, "user", t, time="2026-03-0%d" % (i + 2))
    mem.end_session("h", "S2")
    mem.run()
    register(mem)
    q = "三月的%s" % CANARY[:3]
    r = mem._reader.select(q)
    idx = r["snapshot"].index()
    idx.candidates(q)
    NT.analyze(mem._reader, q, mem.cfg)
    bucket = LC.current(mem.db_path)
    if version == 2:
        assert any(CANARY in k for k in bucket.dates) and any(CANARY in k for k in bucket.stop_terms) and "when" in idx._shared
    else:
        assert any(CANARY in k for k in bucket.terms) and not bucket.dates and not bucket.stop_terms
    assert any(CANARY in s for s in reachable(mem, bucket, idx)[0])                                  # 对照：删之前扫得到
    refs = [weakref.ref(r["snapshot"]), weakref.ref(idx)]
    del r, idx
    out = DeletionService(mem.db_path, config_dir=mem.config_dir, clock=mem.clock).delete_conversation(legacy_conv_id("h", "S2", ""))
    assert out.counts["messages"] == 2
    gc.collect()
    assert [x() for x in refs] == [None, None]
    assert not (bucket.terms or bucket.stop_terms or bucket.dates)
    assert not [s for s in reachable(mem, LC._buckets.get(mem.db_path))[0] if CANARY in s]
    mem._reader.select(q)
    assert not [s for s in reachable(mem, LC._buckets.get(mem.db_path))[0] if CANARY in s and s != q and s != RK.QUERY_PREFIX + q]
