"""读几个工作区时的旧合并路径（get_messages、挂接、不按名次分页的 recall）：不交刚删掉的话、不超宿主单次上限、只给真正交出去的工作区登记。全部自造数据。"""
import hashlib
import json
import re

import pytest

from delete_during_read_harness import NAMES, DelWorld, leftovers, mark_of
from helpers2 import fill
from test_hermes_workspace import World, call, turn
from yuanwei import hermes_workspace as HW
from yuanwei import hosts as H

KEYS = ("life", "proj:p-a", "proj:p-b")
PATH = H.profile("hermes").paths["mcp_return"]


def shared_world(tmp, texts, mode="tools_only", **mem_cfg):
    """每个工作区同样的会话名和消息号（编号就一样，get_messages 能一次从几个区取到），正文各自的。"""
    w = World(tmp, scope="all_open", seed=False, mem_cfg=mem_cfg)
    w.cfg["mode"] = mode
    for key, body in texts.items():
        fill(w.mem(key), "seed", body, host="hermes")
        HW.remember(str(w.home), {"key": key, "kind": "life" if key == "life" else "project", "label": NAMES[key], "reason": None})
    return w


def ids_of(w, key="life"):
    return [r["msg_id"] for r in w.mem(key).store.list_messages(key)]


def opened(w, session="s1"):
    a = w.adapter("/elsewhere", session=session)
    turn(a, 1, "取原话")
    return a


def logged(w, key, kind):
    return [json.loads(r[0]) for r in w.mem(key).store.conn.execute("SELECT detail FROM read_log WHERE ns=? AND kind=? ORDER BY id", (key, kind))]


@pytest.mark.parametrize("mode", ["tools_only", "note"])
def test_a_deletion_right_after_the_first_workspace_was_read_is_not_delivered(tmp_path, monkeypatch, mode):
    w = DelWorld(tmp_path, keys=("life", "proj:p-a"), mode=mode)
    a = opened(w)
    ids, done = w.doomed("life"), []
    sf = a._surfaces["life"]
    real = sf._call

    def after(*args, **kw):
        out = real(*args, **kw)
        if not done:
            done.append(w.delete("life"))
        return out

    monkeypatch.setattr(sf, "_call", after)
    out = call(a, "get_messages", {"ids": ids})
    assert done and done[0].status == "complete"
    assert out["status"] == "error" and mark_of("life") not in out["text"], out
    assert leftovers(w, "life", ids) == []
    assert logged(w, "life", "returned") == []


@pytest.mark.parametrize("mode", ["tools_only", "note"])
def test_one_long_message_across_workspaces_stays_within_the_hosts_single_return_limit(tmp_path, mode):
    def world(tmp, size):
        w = World(tmp, scope="all_open", seed=False, mem_cfg=dict(get_messages_page_tokens=40000, long_limit=200000))
        w.cfg["mode"] = mode
        for key in ("life", "proj:p-a"):
            body = "a" * size if key == "life" else "别的区的一句话"
            fill(w.mem(key), "long-" + key, [body], host="hermes")
            HW.remember(str(w.home), {"key": key, "kind": "life" if key == "life" else "project", "label": NAMES[key], "reason": None})
        return w

    probe = world(tmp_path / "probe", 49000)
    probe.cfg["read_scope"] = "isolated"
    one = call(opened(probe), "get_messages", {"ids": ids_of(probe)})
    assert one["status"] == "ok" and "cursor=" not in one["text"], one["text"][-200:]
    limit = max(n for n in range(49000, 50001) if H.fits(PATH, "a" * n)[0])      # 宿主上限扣掉预留以后能放多少字符
    size = 49000 + (limit - 10 - len(one["text"]))                      # 只读一个区时离上限只差 10 个字符：加上工作区标题就超了
    w = world(tmp_path / "real", size)
    a = opened(w)
    args, got = {"ids": ids_of(w)}, ""
    for _ in range(5):
        out = call(a, "get_messages", args)
        assert out["status"] == "ok", out
        assert H.fits(PATH, out["text"])[0], len(out["text"])
        got += "".join(re.findall(r"a{20,}", out["text"]))
        more = re.findall(r"cursor=(W\d+~\S+)", out["text"])
        if not more:
            break
        args = {"cursor": more[0]}
    assert got == "a" * size                                            # 缩小的页接着读能读全


