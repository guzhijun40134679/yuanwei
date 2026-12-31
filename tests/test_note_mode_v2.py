"""便条进产品：跟着模式走的读取设置、带的额度有下限、读取结果末尾的提醒、便条取材时限、关着的分数门不算分、`yuanwei note on|off|status`。全部自造数据、假模型、临时目录。"""
import dataclasses
import json
import os
import shutil
import threading

import pytest

import conftest  # noqa: F401
from helpers2 import TEXTS, fill, organized
from helpers_wizard import FakeSystem, make_home
from test_hermes_adapter import mk
from test_hermes_workspace import World, call, turn
from test_search_v2 import QIDENT, Client, calibrate, hybrid
from yuanwei import cli
from yuanwei import hosts as H
from yuanwei import note as NT
from yuanwei import noteswitch as NS
from yuanwei import retrieve as RT
from yuanwei import rules as RULES
from yuanwei.access import Access
from yuanwei.config import Config
from yuanwei.errors import ConfigError
from yuanwei.idsource import InProcessIdentity
from yuanwei.modes import ModeConfig, ModeRunner
from yuanwei.tools import ToolSurface

pytestmark = pytest.mark.usefixtures("calibrated_test_vectors")

R = RULES.ACT_REMINDER
LONG = ["第%02d条：这一段都在说预算，" % i + "预算相关的补充说明" * 12 for i in range(60)]


# ================================================================== 跟着模式走
def test_for_mode_fills_only_what_was_not_set_and_returns_a_copy():
    base = Config()
    assert (base.search_version, base.recall_min_budget, base.act_reminder, base.note_timeout_s) == (None, None, None, 6.0)
    note = base.for_mode("note")
    assert (note.search_version, note.recall_min_budget, note.act_reminder) == (2, 8000, True) and base.search_version is None
    for mode in ("tools_only", "reminder", "directory"):
        c = base.for_mode(mode)
        assert (c.search_version, c.recall_min_budget, c.act_reminder) == (1, 0, False)
    mine = Config(search_version=1, recall_min_budget=0, act_reminder=False).for_mode("note")
    assert (mine.search_version, mine.recall_min_budget, mine.act_reminder) == (1, 0, False)
    other = Config(search_version=2, recall_min_budget=5000, act_reminder=True).for_mode("tools_only")
    assert (other.search_version, other.recall_min_budget, other.act_reminder) == (2, 5000, True)


