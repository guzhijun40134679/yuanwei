"""配置字段的次序、问句和原话里的日期识别、按本机时区取日期、相关度下限的标定记录。全部自造数据、假模型、临时目录。"""
import dataclasses
import datetime as dt
import hashlib
import json
import os
import time

import pytest

import conftest  # noqa: F401
from helpers import make_mem
from helpers2 import IDENT
from yuanwei import note as NT
from yuanwei import rank as RK
from yuanwei import relevance as RL
from yuanwei import relevance_diagnostics as RDG
from yuanwei import vectors as VX
from yuanwei import when as WH
from yuanwei.config import Config

# ================================================================== 配置字段的次序
# 加新设置以前的字段次序（按位置传参的旧代码靠它）：一个位置都不许挪
OLD_FIELDS = ("organize write_prompt allow_summary_edit strict_grouping light long_limit idle_minutes max_step_messages max_step_chars retrieval vector_fallback index_version "
              "ruler_version relevance_floor split_version first_budget total_budget recall_budget pool_cap neighbors recall_ranked_pages recall_page_tokens recall_page_chars "
              "get_messages_page_tokens note_chars note_tokens note_oversize note_free_gate note_tau_kw note_tau_vec note_gates_status rule_in_note note_max_listed daily_cap_cny "
              "price_in_miss_cny_per_m price_in_hit_cny_per_m price_out_cny_per_m worst_out_factor provider embedding answer_timezone").split()


def test_old_config_fields_keep_their_positions_and_the_new_ones_come_last():
    names = [f.name for f in dataclasses.fields(Config)]
    assert names[:len(OLD_FIELDS)] == OLD_FIELDS
    assert names[len(OLD_FIELDS):] == ["search_version", "recall_min_budget", "act_reminder", "note_timeout_s"]


def test_the_twenty_first_positional_argument_still_turns_ranked_pages_off():
    base = Config()
    args = [getattr(base, n) for n in OLD_FIELDS[:20]] + [False]
    c = Config(*args).validate()
    assert c.recall_ranked_pages is False and c.search_version is None


# ================================================================== 日期识别
REF = dt.date(2026, 9, 8)


@pytest.mark.parametrize("text,want", [
    ("11 月 24 日", (("d", None, 11, 24, None),)),
    ("11\t月\t24\t号", (("d", None, 11, 24, None),)),
    ("11\u3000月\u300024\u3000日", (("d", None, 11, 24, None),)),
    ("11\u00a0月\u00a024\u00a0日", (("d", None, 11, 24, None),)),
    ("2026 年 11月24日", (("d", 2026, 11, 24, None),)),
    ("2026年 11 月 24 号", (("d", 2026, 11, 24, None),)),
    ("2026 年 3 月份", (("m", 2026, 3, None, None),)),
    ("2026 年 3 月", (("m", 2026, 3, None, None),)),
    ("去年 11 月", (("m", None, 11, None, -1),)),
    ("明年 3 月 5 号", (("d", None, 3, 5, 1),)),
    ("十一 月 二十四 号", (("d", None, 11, 24, None),)),
    ("3 月份的事", (("m", None, 3, None, None),)),
])
def test_blanks_between_numbers_and_date_words_are_allowed(text, want):
    assert WH.found(text) == want


@pytest.mark.parametrize("text", [
    "25 年 3 月", "25年 3月", "25 年3月", "前年 3 月", "前年 3 月 5 日", "后年 3 月", "后年\u30003月", "1999 年 3 月", "五六月",
    "一 月一次", "一月 一 次", "一 月 两 回", "三 个月", "11\n月 24\n日", "上 个 月",
])
def test_blanks_do_not_let_unreadable_years_or_frequencies_through(text):
    assert WH.found(text) == ()


def test_blanks_never_bridge_a_date_that_was_already_taken():
    assert WH.found("四去年八月份月份") == (("m", None, 8, None, -1),)               # 认走「去年八月份」以后，「四」和「月份」拼不出四月
    assert WH.found("5 2026-11-24 月") == (("d", 2026, 11, 24, None),)


def test_line_breaks_that_were_accepted_before_still_are():
    assert WH.found("去年\n3月") == (("m", None, 3, None, -1),)
    assert WH.found("2026年\n3月5日") == (("d", 2026, 3, 5, None),)
    assert WH.found("2026年\u30003月") == (("m", 2026, 3, None, None),)


