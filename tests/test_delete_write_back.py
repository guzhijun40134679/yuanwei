"""删除以后不许把原文写回库：续读游标、读取登记、整理步的错误文字、目录。逐行停的总核对在 test_delete_during_read.py；这里是各道闸单独的用例。全部自造数据。"""
import sys

import pytest

from delete_during_read_harness import DelWorld, leftovers, mark_of, returned_rows
from helpers import Scripted, make_mem, out_thread, say, sids_of
from test_deletion_core import KEEP, delete, raw_bytes, world
from test_hermes_workspace import call, turn
from yuanwei import note as NT
from yuanwei import step as STEP
from yuanwei.errors import HistoryDeleted

Q = "预算相关的事情"


def test_deleting_after_the_note_has_chosen_its_material_writes_nothing_back(tmp_path, monkeypatch):
    w = DelWorld(tmp_path, n=8, size=30, mode="note", mem_cfg=dict(note_chars=900, note_free_gate=False))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids, results, real = w.doomed("life"), [], NT.make_persist

    def make_persist(reader, an):
        persist = real(reader, an)

        def late(ordered):
            results.append(w.delete("life"))
            return persist(ordered)
        return late

    monkeypatch.setattr(NT, "make_persist", make_persist)
    out = a.prefetch(Q, session_id="s1")
    assert results and results[0].status == "complete", results
    assert mark_of("life") not in out and not any(i in out for i in ids)
    assert leftovers(w, "life", ids) == []


def test_a_cursor_cannot_be_written_with_an_old_deletion_version(tmp_path):
    mem, _c = world(tmp_path)
    old = mem.store.del_ver("w")
    assert delete(mem).status == "complete"
    with pytest.raises(HistoryDeleted):
        mem.store.put_cursor("a" * 16, "w", "get_messages", None, {"chunks": []}, old)
    assert mem.store.conn.execute("SELECT COUNT(*) FROM cursors WHERE cursor_id=?", ("a" * 16,)).fetchone()[0] == 0
    with pytest.raises(TypeError):
        mem.store.put_cursor("b" * 16, "w", "get_messages", None, {"chunks": []})       # 不带版本的旧写法没有了


def test_a_voided_cursor_cannot_be_written_back(tmp_path):
    mem, _c = world(tmp_path)
    mem.store.put_cursor("c" * 16, "w", "get_messages", None, {"chunks": ["x"]}, mem.store.del_ver("w"))
    assert delete(mem).status == "complete"
    with pytest.raises(HistoryDeleted):
        mem.store.update_cursor("c" * 16, {"chunks": ["x"]})
    with pytest.raises(HistoryDeleted):
        mem.store.get_cursor("c" * 16)


def test_deleting_during_the_last_permission_check_still_blocks_delivery(tmp_path, monkeypatch):
    w = DelWorld(tmp_path)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids, done, real = w.doomed("life"), [], a.acc._evaluate
    state = {"assembled": False}
    original = a.acc.assembled

    def assembled(*args, **kw):
        state["assembled"] = True
        return original(*args, **kw)

    def evaluate(ident):
        out = real(ident)
        if state["assembled"] and not done:                       # 返回前那一次权限核对里删掉
            done.append(w.delete("life"))
        return out

    monkeypatch.setattr(a.acc, "assembled", assembled)
    monkeypatch.setattr(a.acc, "_evaluate", evaluate)
    out = call(a, "get_messages", {"ids": ids})
    assert done and done[0].status == "complete"
    assert out["status"] == "error" and mark_of("life") not in out["text"], out
    assert leftovers(w, "life", ids) == []