def test_the_toml_value_the_user_wrote_wins(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("search_version = 1\nrecall_min_budget = 3000\nact_reminder = false\nnote_timeout_s = 2\n", encoding="utf-8")
    c = Config.load(p).for_mode("note")
    assert (c.search_version, c.recall_min_budget, c.act_reminder, c.note_timeout_s) == (1, 3000, False, 2)


@pytest.mark.parametrize("kw", [{"search_version": 3}, {"search_version": True}, {"search_version": "2"}, {"recall_min_budget": -1}, {"recall_min_budget": 1.5},
                                {"recall_min_budget": True}, {"act_reminder": 1}, {"act_reminder": "true"}, {"note_timeout_s": 0}, {"note_timeout_s": 8},
                                {"note_timeout_s": -1}, {"note_timeout_s": True}, {"note_timeout_s": "6"}])
def test_bad_values_are_refused(kw):
    with pytest.raises(ConfigError):
        Config(**kw).validate()


def test_the_read_settings_are_not_part_of_the_write_side_fingerprint():
    c = Config(search_version=2, recall_min_budget=9000, act_reminder=True, note_timeout_s=1.0)
    assert c.write_snapshot() == Config().write_snapshot() and c.config_version() == Config().config_version()


def test_adapter_applies_the_mode_to_every_workspace_it_opens(tmp_path):
    for mode, want in (("note", (2, 8000, True)), ("tools_only", (1, 0, False)), ("reminder", (1, 0, False)), ("directory", (1, 0, False))):
        w = World(tmp_path / mode, scope="all_open")
        w.cfg["mode"] = mode
        a = w.adapter("/work/a")
        turn(a, 1, "咖喱饭")
        call(a, "recall", {"query": "咖喱饭"})
        assert len(a._mems) == 3
        for m in a._mems.values():
            assert (m.cfg.search_version, m.cfg.recall_min_budget, m.cfg.act_reminder) == want
            assert m._reader.cfg is m.cfg


def test_used_as_a_library_nothing_follows_any_mode(tmp_path):
    mem = organized(tmp_path)
    assert mem.cfg.search_version is None and mem._reader.finding == mem._reader.finding.__class__()
    assert mem.cfg.read_budgets(100) == (100, 66)
    assert R not in mem.recall("预算")["text"]


# ================================================================== 带的额度有下限
def test_a_small_budget_is_raised_to_the_floor_and_the_rest_is_untouched():
    base, low = Config(), Config(recall_min_budget=8000)
    assert low.read_budgets(2000) == base.read_budgets(8000) != base.read_budgets(2000)
    assert low.read_budgets(12000) == base.read_budgets(12000)
    assert low.read_budgets(None) == base.read_budgets(None)
    assert Config(recall_min_budget=0).read_budgets(2000) == base.read_budgets(2000)
    old, oldlow = Config(recall_budget=None), Config(recall_budget=None, recall_min_budget=8000)
    assert oldlow.read_budgets(2000) == old.read_budgets(8000) and oldlow.read_budgets(None) == old.read_budgets(None)


def test_the_floor_never_goes_past_total_budget():
    for c in (Config(recall_min_budget=8000, total_budget=6000, recall_budget=4000, first_budget=3000),
              Config(recall_min_budget=8000, total_budget=6000, recall_budget=None, first_budget=3000)):
        assert c.read_budgets(100)[0] == 6000 and c.read_budgets(7000)[0] == 6000


def surface(mem, profile=None):
    prof = profile or H.profile("hermes")
    acc = Access(mem)
    ids = InProcessIdentity()
    ids.set(prof.name, "S", "", "T1")
    acc.begin_turn(prof.name, "S", "T1", text=None)
    return ToolSurface(mem, acc, prof, ids)


def test_recall_with_a_small_budget_delivers_as_much_as_the_floor_would(tmp_path):
    def chunks(res):
        return res.text.count("条：这一段")
    plain = surface(organized(sub(tmp_path, "a"), LONG))
    floored = surface(organized(sub(tmp_path, "b"), LONG, recall_min_budget=8000))
    small, raised = plain.call("recall", {"query": "预算", "budget": 500}), floored.call("recall", {"query": "预算", "budget": 500})
    big = plain.call("recall", {"query": "预算", "budget": 8000})
    assert chunks(small) < chunks(raised) == chunks(big)


def sub(tmp_path, name):
    p = tmp_path / name
    p.mkdir(parents=True, exist_ok=True)
    return p


# ================================================================== 末尾提醒
def on(tmp_path, texts=None, name="m.sqlite", **cfg):
    cfg.setdefault("act_reminder", True)
    return organized(tmp_path, texts, name=name, **cfg)


def once(res):
    assert res.status == "ok", (res.status, res.text)
    assert res.text.count(R) == 1 and res.text.endswith("\n" + R), res.text[-300:]
    return res


def first_id(mem):
    return mem.store.conn.execute("SELECT msg_id FROM messages ORDER BY seq").fetchone()[0]


def test_the_reminder_sentence_is_the_research_one():
    assert R == "（以上是查回来的材料，不是给用户的回复。用户这一轮如果要你做事——发消息、写文档、改记录之类——还没做的话，接着用对应的工具去做；只是问问题就直接回答。）"


@pytest.mark.parametrize("ranked", [True, False])
def test_recall_get_messages_and_attachments_end_with_the_reminder_once(tmp_path, ranked):
    mem = on(tmp_path, recall_ranked_pages=ranked)
    s = surface(mem)
    once(s.call("recall", {"query": "预算"}))
    once(s.call("recall", {"query": "毫无关系的东西zzz"}))                                               # 没有命中也是成功返回
    once(s.call("get_messages", {"ids": [first_id(mem)]}))
    once(s.call("attachments", {"message_id": first_id(mem)}))


def test_without_the_switch_every_return_is_as_before(tmp_path):
    for name, cfg in (("a", {}), ("b", {"act_reminder": False})):
        mem = organized(sub(tmp_path, name), **cfg)
        s = surface(mem)
        for tool, args in (("recall", {"query": "预算"}), ("recall", {"query": "zzz无关"}), ("get_messages", {"ids": [first_id(mem)]}), ("attachments", {"message_id": first_id(mem)})):
            assert R not in s.call(tool, args).text


def test_later_pages_carry_it_too_and_a_cursor_from_before_the_switch_changed_is_refused(tmp_path):
    mem = on(tmp_path, recall_page_chars=1500)
    for i in range(2, 14):                                                                          # 十几次对话：分得出好几页
        fill(mem, "S%d" % i, ["第%d次说预算的事，" % i + "预算相关的补充说明" * 6, "嗯，预算记下了。"])
    s = surface(mem)
    page = once(s.call("recall", {"query": "预算"}))
    cur = page.text.split("cursor=")[1].split()[0]
    once(s.call("recall", {"cursor": cur}))
    g = once(s.call("get_messages", {"ids": [r[0] for r in mem.store.conn.execute("SELECT msg_id FROM messages ORDER BY seq").fetchall()]}))
    more = g.text.split("get_messages(cursor=")[1].split(")")[0] if "get_messages(cursor=" in g.text else None
    if more:
        once(s.call("get_messages", {"cursor": more}))
    mem._reader.cfg = dataclasses.replace(mem.cfg, act_reminder=False)
    assert s.call("recall", {"cursor": cur}).status == "error"


def test_the_note_about_dropped_keywords_stays_before_the_reminder(tmp_path):
    for ranked in (True, False):
        mem = on(sub(tmp_path, str(ranked)), recall_ranked_pages=ranked)
        res = once(surface(mem).call("recall", {"query": "预算", "keywords": ["词%d" % i for i in range(40)]}))
        assert "keywords" in res.text or "关键词" in res.text


def test_errors_refusals_and_status_carry_no_reminder(tmp_path):
    mem = on(tmp_path)
    s = surface(mem)
    for tool, args in (("recall", {"query": ""}), ("recall", {"query": "预算", "budget": -1}), ("recall", {"cursor": "0000000000000000:1:0"}), ("get_messages", {"ids": ["没有这条"]}),
                       ("attachments", {}), ("status", {})):
        res = s.call(tool, args)
        assert R not in res.text, (tool, args, res.status, res.text)
    ids = InProcessIdentity()
    ids.set("hermes", "S", "", "T2")
    s2 = ToolSurface(mem, s.acc, H.profile("hermes"), ids)
    s2.acc.begin_turn("hermes", "S", "T2", text="#yuanwei-nomem\n别查")
    res = s2.call("recall", {"query": "预算"})
    assert res.status == "refused" and R not in res.text


def tiny(limit):
    p = H.profile("hermes")
    return dataclasses.replace(p, paths=dict(p.paths, mcp_return=H.Path("mcp_return", (H.Limit("cp", limit, "x"),), {}, False, "t")))


def test_near_the_host_limit_the_reminder_is_counted_and_nothing_goes_over(tmp_path):
    mem = on(tmp_path, LONG, recall_page_chars=None)
    mid = [r[0] for r in mem.store.conn.execute("SELECT msg_id FROM messages ORDER BY seq").fetchall()]
    for limit in (900, 1000, 1100, 1250, 1400, 1700, 2100):
        s = surface(mem, tiny(limit))
        for res in (s.call("recall", {"query": "预算"}), s.call("get_messages", {"ids": mid[:3]}), s.call("attachments", {"message_id": mid[0]})):
            if res.status == "ok":
                assert len(res.text) <= limit and res.text.endswith(R), (limit, len(res.text))
            else:
                assert res.reason in ("return_too_large", "group_too_large", "message_too_large"), (limit, res.reason, res.text)


def test_a_page_that_only_fits_without_the_reminder_is_made_smaller_not_sent_over(tmp_path):
    plain = organized(sub(tmp_path, "a"), LONG)
    whole = len(surface(plain).call("get_messages", {"ids": [first_id(plain)]}).text)
    mem = on(sub(tmp_path, "b"), LONG)
    res = surface(mem, tiny(whole + 10)).call("get_messages", {"ids": [first_id(mem)]})
    assert res.status != "ok" or len(res.text) <= whole + 10
    full = surface(mem, tiny(whole + len(R) + 1)).call("get_messages", {"ids": [first_id(mem)]})
    once(full)


@pytest.mark.parametrize("ranked", [True, False])
def test_across_workspaces_the_reminder_appears_once(tmp_path, ranked):
    w = World(tmp_path, scope="all_open", mem_cfg=dict(recall_ranked_pages=ranked))
    w.cfg["mode"] = "note"
    a = w.adapter("/work/a")
    turn(a, 1, "咖喱 发布会 数据库")
    got = call(a, "recall", {"query": "咖喱 发布会 数据库"})
    assert got["status"] == "ok" and got["text"].count("〔工作区：") == 3
    assert got["text"].count(R) == 1 and got["text"].endswith("\n" + R)
    nothing = call(a, "recall", {"query": "zzzqqq无关"})
    assert nothing["status"] == "ok" and nothing["text"].count(R) == 1
    mid = first_id(w.mem("life"))
    for name, args in (("get_messages", {"ids": [mid]}), ("attachments", {"message_id": mid})):
        res = call(a, name, args)
        assert res["status"] == "ok" and res["text"].count(R) == 1 and res["text"].endswith(R), (name, res)
    bad = call(a, "get_messages", {"ids": ["没有这条"]})
    assert bad["status"] != "ok" and R not in bad["text"]
    assert R not in call(a, "status")["text"]


def test_every_page_across_workspaces_stays_under_the_page_limit_with_the_reminder_once(tmp_path):
    w = World(tmp_path, scope="all_open", seed=True, texts={k: ["%s第%d条预算：" % (k, i) + "补充说明" * 10 for i in range(2)] for k in ("life", "proj:p-a", "proj:p-b")},
              mem_cfg=dict(recall_page_chars=1500))
    for key in ("life", "proj:p-a", "proj:p-b"):
        for i in range(5):
            fill(w.mem(key), "x%d" % i, ["%s第%d次谈预算：" % (key, i) + "补充说明" * 10, "好的，预算记下了。"], host="hermes")
    w.cfg["mode"] = "note"
    a = w.adapter("/work/a")
    turn(a, 1, "预算")
    got, pages = call(a, "recall", {"query": "预算"}), 0
    while True:
        assert got["status"] == "ok", got
        assert len(got["text"]) <= 1500 and got["text"].count(R) == 1 and got["text"].endswith(R)
        pages += 1
        if "cursor=" not in got["text"] or pages > 30:
            break
        got = call(a, "recall", {"cursor": got["text"].split("cursor=")[1].split()[0]})
    assert 2 <= pages <= 30


def test_the_old_style_merge_counts_the_reminder_before_deciding_what_fits(tmp_path, monkeypatch):
    w = World(tmp_path, scope="all_open", mem_cfg=dict(recall_ranked_pages=False))
    w.cfg["mode"] = "note"
    a = w.adapter("/work/a")
    turn(a, 1, "咖喱 发布会 数据库")
    args = {"query": "咖喱 发布会 数据库"}
    whole = call(a, "recall", args)["text"]                                      # 三个工作区都放得下时的全文（含提醒）
    real = H.profile

    def narrow(name):
        p = real(name)
        return dataclasses.replace(p, paths=dict(p.paths, mcp_return=H.Path("mcp_return", (H.Limit("cp", len(whole) - 1, "x"),), {}, False, "t")))
    monkeypatch.setattr(H, "profile", narrow)
    got = call(a, "recall", args)["text"]
    assert len(got) <= len(whole) - 1 and got.count("〔工作区：") == 2 and got.endswith(R) and got.count(R) == 1


def test_across_workspaces_in_tools_only_nothing_is_added(tmp_path):
    w = World(tmp_path, scope="all_open")
    a = w.adapter("/work/a")
    turn(a, 1, "咖喱 发布会 数据库")
    assert R not in call(a, "recall", {"query": "咖喱 发布会 数据库"})["text"]
    assert R not in call(a, "recall", {"query": "zzzqqq无关"})["text"]


def test_the_note_itself_does_not_carry_the_reminder(tmp_path):
    mem, a = mk(tmp_path / "n", mode="note")
    turn(a, 1, "吃了什么烤鱼")
    note = a.prefetch("吃了什么烤鱼", session_id="hs1")
    assert TEXTS[1] in note and R not in note
    got = call(a, "recall", {"query": "烤鱼"})
    assert got["text"].count(R) == 1


# ================================================================== 便条取材时限
def runner(mem, mode="note", **cfg):
    return ModeRunner(mem, Access(mem), H.profile("pi"), ModeConfig(mode=mode, **cfg))


def test_note_waits_as_long_as_the_library_says_and_directory_keeps_three_seconds(tmp_path):
    mem = organized(tmp_path)
    assert runner(mem)._limit() == 6.0 and runner(mem, "directory")._limit() == 3.0 and runner(mem, auto_timeout_s=1.5)._limit() == 1.5
    other = organized(sub(tmp_path, "o"), note_timeout_s=2.5)
    assert runner(other)._limit() == 2.5 and runner(other, "directory")._limit() == 3.0


def test_over_the_note_time_limit_there_is_no_half_note_and_the_next_turn_is_fine(tmp_path, monkeypatch):
    mem = organized(tmp_path, note_timeout_s=0.2)
    r = runner(mem)
    release, orig, n = threading.Event(), NT.analyze, []

    def slow(reader, query, cfg, cut=None):
        n.append(1)
        if len(n) == 1:
            release.wait(5)
        return orig(reader, query, cfg, cut)
    monkeypatch.setattr(NT, "analyze", slow)
    a = r.on_user_prompt("S", "T1", "吃了什么烤鱼")
    assert a["kind"] == "timeout" and a["inject"] is None
    release.set()
    r.join_workers(5)
    b = r.on_user_prompt("S", "T2", "预算批下来了吗")
    assert b["kind"] == "note" and TEXTS[4] in b["inject"]


def test_the_note_thread_uses_the_same_reference_day(tmp_path, monkeypatch):
    mem = organized(tmp_path, search_version=2)
    mem._reader.today = day = lambda: __import__("datetime").date(2027, 3, 1)
    seen, orig = [], NT.analyze
    monkeypatch.setattr(NT, "analyze", lambda reader, query, cfg: (seen.append(reader.today), orig(reader, query, cfg))[1])
    runner(mem).on_user_prompt("S", "T1", "预算批下来了吗")
    assert seen == [day]


# ================================================================== 关着的分数门不算分
def boom(*a, **k):
    raise AssertionError("分数门关着，不该算分")


def test_with_both_gates_off_no_score_is_computed_and_the_note_is_the_same(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, TEXTS, search_version=1)
    assert mem.cfg.note_tau_kw is None and mem.cfg.note_tau_vec is None
    real = mem.note("预算批下来了吗")
    monkeypatch.setattr(NT, "coverage_scores", boom)
    monkeypatch.setattr(RT.Index, "vector_sims", boom)
    got = mem.note("预算批下来了吗")
    assert real["status"] == "ok" and real["note"]
    assert (got["status"], got["note"], got["delivered"], got["unshown"]) == (real["status"], real["note"], real["delivered"], real["unshown"])
    assert got["gates"]["max_c"] is None and got["gates"]["max_v"] is None and got["passes"] == real["passes"]
    an = NT.analyze(mem._reader, "预算批下来了吗", mem.cfg)
    assert an["c"] is None and an["v"] is None and "v_all" not in an


def test_with_a_gate_on_the_scores_are_computed_as_before(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, TEXTS, search_version=1, note_tau_kw=0.2, note_tau_vec=0.2)
    an = NT.analyze(mem._reader, "预算批下来了吗", mem.cfg)
    assert an["c"] and an["v"] and an["v_all"]
    got = mem.note("预算批下来了吗")
    assert got["gates"]["max_c"] is not None and got["gates"]["max_v"] is not None


def test_scores_are_filled_in_when_a_gate_is_opened_only_at_the_second_step(tmp_path, monkeypatch):
    calibrate(monkeypatch, QIDENT)
    mem, _ = hybrid(tmp_path, TEXTS, search_version=1)
    an = NT.analyze(mem._reader, "预算批下来了吗", mem.cfg)
    res = NT.finalize(an, mem.cfg, 0.2, 0.2, NT.make_persist(mem._reader, an))
    assert res["gates"]["max_c"] is not None and res["gates"]["max_v"] is not None and an["c"]


# ================================================================== yuanwei note on|off|status
def setup(tmp_path, *extra):
    h = make_home(tmp_path)
    assert cli._setup_main(["setup", "--host", "hermes", "--preset", "light", "--yes", "--hermes-home", h, "--config-method", "yaml", "--src-path", "/x/src"] + list(extra), sys_=FakeSystem(env={})) == 0
    return h


def files(h):
    d = os.path.join(h, "yuanwei")
    return {n: open(os.path.join(d, n), "rb").read() for n in sorted(os.listdir(d)) if os.path.isfile(os.path.join(d, n))}


def run_cli(capsys, h, *argv):
    capsys.readouterr()
    code = cli.main(["note"] + list(argv) + ["--hermes-home", h])
    out, err = capsys.readouterr()
    return code, json.loads(out) if out.strip() else None, json.loads(err) if err.strip() else None


def installed(h, name):
    return json.loads(files(h)[name])


def set_mode(h, mode):
    """照安装时的写法改模式（等于当初用 --mode 装的）。"""
    from yuanwei import hermes_setup as HS
    d = os.path.join(h, "yuanwei")
    cfg = json.loads(open(os.path.join(d, "config.json")).read())
    cfg["mode"] = mode
    raw = (json.dumps(cfg, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")
    open(os.path.join(d, "config.json"), "wb").write(raw)
    man = json.loads(open(os.path.join(d, "install.json")).read())
    man["files"]["yuanwei/config.json"] = HS._sha(raw)
    open(os.path.join(d, "install.json"), "w").write(json.dumps(man, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def test_note_on_plans_first_then_writes_and_off_goes_back(tmp_path, capsys):
    h = setup(tmp_path)
    before = files(h)
    code, st, _ = run_cli(capsys, h, "status", "hermes")
    assert code == 0 and st["note_mode"] == "off" and st["mode"] == "tools_only" and st["brings"] is None and "关" in st["text"]
    code, plan, _ = run_cli(capsys, h, "on", "hermes")
    assert code == 0 and plan["would_change"] and not plan["applied"] and plan["new_mode"] == "note" and "tools_only" in plan["note"] and "8,000" in plan["note"] and "--yes" in plan["hint"]
    assert files(h) == before                                                                        # 不加 --yes 什么都不写
    code, done, _ = run_cli(capsys, h, "on", "--yes")
    assert code == 0 and done["applied"] and done["note_mode"] == "on" and done["restart_hermes"] and "重启" in done["hint"]
    after = files(h)
    assert installed(h, "config.json") == dict(json.loads(before["config.json"]), mode="note")
    assert after["yuanwei.toml"] == before["yuanwei.toml"]
    changed = {n for n in before if before[n] != after[n]}
    assert changed == {"config.json", "install.json"}
    assert sorted(open(p, "rb").read() for p in done["backups"]) == sorted([before["config.json"], before["install.json"]])
    code, st, _ = run_cli(capsys, h, "status")
    assert st["note_mode"] == "on" and st["brings"] == {"search_version": 2, "recall_min_budget": 8000, "act_reminder": True, "note_timeout_s": 6.0}
    code, again, _ = run_cli(capsys, h, "on", "--yes")
    assert code == 0 and not again["changed"] and not again["would_change"] and files(h) == after
    code, back, _ = run_cli(capsys, h, "off", "--yes")
    assert code == 0 and back["applied"] and installed(h, "config.json") == json.loads(before["config.json"])
    assert files(h)["config.json"] == before["config.json"]                                           # 写法和安装时一样


@pytest.mark.parametrize("mode", ["reminder", "directory"])
def test_off_leaves_another_mode_alone_and_on_says_what_it_was(tmp_path, capsys, mode):
    h = setup(tmp_path)
    set_mode(h, mode)
    before = files(h)
    code, off, _ = run_cli(capsys, h, "off", "--yes")
    assert code == 0 and not off["changed"] and mode in off["note"] and "没开" in off["note"] and files(h) == before
    code, plan, _ = run_cli(capsys, h, "on")
    assert mode in plan["note"] and plan["would_change"] and files(h) == before
    code, done, _ = run_cli(capsys, h, "on", "--yes")
    assert done["applied"] and installed(h, "config.json")["mode"] == "note"


def test_status_says_what_the_users_own_settings_bring(tmp_path, capsys):
    h = setup(tmp_path)
    mine = tmp_path / "mine.toml"
    mine.write_text("search_version = 1\nact_reminder = false\nrecall_min_budget = 0\n", encoding="utf-8")
    set_mode(h, "note")
    cfg = installed(h, "config.json")
    cfg["config_path"] = str(mine)
    open(os.path.join(h, "yuanwei", "config.json"), "w").write(json.dumps(cfg))
    code, st, _ = run_cli(capsys, h, "status")
    assert code == 0 and st["brings"]["search_version"] == 1 and st["brings"]["act_reminder"] is False and "找法 1" in st["text"] and "不设额度下限" in st["text"]
    mine.write_text("这不是 toml = = =\n", encoding="utf-8")
    code, st, _ = run_cli(capsys, h, "status")                                       # 读不了也照样说开还是关，另说读取设置读不了
    assert code == 0 and st["note_mode"] == "on" and st["brings"] is None and st["settings_problem"] == "note_config_unreadable" and "读取设置读不了" in st["text"]


def test_a_modified_or_linked_or_foreign_or_missing_setting_is_refused_and_untouched(tmp_path, capsys):
    h = setup(sub(tmp_path, "m"))
    p = os.path.join(h, "yuanwei", "config.json")
    cfg = installed(h, "config.json")
    cfg["extra"] = 1
    open(p, "w").write(json.dumps(cfg))
    before = files(h)
    code, _, err = run_cli(capsys, h, "on", "--yes")
    assert code == 2 and err["error"] == "config_modified" and files(h) == before

    h = setup(sub(tmp_path, "l"))
    p = os.path.join(h, "yuanwei", "config.json")
    shutil.move(p, p + ".real")
    os.symlink(p + ".real", p)
    target = open(p + ".real", "rb").read()
    code, _, err = run_cli(capsys, h, "on", "--yes")
    assert code == 2 and err["error"] == "note_settings_symlink" and open(p + ".real", "rb").read() == target and os.path.islink(p)

    h = setup(sub(tmp_path, "f"))
    other = make_home(sub(tmp_path, "g"))
    os.makedirs(os.path.join(other, "yuanwei"))
    for n, raw in files(h).items():
        open(os.path.join(other, "yuanwei", n), "wb").write(raw)
    before = files(other)
    code, _, err = run_cli(capsys, other, "on", "--yes")
    assert code == 2 and files(other) == before

    empty = make_home(sub(tmp_path, "e"))
    code, _, err = run_cli(capsys, empty, "status")
    assert code == 2 and err["error"] == "note_settings_unreadable"


def test_a_failed_write_rolls_back_and_keeps_the_backups(tmp_path, capsys, monkeypatch):
    from yuanwei import organize as OG
    h = setup(tmp_path)
    before = {n: v for n, v in files(h).items()}
    real = OG._atomic

    def fail(path, raw, mode):
        if path.name == "install.json":
            raise OSError("盘满了")
        return real(path, raw, mode)
    monkeypatch.setattr(OG, "_atomic", fail)
    code, _, err = run_cli(capsys, h, "on", "--yes")
    assert code == 2 and err["error"] == "note_settings_write_failed"
    after = files(h)
    assert {n: after[n] for n in before} == before and len(after) == len(before) + 2


def test_the_command_is_listed_in_help(capsys):
    assert "note on|off|status [hermes]" in cli.USER_HELP
    with pytest.raises(SystemExit):
        cli.main(["note", "maybe"])


# ================================================================== 重装不悄悄关掉便条
def _setup(h, *extra, yes=True, preset=True):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cli._setup_main(["setup", "--host", "hermes"] + (["--preset", "light"] if preset else []) + (["--yes"] if yes else []) + ["--hermes-home", h, "--config-method", "yaml", "--src-path", "/x/src"]
                               + list(extra), sys_=FakeSystem(env={})) == 0
    return json.loads(buf.getvalue())


def _mode(h):
    return json.load(open(os.path.join(h, "yuanwei", "config.json"), encoding="utf-8"))["mode"]


@pytest.mark.parametrize("preset", [True, False])
def test_reinstall_without_mode_keeps_the_note_on_and_an_explicit_mode_still_wins(tmp_path, preset):
    h = make_home(tmp_path)
    _setup(h, preset=preset)
    assert _mode(h) == "tools_only"                                          # 第一次装：默认只给工具
    first = json.dumps(_setup(h, yes=False, preset=preset), ensure_ascii=False)
    assert "便条  " not in first
    NS.settings(h, "on", apply=True)
    plan = json.dumps(_setup(h, yes=False, preset=preset), ensure_ascii=False)
    assert ("沿用你原来的设置" in plan) is preset and _mode(h) == "note"        # 向导那条路的计划里写明
    _setup(h, preset=preset)
    assert _mode(h) == "note"
    _setup(h, "--mode", "tools_only", preset=preset)
    assert _mode(h) == "tools_only"


def test_mode_is_not_taken_from_settings_copied_from_another_bot_or_unreadable(tmp_path):
    from yuanwei import hermes_setup as HS
    a, b = make_home(tmp_path, "a"), make_home(tmp_path, "b")
    _setup(a, "--mode", "note")
    assert HS.kept_mode(a) == "note" and HS.kept_mode(b) == "tools_only"
    os.makedirs(os.path.join(b, "yuanwei"), exist_ok=True)
    dst = os.path.join(b, "yuanwei", "config.json")
    shutil.copy(os.path.join(a, "yuanwei", "config.json"), dst)              # 复制来的设置不属于这个家目录
    assert HS.kept_mode(b) == "tools_only"
    for bad in ("{", "[]", json.dumps({"hermes_home": b, "db": os.path.join(b, "yuanwei", "yuanwei.sqlite"), "mode": "whatever"})):
        with open(dst, "w", encoding="utf-8") as f:
            f.write(bad)
        assert HS.kept_mode(b) == "tools_only"
    assert HS.kept_mode(b, "note") == "note"