def test_a_spaced_full_date_is_not_read_as_a_month_of_some_other_year():
    assert WH.query_specs("2026 年 11月24日那天呢", dt.date(2028, 10, 13)) == (("d", 2026, 11, 24),)


def test_february_29_takes_the_nearest_year_that_has_it():
    assert set(WH.query_specs("2月29日", REF)) == {("d", 2028, 2, 29), ("d", 2024, 2, 29)}       # 最近的是还没到的那次，最近已过去的那次也算
    assert WH.query_specs("2月29日", dt.date(2025, 1, 5)) == (("d", 2024, 2, 29),)
    assert set(WH.query_specs("2 月 29 号", dt.date(2101, 1, 1))) == {("d", 2104, 2, 29), ("d", 2096, 2, 29)}       # 2100 不是闰年：要往前后多看几年
    assert WH.mentions("2月29日交的", dt.date(2025, 3, 1)) == ((2024, 2, 29),)
    assert WH.mentions("Feb 29 again", dt.date(2027, 12, 1)) == ((2028, 2, 29),)


@pytest.mark.parametrize("text", [
    "May I see the budget?", "May we start", "May you tell me", "May he come", "May she", "May they", "May it be", "May this work", "May that help", "May the force", "May my note", "May our plan",
    "Thanks. May I see it?", "OK! May we?", "好的。May I ask", "line\nMay I", "\"May I ask?\"", "  May  I  see",
])
def test_may_at_the_start_of_a_sentence_before_a_pronoun_is_not_a_month(text):
    assert WH.found(text) == ()


@pytest.mark.parametrize("text,want", [
    ("In May I went there", (("m", None, 5, None, None),)),
    ("by May the report was done", (("m", None, 5, None, None),)),
    ("May 2027", (("m", 2027, 5, None, None),)),
    ("May 5", (("d", None, 5, 5, None),)),
    ("May was busy", (("m", None, 5, None, None),)),
    ("May Italy win", (("m", None, 5, None, None),)),
    ("What happened in May?", (("m", None, 5, None, None),)),
])
def test_other_uses_of_may_are_still_the_month(text, want):
    assert WH.found(text) == want


def test_a_capital_may_at_the_start_no_longer_opens_the_time_pools():
    assert WH.query_specs("May I see the budget?", REF) == WH.query_specs("may I see the budget?", REF) == ()