def test_a_failed_organizing_step_does_not_write_its_error_after_a_deletion(tmp_path, monkeypatch):
    mem = make_mem(tmp_path, provider=Scripted("skip"))
    say(mem, "S2", 4, prefix=KEEP, date="2027-01-02")
    mem.end_session("h", "S2")
    say(mem, "S1", 4, prefix="另一段", date="2027-01-03")
    mem.end_session("h", "S1")

    def run_step(*a, **k):
        if not run_step.done:
            run_step.done = True
            assert delete(mem, "S2").status == "complete"
            return {"status": "q1_failed", "error": "出错时带着原话：%s第1句话" % KEEP, "reasons": []}
        return {"status": "q1_failed", "error": "无", "reasons": []}

    run_step.done = False
    steps = [s for s in mem.store.list_steps("w") if s["session_id"] == "S2"]
    other = [s for s in mem.store.list_steps("w") if s["session_id"] == "S1"]
    assert steps and other
    monkeypatch.setattr(STEP, "run_step", run_step)
    assert mem._run_one(other[0]) == "deletion_interrupt"
    assert (KEEP + "第1句话").encode() not in raw_bytes(mem)


def test_a_directory_is_not_delivered_when_the_deletion_lands_after_it_was_registered(tmp_path, monkeypatch):
    w = DelWorld(tmp_path, mode="directory")
    m = w.mem("life")
    m.provider = Scripted(lambda req, n: out_thread(sids_of(req["text"]), name="带记号的主线名%d" % n))
    say(m, "dir", 4, prefix=mark_of("life"), host="hermes", date="2027-03-01")
    m.end_session("hermes", "dir")
    m.run()
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    done, real = [], a.acc.dir_composed

    def composed(*args):
        out = real(*args)
        done.append(w.delete("life"))
        return out

    monkeypatch.setattr(a.acc, "dir_composed", composed)
    out = a.prefetch(Q, session_id="s1")
    assert done, "目录没有走到交出那一步"
    assert out == "", out
    turn(a, 2, Q)
    monkeypatch.setattr(a.acc, "dir_composed", real)
    assert "带记号的主线名" in a.prefetch(Q, session_id="s1")                  # 下次重交


def test_a_deletion_during_the_window_check_at_the_very_end_still_blocks_delivery(tmp_path, monkeypatch):
    w = DelWorld(tmp_path)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids, done, real = w.doomed("life"), [], a.win.verify_before_return

    def verify(secret):
        out = real(secret)
        done.append(w.delete("life"))
        return out

    monkeypatch.setattr(a.win, "verify_before_return", verify)
    out = call(a, "get_messages", {"ids": ids})
    assert done and done[0].status == "complete"
    assert out["status"] == "error" and mark_of("life") not in out["text"], out
    assert leftovers(w, "life", ids) == []


# ---------------------------------------------------------------- 几个工作区：别的区的删除发生在「各来源都登记过了、还没返回」之间

TWO = ("life", "proj:p-a")


def test_cross_recall_looks_at_every_source_once_more_right_before_returning(tmp_path, monkeypatch):
    w = DelWorld(tmp_path, keys=TWO)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids, done, real = w.doomed("proj:p-a"), [], a.mem.store.update_cursor

    def update(*args):
        real(*args)
        done.append(w.delete("proj:p-a"))

    monkeypatch.setattr(a.mem.store, "update_cursor", update)
    out = call(a, "recall", {"query": Q})
    assert done and done[0].status == "complete"
    assert out["status"] == "error" and mark_of("proj:p-a") not in out["text"], out
    assert leftovers(w, "proj:p-a", ids) == []


def test_the_merged_recall_looks_at_every_source_once_more_right_before_returning(tmp_path, monkeypatch):
    w = DelWorld(tmp_path, keys=TWO, mem_cfg=dict(recall_ranked_pages=False))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    other = w.mem("proj:p-a").store
    ids, done, real = w.doomed("proj:p-a"), [], other.update_cursor

    def update(*args):                                              # 最后一个游标上记完「交过了」以后
        real(*args)
        done.append(w.delete("proj:p-a"))

    monkeypatch.setattr(other, "update_cursor", update)
    out = call(a, "recall", {"query": Q})
    assert done and done[0].status == "complete"
    assert out["status"] == "error" and mark_of("proj:p-a") not in out["text"], out
    assert leftovers(w, "proj:p-a", ids) == []


