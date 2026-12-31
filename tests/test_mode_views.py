"""两个接头共用一个 Memory（同一进程里两个机器人读同一个库的同一个工作区）时，各用各的模式，谁也不改谁的。全部自造数据，断网。"""
import re

import pytest

from test_hermes_workspace import World, call, turn
from yuanwei import Config

LONG = {k: ["%s第%d条：预算相关的一长串说明。" % (n, i) + "补充说明" * 12 for i in range(30)] for k, n in (("life", "生活"), ("proj:p-a", "甲项目"), ("proj:p-b", "乙项目"))}
WANT = {"note": (2, 8000, True), "tools_only": (1, 0, False)}


def switches(cfg):
    return cfg.search_version, cfg.recall_min_budget, cfg.act_reminder


def open_adapter(w, mode, session):
    w.cfg["mode"] = mode
    a = w.adapter("/work/a", session=session)
    turn(a, 1, "预算")
    call(a, "recall", {"query": "预算"})                        # 别的工作区在第一次读时才打开
    return a


def quoted(text):
    return len(re.findall(r"第\d+条：", text))


@pytest.mark.parametrize("first,second", [("note", "tools_only"), ("tools_only", "note")])
def test_two_bots_sharing_one_memory_keep_their_own_mode_in_either_order(tmp_path, first, second):
    w = World(tmp_path, scope="all_open", texts=LONG)
    one = open_adapter(w, first, "one")
    two = open_adapter(w, second, "two")
    for a, mode in ((one, first), (two, second)):
        assert len(a._mems) == 3
        for m in [a.mem] + list(a._mems.values()):
            assert switches(m.cfg) == WANT[mode], mode
            assert m._reader.cfg is m.cfg
        assert switches(a.runner.mem.cfg) == WANT[mode]
        assert all(switches(sf.mem.cfg) == WANT[mode] for sf in a._surfaces.values())
    for mem in w.mems.values():                                   # 工厂给的那一个对象没被改过
        assert switches(mem.cfg) == (None, None, None) and switches(mem._reader.cfg) == (None, None, None)


def test_a_small_budget_is_not_raised_by_the_other_bots_note_mode(tmp_path):
    alone = World(tmp_path / "alone", scope="isolated", texts=LONG)
    base = open_adapter(alone, "tools_only", "one")
    turn(base, 2, "预算")
    want = call(base, "recall", {"query": "预算相关", "budget": 100})["text"]

    w = World(tmp_path / "both", scope="isolated", texts=LONG)
    note = open_adapter(w, "note", "one")
    tools = open_adapter(w, "tools_only", "two")
    turn(tools, 2, "预算")
    got = call(tools, "recall", {"query": "预算相关", "budget": 100})["text"]
    assert quoted(got) == quoted(want) and len(got) < 2500
    turn(note, 2, "预算")
    wide = call(note, "recall", {"query": "预算相关", "budget": 100})["text"]
    assert quoted(wide) > quoted(got)                             # 便条那一个机器人照旧抬到下限


def test_values_written_in_the_config_win_for_every_mode(tmp_path):
    cfg = dict(search_version=1, recall_min_budget=5000, act_reminder=False)
    w = World(tmp_path, scope="all_open", mem_cfg=cfg)
    for a in (open_adapter(w, "note", "one"), open_adapter(w, "tools_only", "two")):
        for m in a._mems.values():
            assert switches(m.cfg) == (1, 5000, False)


def test_the_write_side_configuration_is_untouched(tmp_path):
    w = World(tmp_path, scope="all_open")
    w.mem("proj:p-a")
    before = w.mems["proj:p-a"].cfg
    a = open_adapter(w, "note", "one")
    assert w.mems["proj:p-a"].cfg is before and before.write_snapshot() == Config().write_snapshot()
    assert a.mem.cfg.write_snapshot() == before.write_snapshot() and a.mem.cfg.config_version() == before.config_version()
    a.sync_turn("预算", "好的", session_id="one", messages=[{"role": "user", "content": "预算"}, {"role": "assistant", "content": "好的"}])
    assert [m["content"] for m in w.mems["proj:p-a"].store.list_messages("proj:p-a")][-2:] == ["预算", "好的"]
