"""读取和删除撞在一起：便条、recall、续读、get_messages、跨区各条路，停在走过的行上删（装置见 delete_during_read_harness.py；默认抽停点，YUANWEI_EVERY_LINE=1 走每一行）。全部自造数据。"""
import re

import pytest

from delete_during_read_harness import DelWorld, mark_of, sweep
from test_hermes_workspace import call, turn

Q = "预算相关的事情"


def cursor_of(text):
    return re.search(r"cursor=([^\s）〕\"]+)", text).group(1)


def tool(adapter, name, args):
    return call(adapter, name, args).get("text", "")


def recall_first(tmp, keys=("life",), **cfg):
    w = DelWorld(tmp, keys=keys, **cfg)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    return w, lambda: tool(a, "recall", {"query": Q})


def recall_more(tmp, keys=("life",), of=None, **kw):
    kw.setdefault("n", 8)
    kw.setdefault("size", 40)
    kw.setdefault("mem_cfg", dict(recall_page_tokens=600, neighbors=0))
    w = DelWorld(tmp, keys=keys, **kw)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    first = tool(a, "recall", {"query": Q})
    cur = cursor_of(first) if of is None else re.search(r"cursor=(W%d~\S+?)(?=[\s）]|$)" % keys.index(of), first).group(1)        # 旧合并路径：续读各工作区各自的游标
    return w, lambda: tool(a, "recall", {"cursor": cur})


def recall_legacy(tmp):
    return recall_first(tmp, mem_cfg=dict(recall_ranked_pages=False))


def recall_legacy_more(tmp):
    return recall_more(tmp, size=40, mem_cfg=dict(recall_ranked_pages=False, recall_page_chars=200))


def get_ids(tmp, keys=("life",), ask=None, **kw):
    w = DelWorld(tmp, keys=keys, **kw)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    asked = w.doomed(ask or keys[0])                                 # 编号只在它自己的工作区查得到
    return w, lambda: tool(a, "get_messages", {"ids": asked})


def get_more(tmp, keys=("life",)):
    w = DelWorld(tmp, keys=keys, n=6, size=30, mem_cfg=dict(get_messages_page_tokens=120))
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    ids = w.doomed("life")
    first = tool(a, "get_messages", {"ids": ids})
    return w, lambda: tool(a, "get_messages", {"cursor": cursor_of(first)})


def note(tmp, keys=("life",), chars=900, **kw):
    kw.setdefault("n", 6)
    kw.setdefault("size", 30)
    w = DelWorld(tmp, keys=keys, mode="note", mem_cfg=dict(note_chars=chars, note_free_gate=False), **kw)
    a = w.adapter("/elsewhere")
    turn(a, 1, Q)
    return w, lambda: a.prefetch(Q, session_id="s1")


TWO = ("life", "proj:p-a")
SINGLE = {"recall": recall_first, "recall-next": recall_more, "recall-legacy": recall_legacy, "recall-legacy-next": recall_legacy_more,
          "get_messages": get_ids, "get_messages-next": get_more, "note": note}
CROSS = {"recall": lambda t, v: recall_first(t, TWO), "recall-next": lambda t, v: recall_more(t, TWO, n=12), "get_messages": lambda t, v: get_ids(t, TWO, ask=v),
         "note": lambda t, v: note(t, TWO, size=3, chars=2400),
         "recall-legacy": lambda t, v: recall_first(t, TWO, mem_cfg=dict(recall_ranked_pages=False)),             # 旧合并路径
         "recall-legacy-next": lambda t, v: recall_more(t, TWO, of=v, size=40, mem_cfg=dict(recall_ranked_pages=False, recall_page_chars=200))}


@pytest.mark.parametrize("path", sorted(SINGLE))
def test_delete_at_every_line_of_a_read_in_one_workspace(tmp_path, path):
    plain, points, bad = sweep(SINGLE[path], "life", tmp_path)
    assert mark_of("life") in plain and points > 10, plain          # 这条路确实交得出那段话，装置才有东西可看
    assert bad == [], "%d 处／%d 行：%r" % (len(bad), points, bad[:12])


@pytest.mark.parametrize("victim", TWO)
@pytest.mark.parametrize("path", sorted(CROSS))
def test_delete_at_every_line_of_a_read_across_workspaces(tmp_path, path, victim):
    plain, points, bad = sweep(lambda t: CROSS[path](t, victim), victim, tmp_path)
    assert mark_of(victim) in plain and points > 10, plain
    assert bad == [], "%d 处／%d 行：%r" % (len(bad), points, bad[:12])
