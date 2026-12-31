"""「只算不交」（机器人 config.json 里的 note_trial）：只给工具模式下后台算便条，只记耗时和条数；交给助手的东西、记忆库里的登记都和关着时一样。全部自造数据。"""
import json
import os
import re
import threading
import time

import pytest

from helpers2 import fill
from test_hermes_workspace import World, call, turn
from yuanwei import modes as MD
from yuanwei import note as NT
from yuanwei.sqlstore import Store

TEXTS = {"life": ["今天聊了聊这个月的预算", "预算批下来了，晚上吃咖喱"], "proj:p-a": ["甲项目的预算要在周五前提交", "预算表给财务确认过了"], "proj:p-b": ["乙项目的预算被砍了一半", "预算削减以后推迟重构"]}
Q = "这个月的预算怎么样了"
ALLOWED = {"time", "result", "seconds", "workspaces", "candidates", "chosen", "chars", "est_tokens", "retrieval"}


def world(tmp_path, scope="isolated", trial=True, mode="tools_only", texts=TEXTS, **mem_cfg):
    w = World(tmp_path, scope=scope, texts=texts, mem_cfg=mem_cfg)
    w.cfg["mode"] = mode
    if trial is not None:
        w.cfg["note_trial"] = trial
    return w


def ask(a, q=Q, n=1):
    turn(a, n, q)
    out = a.prefetch(q, session_id="s1")
    if a._trial is not None:
        a._trial.join(10)
    return out


def records(w):
    p = os.path.join(str(w.home), "yuanwei", "note-trial.jsonl")
    if not os.path.exists(p):
        return []
    return [json.loads(x) for x in open(p, encoding="utf-8").read().splitlines()]


def counts(w):
    store = next(iter(w.mems.values())).store
    names = [r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: store.conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in names}


def test_a_note_is_computed_and_only_numbers_are_written_down(tmp_path):
    w = world(tmp_path, scope="all_open")
    a = w.adapter("/elsewhere")
    assert ask(a) == ""
    (r,) = records(w)
    assert set(r) == ALLOWED and r["result"] == "算出来了" and r["workspaces"] == 3 and r["candidates"] >= 6 and r["chosen"] >= 3 and r["retrieval"] == "关键词"
    note = world(tmp_path / "as-note", scope="all_open", trial=None, mode="note")
    text = ask(note.adapter("/elsewhere"))
    assert r["chars"] == len(text) and r["est_tokens"] > 0                        # 和便条模式算的是同一张
    raw = open(os.path.join(str(w.home), "yuanwei", "note-trial.jsonl"), encoding="utf-8").read()
    for secret in ["预算", "咖喱", "s1", Q] + [m["msg_id"] for k in TEXTS for m in w.mem(k).store.list_messages(k)]:
        assert secret not in raw, secret


def test_nothing_the_assistant_gets_changes_and_nothing_is_registered(tmp_path, monkeypatch):
    seen = {}
    for trial in (False, True):
        long = {k: [t + "，" + "细节说明" * 40 for t in v] for k, v in TEXTS.items()}
        w = world(tmp_path / str(trial), scope="all_open", trial=trial, texts=long, note_chars=600)   # 装不下全部：便条模式在这里会存续读游标
        a = w.adapter("/elsewhere")
        turn(a, 1, Q)
        before = counts(w)
        spawned = []
        monkeypatch.setattr(a.mem.memory, "check_and_spawn", lambda: spawned.append(1))
        out = a.prefetch(Q, session_id="s1")
        if a._trial is not None:
            a._trial.join(10)
        after = counts(w)
        assert {t for t in after if after[t] != before[t]} <= {"vectors"}, (trial, before, after)
        assert spawned == []
        got = call(a, "recall", {"query": "预算", "budget": 100})["text"]
        seen[trial] = (out, a.system_prompt_block(), a.get_tool_schemas(), re.sub(r"m-[0-9a-f]{12}", "M", got))
        assert len(records(w)) == (1 if trial else 0)
        if trial:
            assert records(w)[0]["result"] == "算出来了" and records(w)[0]["chosen"] < records(w)[0]["candidates"]     # 确实有没放进去的
    assert seen[True] == seen[False]