def test_the_merged_note_looks_at_every_source_once_more_right_before_returning(tmp_path, monkeypatch):
    w = DelWorld(tmp_path, keys=TWO, mode="note", size=3, mem_cfg=dict(note_chars=2400, note_free_gate=False))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids, done, real, calls = w.doomed("proj:p-a"), [], a.runner._sources_blocked, []

    def blocked(*args):
        out = real(*args)
        calls.append(1)
        if len(calls) == 2:                                         # 返回前那一次核完以后
            done.append(w.delete("proj:p-a"))
        return out

    monkeypatch.setattr(a.runner, "_sources_blocked", blocked)
    out = a.prefetch(Q, session_id="s1")
    assert done and done[0].status == "complete"
    assert mark_of("proj:p-a") not in out and not any(i in out for i in ids), out
    assert leftovers(w, "proj:p-a", ids) == []


@pytest.mark.parametrize("ranked", [True, False])
def test_the_merge_itself_refuses_without_leaning_on_the_adapters_last_check(tmp_path, monkeypatch, ranked):
    """接头外面还有一道最后核对；这里直接调合并那一层，看它自己拦不拦得住。"""
    w = DelWorld(tmp_path, keys=TWO, mem_cfg=dict(recall_ranked_pages=ranked))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    store = a.mem.store if ranked else w.mem("proj:p-a").store          # 按名次分页：最后写的是当前区的聚合游标；旧合并：最后记的是另一个区的游标
    done, real = [], store.update_cursor

    def update(*args):
        real(*args)
        done.append(w.delete("proj:p-a"))

    monkeypatch.setattr(store, "update_cursor", update)
    out = a._multi("recall", {"query": Q}, list(TWO))
    assert done and done[0].status == "complete"
    assert "history_deleted" in out and mark_of("proj:p-a") not in out, out


@pytest.mark.parametrize("entry", ["get_messages", "recall"])
def test_a_deletion_between_the_last_check_and_the_registration_is_not_recorded_as_returned(tmp_path, monkeypatch, entry):
    """删除落在 finish_read 开头核完删除版本之后、登记「交出」之前：靠最后那次和登记同在一个写事务里的核对拦住。"""
    w = DelWorld(tmp_path)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    call(a, "recall", {"query": Q})                                  # 先读一次，当前工作区的工具面建好
    turn(a, 2, Q)
    sf = a._surfaces["life"]
    ids, done, real = w.doomed("life"), [], sf.acc._evaluate
    before = returned_rows(w.db)

    def evaluate(ident):
        out = real(ident)
        if not done and sys._getframe(1).f_code.co_name == "finish_read":
            done.append(w.delete("life"))
        return out

    monkeypatch.setattr(sf.acc, "_evaluate", evaluate)
    res = sf.call(entry, {"ids": ids} if entry == "get_messages" else {"query": Q}, sf.bind())
    assert done and done[0].status == "complete"
    assert res.status == "error" and res.reason == "history_deleted" and mark_of("life") not in res.text, res
    assert returned_rows(w.db) == before
    assert leftovers(w, "life", ids) == []


def test_a_cross_workspace_note_leaves_no_ids_of_the_other_workspace_in_this_one(tmp_path):
    """便条读了两个区，事后删另一个区的对话：当前区的登记里本来就不记那边的消息编号，所以删得干净。"""
    w = DelWorld(tmp_path, keys=TWO, mode="note", size=3, mem_cfg=dict(note_chars=2400, note_free_gate=False))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids = w.doomed("proj:p-a")
    out = a.prefetch(Q, session_id="s1")
    assert mark_of("proj:p-a") in out
    assert w.delete("proj:p-a").status == "complete"
    assert leftovers(w, "proj:p-a", ids) == []