def test_workspaces_that_are_cut_off_are_not_registered_as_delivered(tmp_path):
    w = shared_world(tmp_path, {k: [NAMES[k] + "开头" + "长" * 20000] for k in KEYS}, get_messages_page_tokens=30000, long_limit=200000)
    a = opened(w)
    out = call(a, "get_messages", {"ids": ids_of(w)})
    assert out["status"] == "ok" and H.fits(PATH, out["text"])[0]
    assert "〔工作区：生活〕" in out["text"] and "〔工作区：甲项目〕" in out["text"] and "〔工作区：乙项目〕" not in out["text"]
    assert "还有 1 个工作区的结果没放进来" in out["text"]
    for key in KEYS[:2]:
        start = out["text"].index("〔工作区：%s〕" % NAMES[key])
        end = out["text"].index("\n〔工作区：甲项目〕") if key == "life" else out["text"].index("\n（还有 1 个")
        section = out["text"][start:end]
        fp = hashlib.sha256(section.encode()).hexdigest()[:16]
        assert [d["fingerprint"] for d in logged(w, key, "assembled")] == [fp]          # 指纹是这个区实际交出的那一段
        assert [d["fingerprint"] for d in logged(w, key, "returned") if "fingerprint" in d] == [fp]
    assert logged(w, "proj:p-b", "assembled") == [] and logged(w, "proj:p-b", "returned") == []


def test_a_cut_off_workspace_keeps_no_delivered_mark_on_its_continuation_cursor(tmp_path):
    texts = {k: ["%s第%d句：预算相关" % (NAMES[k], i) + "长" * 900 for i in range(40)] for k in KEYS}
    # 每个区一页约两万字符
    w = shared_world(tmp_path, texts, recall_ranked_pages=False, recall_page_chars=20000, long_limit=200000, total_budget=40000, recall_budget=40000, first_budget=26000)
    a = opened(w)
    out = call(a, "recall", {"query": "预算相关"})
    assert out["status"] == "ok" and H.fits(PATH, out["text"])[0]
    assert "〔工作区：乙项目〕" not in out["text"] and "还有 1 个工作区的结果没放进来" in out["text"], out["text"][-200:]
    marks = {k: [json.loads(r[0])["delivered"] for r in w.mem(k).store.conn.execute("SELECT data FROM cursors WHERE ns=? AND kind='recall'", (k,))] for k in KEYS}
    assert all(m and all(x for x in m) for m in (marks["life"], marks["proj:p-a"])), marks
    assert marks["proj:p-b"] == [{}], marks["proj:p-b"]
    assert logged(w, "proj:p-b", "returned") == []


def test_when_even_one_shrunken_page_cannot_fit_it_says_so(tmp_path, monkeypatch):
    w = shared_world(tmp_path, {k: [NAMES[k] + "的一句话"] for k in KEYS[:2]})
    a = opened(w)
    real = H.fits
    monkeypatch.setattr(H, "fits", lambda path, text: (False, {}) if "〔读取范围" in text else real(path, text))
    out = call(a, "get_messages", {"ids": ids_of(w)})
    assert out["status"] == "error" and "装不进" in out["text"] and "一句话" not in out["text"], out
    for key in KEYS[:2]:
        assert logged(w, key, "assembled") == [] and logged(w, key, "returned") == []


def test_a_permission_taken_away_while_merging_stops_the_whole_call(tmp_path, monkeypatch):
    w = shared_world(tmp_path, {k: [NAMES[k] + "的一句话"] for k in KEYS[:2]})
    a = opened(w)
    sf = a._surfaces["life"]
    real, done = sf.commit, []

    def commit(*args):
        out = real(*args)
        done.append(1)
        w.mem("proj:p-a").set_read_permission(False)
        return out

    monkeypatch.setattr(sf, "commit", commit)
    out = call(a, "get_messages", {"ids": ids_of(w)})
    assert done and out["status"] in ("refused", "error") and "一句话" not in out["text"], out
    assert [d for d in logged(w, "life", "injection_failed")]                      # 已经登记的记成交付失败


@pytest.mark.parametrize("change", ["deletion", "permission"])
def test_a_source_that_changes_after_it_was_registered_stops_the_whole_call(tmp_path, monkeypatch, change):
    w = shared_world(tmp_path, {k: [NAMES[k] + "的一句话"] for k in KEYS[:2]})
    a = opened(w)
    call(a, "get_messages", {"ids": ids_of(w)})                      # 先读一次，两个工作区的工具面都建好
    turn(a, 2, "再取一次")
    last = a._surfaces["proj:p-a"]
    real, done = last.commit, []
    life = w.mem("life")

    def commit(*args):
        out = real(*args)
        if change == "permission":
            life.set_read_permission(False)
        else:
            from yuanwei.deletion import DeletionService, legacy_conv_id
            svc = DeletionService(life.db_path, config_dir=life.config_dir, clock=life.clock)
            try:
                svc.delete_conversation(legacy_conv_id("hermes", "seed", ""))
            finally:
                svc.close()
        done.append(1)
        return out

    monkeypatch.setattr(last, "commit", commit)
    out = call(a, "get_messages", {"ids": ids_of(w) if change == "permission" else ids_of(w, "proj:p-a")})
    assert done and out["status"] in ("refused", "error") and "一句话" not in out["text"], out
    assert logged(w, "proj:p-a", "injection_failed")