@pytest.mark.parametrize("mode", ["note", "reminder", "directory"])
def test_other_modes_ignore_the_switch(tmp_path, mode):
    w = world(tmp_path, mode=mode)
    ask(w.adapter("/elsewhere"))
    assert records(w) == []


@pytest.mark.parametrize("value", [None, False, "true", 1])
def test_only_a_real_true_turns_it_on(tmp_path, value):
    w = world(tmp_path, trial=value)
    ask(w.adapter("/elsewhere"))
    assert records(w) == []


def test_a_banned_turn_and_a_closed_window_record_nothing_but_the_ban(tmp_path, monkeypatch):
    w = world(tmp_path)
    a = w.adapter("/elsewhere")
    read = []
    monkeypatch.setattr(NT, "analyze", lambda *args, **kw: read.append(1))          # 禁读时连算都不算
    ask(a, "#yuanwei-nomem\n" + Q)
    assert [set(r) for r in records(w)] == [{"time", "result"}] and records(w)[0]["result"] == "禁读"
    turn(a, 2, "查一下")
    call(a, "window_off")
    ask(a, n=3)
    assert records(w)[-1]["result"] == "禁读" and set(records(w)[-1]) == {"time", "result"}
    assert read == []


def test_a_ban_that_arrives_while_computing_drops_the_counts(tmp_path, monkeypatch):
    w = world(tmp_path)
    a = w.adapter("/elsewhere")
    real = NT.analyze

    def analyze(*args, **kw):
        out = real(*args, **kw)
        w.mem("life").set_read_permission(False)
        return out

    monkeypatch.setattr(NT, "analyze", analyze)
    ask(a)
    (r,) = records(w)
    assert r["result"] == "禁读" and set(r) == {"time", "result"}


def test_the_current_turn_is_left_out(tmp_path, monkeypatch):
    w = world(tmp_path / "all")
    ask(w.adapter("/elsewhere"))
    full = records(w)[0]["candidates"]
    w2 = world(tmp_path / "out")
    a = w2.adapter("/elsewhere")
    drop = {w2.mem("life").store.list_messages("life")[0]["msg_id"]}
    turn(a, 1, Q)
    token = a._cur["s1"]
    monkeypatch.setattr(Store, "turn_excluded", lambda self, ns, host, sid, branch, tid: drop if tid == token else set())
    a.prefetch(Q, session_id="s1")
    a._trial.join(10)
    assert records(w2)[0]["candidates"] == full - 1


def test_a_workspace_that_forbids_reading_is_skipped(tmp_path):
    w = world(tmp_path, scope="all_open")
    w.mem("proj:p-a").set_read_permission(False)
    ask(w.adapter("/elsewhere"))
    (r,) = records(w)
    assert r["workspaces"] == 2 and r["result"] == "算出来了"


def test_small_talk_is_recorded_as_skipped_and_no_candidates_as_such(tmp_path):
    w = world(tmp_path)
    a = w.adapter("/elsewhere")
    ask(a, "好的")
    ask(a, "zzqqxxyy", n=2)
    assert [r["result"] for r in records(w)] == ["免查", "没有候选"]
    assert records(w)[1]["candidates"] == 0 and records(w)[1]["chars"] == 0