# ================================================================== 按本机时区取日期
@pytest.fixture
def zone(monkeypatch):
    """把这个进程的本机时区换掉；测完换回来。"""
    def to(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    yield to
    monkeypatch.undo()
    time.tzset()


BJ, NY = "Asia/Shanghai", "America/New_York"


@pytest.mark.parametrize("tz,stamp,day", [
    (BJ, "2026-12-31T16:30:00Z", "2027-01-01"),
    (BJ, "2026-12-31T16:30:00+00:00", "2027-01-01"),
    (BJ, "2026-12-31 16:30:00.250+00:00", "2027-01-01"),
    ("UTC", "2026-12-31T16:30:00Z", "2026-12-31"),
    ("UTC", "2027-01-01T00:30:00+08:00", "2026-12-31"),
    (NY, "2026-07-01T03:30:00Z", "2026-06-30"),                  # 夏令时：差 4 小时
    (NY, "2026-01-01T04:30:00Z", "2025-12-31"),                  # 冬天：差 5 小时
    (NY, "2026-07-01T04:30:00Z", "2026-07-01"),
    (NY, "2026-01-01T05:30:00Z", "2026-01-01"),
    (BJ, "2026-12-31", "2026-12-31"),                            # 纯日期
    (BJ, "2026-12-31T16:30:00", "2026-12-31"),                   # 没带时区
    (BJ, "2026-13-99T99:99:99Z", "2026-13-99"),                  # 解析不了：照旧取前十位
    (BJ, "someday soon", "someday so"),
    (BJ, "9999-12-31T23:00:00Z", "9999-12-31"),                  # 换过去超出范围：照旧
    (BJ, "short", None),
    (BJ, None, None),
])
def test_local_date_of_a_timestamp(zone, tz, stamp, day):
    zone(tz)
    assert WH.local_date(stamp) == day


def test_in_utc_utc_timestamps_are_left_exactly_as_they_are(zone):
    zone("UTC")
    for stamp in ("2026-12-31T16:30:00Z", "2026-12-31T16:30:00.5+00:00", "2026-12-31T16:30:00"):
        assert WH.local_stamp(stamp) == stamp
    assert NT._when({"msg_time": "2026-12-31T16:30:00Z"}) == ("2026-12-31", "16:30:00Z")


def test_the_new_years_message_is_dated_and_found_in_local_time(tmp_path, zone):
    zone(BJ)
    mem = make_mem(tmp_path, search_version=2)
    mem.record("h", "S1", "m1", "user", "跨年夜定下了预算", time="2026-12-31T16:30:00Z")
    snap = mem._reader.snapshot()
    row = snap.rows[0]
    assert row["date"] == "2027-01-01" and row["msg_time"] == "2026-12-31T16:30:00Z"       # 原始时间戳原样留着
    wrote, _said = snap.index()._time_pools(WH.query_specs("2027年1月", dt.date(2027, 2, 1)))
    assert [a.msg_id for a in wrote] == [row["msg_id"]]
    out = mem.recall("预算")
    assert "2027-01-01" in out["text"] and "2026-12-31" not in out["text"]
    assert mem.store.get_message("w", row["msg_id"])["msg_time"] == "2026-12-31T16:30:00Z"   # 库没改


def test_changing_the_time_zone_in_a_long_running_process_dates_the_rows_again(tmp_path, zone):
    zone("UTC")
    mem = make_mem(tmp_path)
    mem.record("h", "S1", "m1", "user", "跨年夜定下了预算", time="2026-12-31T16:30:00Z")
    assert mem._reader.snapshot().rows[0]["date"] == "2026-12-31"
    zone(BJ)
    assert mem._reader.snapshot().rows[0]["date"] == "2027-01-01"
    zone("UTC")
    assert mem._reader.snapshot().rows[0]["date"] == "2026-12-31"


def test_later_than_compares_local_dates_and_times(zone):
    zone(BJ)
    new, old = {"msg_time": "2026-12-31T16:30:00Z"}, {"msg_time": "2026-12-31T23:00:00+08:00"}       # 本地是 01-01 00:30 和 12-31 23:00
    assert NT.later_than(new, old) is True and NT.later_than(old, new) is False
    assert NT.latest_displayed([old, new]) is new


def test_later_than_in_the_repeated_hour_when_clocks_go_back(zone):
    zone(NY)
    first, second = {"msg_time": "2026-11-01T05:30:00Z"}, {"msg_time": "2026-11-01T06:10:00Z"}       # 本地 01:30（夏令时）和拨回以后的 01:10
    assert NT.later_than(second, first) is True and NT.later_than(first, second) is False


# ================================================================== 相关度下限的标定记录
QWEN = dict(IDENT, model="text-embedding-qwen3-embedding-0.6b")
PID = hashlib.sha256(RK.QUERY_PREFIX.encode("utf-8")).hexdigest()[:12]
NOT_MEASURED = "带提示的查询还没单独量过"


@pytest.fixture
def registry(monkeypatch):
    """假标定：只认这里自造的身份。"""
    record = {"threshold": 0.25, "vector_fps": [VX.identity_fp(QWEN), VX.identity_fp(IDENT)], "evidence": "synthetic"}
    monkeypatch.setitem(RL.CALIBRATIONS, RL.model_key(QWEN), record)
    return record


def cfg_for(mode, identity=QWEN, **kw):
    return Config(retrieval="hybrid", embedding={"identity": identity}, **kw).for_mode(mode)


@pytest.mark.parametrize("mode", ["tools_only", "reminder", "directory"])
def test_the_status_of_other_modes_is_unchanged(registry, mode):
    got = RDG.from_config(cfg_for(mode))
    assert set(got) == {"status", "threshold", "model_key", "vector_fp", "message", "recommendation", "basis"} and got["message"] == "语义阈值已标定"
    assert got == RDG.from_config(Config(retrieval="hybrid", embedding={"identity": QWEN}))


def test_note_mode_says_the_prompted_query_has_not_been_measured(registry):
    got = RDG.from_config(cfg_for("note"))
    assert got["query_prompt"] == PID and got["threshold_measured_with_prompt"] is False and NOT_MEASURED in got["message"]
    assert got["threshold"] == 0.25 and got["status"] == "calibrated"


def test_a_model_that_gets_no_prompt_says_nothing_about_it(registry):
    got = RDG.from_config(cfg_for("note", identity=IDENT))
    assert got["query_prompt"] is None and "threshold_measured_with_prompt" not in got and NOT_MEASURED not in got["message"]


def test_a_threshold_registered_for_the_prompt_is_used_and_others_fall_back(registry):
    registry["by_prompt"] = {PID: {"threshold": 0.5, "evidence": "synthetic-prompted"}}
    with_prompt = RL.resolve(QWEN, prompt=RK.QUERY_PREFIX)
    assert with_prompt["threshold"] == 0.5 and with_prompt["threshold_measured_with_prompt"] is True and NOT_MEASURED not in with_prompt["message"]
    assert RL.resolve(QWEN)["threshold"] == 0.25
    other = RL.resolve(QWEN, prompt="Instruct: something else\nQuery: ")
    assert other["threshold"] == 0.25 and other["threshold_measured_with_prompt"] is False
    registry["by_prompt"] = {PID: {"threshold": 0.5}}                       # 没有证据指纹的登记不许用
    with pytest.raises(ValueError):
        RL.resolve(QWEN, prompt=RK.QUERY_PREFIX)


def test_the_reader_uses_the_threshold_of_the_prompt_it_actually_sends(tmp_path, registry):
    from yuanwei.memory import Memory
    registry["by_prompt"] = {PID: {"threshold": 0.5, "evidence": "synthetic-prompted"}}
    for n, mode, want in (("a", "note", 0.5), ("b", "tools_only", 0.25)):
        cfg = Config(retrieval="hybrid", index_version=2).for_mode(mode)
        mem = Memory.open(str(tmp_path / (n + ".sqlite")), "w", config=cfg, vector_identity=QWEN, spawn="off")
        VX.register(mem.store, QWEN, {"x": [1.0, 0.0, 0.0, 0.0]})
        assert mem._reader.relevance_policy()["threshold"] == want


def test_each_bots_status_speaks_for_its_own_mode_when_they_share_one_memory(tmp_path, registry):
    from yuanwei.memory import Memory, ReadView
    mem = Memory.open(str(tmp_path / "m.sqlite"), "w", config=Config(retrieval="hybrid", index_version=2), vector_identity=QWEN, spawn="off")
    note, tools = ReadView(mem, "note"), ReadView(mem, "tools_only")
    said = lambda v: NOT_MEASURED in v.status()["retrieval"]["relevance"]["message"]
    assert (said(note), said(tools), said(mem)) == (True, False, False)


def test_hermes_status_applies_the_installed_mode(tmp_path, registry):
    toml = tmp_path / "hh" / "yuanwei" / "yuanwei.toml"
    toml.parent.mkdir(parents=True)
    ident = ", ".join("%s = %s" % (k, json.dumps(v)) for k, v in QWEN.items())
    toml.write_text('retrieval = "hybrid"\n[embedding]\nidentity = {%s}\n' % ident, encoding="utf-8")
    home = str(tmp_path / "hh")
    base = {"hermes_home": home, "db": os.path.join(home, "yuanwei", "yuanwei.sqlite"), "config_path": str(toml)}
    for mode, has in (("note", True), ("tools_only", False), (None, False)):
        with open(os.path.join(home, "yuanwei", "config.json"), "w", encoding="utf-8") as f:
            json.dump(dict(base, mode=mode) if mode else base, f)
        got = RDG.installed(home)
        assert got["status"] == "calibrated" and (NOT_MEASURED in got["message"]) is has


def test_latest_displayed_with_a_date_only_row_on_the_same_day():
    bare, timed = {"msg_time": "2026-05-01"}, {"msg_time": "2026-05-01T09:00:00"}
    assert NT.latest_displayed([bare, timed]) is timed and NT.latest_displayed([timed, bare]) is timed
    assert NT.latest_displayed([bare, {"msg_time": "2026-05-02"}, timed])["msg_time"] == "2026-05-02"