def test_a_stuck_computation_does_not_slow_the_answer_and_the_next_turn_is_skipped(tmp_path, monkeypatch):
    w = world(tmp_path, note_timeout_s=0.05)
    a = w.adapter("/elsewhere")
    gate, real = threading.Event(), NT.analyze

    def stuck(*args, **kw):
        gate.wait(20)
        return real(*args, **kw)

    monkeypatch.setattr(NT, "analyze", stuck)
    monkeypatch.setattr(MD, "TRIAL_GRACE_S", 1.5)
    turn(a, 1, Q)
    t0 = time.monotonic()
    assert a.prefetch(Q, session_id="s1") == ""
    assert time.monotonic() - t0 < 1.0
    a._trial.join(10)                                       # 等过了时限和宽限，放弃这一次
    assert records(w)[0]["result"] == "超时" and "candidates" not in records(w)[0]
    turn(a, 2, Q)
    a.prefetch(Q, session_id="s1")
    a._trial.join(10)
    assert records(w)[1]["result"] == "上一次没完"
    gate.set()


def test_over_the_note_time_limit_it_still_finishes_and_keeps_the_real_seconds(tmp_path, monkeypatch):
    w = world(tmp_path, note_timeout_s=0.05)
    a = w.adapter("/elsewhere")
    real = NT.analyze

    def slow(*args, **kw):
        threading.Event().wait(0.3)
        return real(*args, **kw)

    monkeypatch.setattr(NT, "analyze", slow)
    ask(a)
    (r,) = records(w)
    assert r["result"] == "超时" and r["seconds"] >= 0.3 and r["candidates"] >= 1


def test_errors_are_recorded_by_type_name_only_and_never_reach_the_turn(tmp_path, monkeypatch):
    w = world(tmp_path)
    a = w.adapter("/elsewhere")

    def boom(*args, **kw):
        raise RuntimeError("带着原话的错误：" + TEXTS["life"][0])

    monkeypatch.setattr(NT, "analyze", boom)
    assert ask(a) == ""
    (r,) = records(w)
    assert r["result"] == "RuntimeError" and set(r) == {"time", "result", "seconds"}


def test_the_record_file_rotates_and_keeps_only_the_previous_one(tmp_path, monkeypatch):
    monkeypatch.setattr(MD, "TRIAL_MAX_BYTES", 500)
    w = world(tmp_path)
    a = w.adapter("/elsewhere")
    for n in range(1, 9):
        ask(a, n=n)
    d = os.path.join(str(w.home), "yuanwei")
    names = sorted(x for x in os.listdir(d) if x.startswith("note-trial"))
    assert names == ["note-trial.jsonl", "note-trial.jsonl.1"]
    assert all(os.path.getsize(os.path.join(d, x)) <= 500 for x in names)


def test_a_record_that_cannot_be_written_does_not_affect_the_turn(tmp_path):
    w = world(tmp_path)
    a = w.adapter("/elsewhere")
    os.makedirs(os.path.join(str(w.home), "yuanwei", "note-trial.jsonl"))           # 占住文件名：写不进去
    assert ask(a) == ""
    assert call(a, "recall", {"query": "预算"})["status"] == "ok"


def test_hybrid_retrieval_only_adds_to_the_query_vector_cache(tmp_path):
    from helpers2 import IDENT, FakeEmbedClient
    from yuanwei import vectors as VX
    w = world(tmp_path, retrieval="hybrid", relevance_floor=False)                  # 测试用的向量身份没标定过：开着下限就只用关键词，不会去算
    client, mem = FakeEmbedClient(), w.mem("life")
    anchors = mem._reader.snapshot().anchors
    VX.register(mem.store, IDENT, {a.text: [1.0, float(len(a.text) % 5) + 0.1, 0.3, 0.2] for a in anchors})
    mem.vector_fp = mem._reader.vector_fp = VX.identity_fp(IDENT)
    mem.embed_client = mem._reader.embed_client = client
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    before = counts(w)
    a.prefetch(Q, session_id="s1")
    a._trial.join(10)
    after = counts(w)
    assert client.calls == [[Q]]                                                    # 查询向量照平常算一次
    assert {t for t in after if after[t] != before[t]} <= {"vectors"}, (before, after)
    (r,) = records(w)
    assert r["result"] == "算出来了" and r["retrieval"] == "混合", r
