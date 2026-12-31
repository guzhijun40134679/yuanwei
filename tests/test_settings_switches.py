"""改设置的几条命令（便条、只算不交、整理、本人账号、安装、改向量、卸载）：同时运行、中途停下、锁被占着、符号链接、坏的配置文件。
全部用临时家目录、假系统；不碰真实的 ~/.hermes、~/.yuanwei。"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import conftest  # noqa: F401
from helpers_wizard import FakeSystem, make_home
from yuanwei import cli
from yuanwei import hermes_setup as HS
from yuanwei import noteswitch as NS
from yuanwei import organize as OG
from yuanwei import owners as OW
from yuanwei import wizard as WZ

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
BEFORE = "model:\n  default: x\nmemory:\n  provider: honcho\n"


def run(argv):
    """跑一条命令：(退出码, 标准输出的 JSON 或原文, 标准错误的 JSON 或原文)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        if argv[0] in ("setup", "uninstall"):
            code = cli._setup_main(list(argv), sys_=FakeSystem(env={}))
        else:
            code = cli.main(list(argv))

    def load(t):
        try:
            return json.loads(t)
        except ValueError:
            return t
    return code, load(out.getvalue()), load(err.getvalue())


def setup_argv(h, *extra, yes=True, preset=True):
    return (["setup", "--host", "hermes"] + (["--preset", "light"] if preset else []) + (["--yes"] if yes else [])
            + ["--hermes-home", h, "--config-method", "yaml", "--src-path", "/x/src", "--replace-provider"] + list(extra))


def install(tmp_path, *extra, name="hh", preset=True):
    h = fresh(tmp_path, name)
    code, _, err = run(setup_argv(h, *extra, preset=preset))
    assert code == 0, err
    return h


def fresh(tmp_path, name="hh"):
    h = make_home(tmp_path, name)
    Path(h, "config.yaml").write_text(BEFORE, encoding="utf-8")
    return h


def cmd(h, line):
    return run(line.split() + ["--hermes-home", h])


def read(h, name):
    return Path(h, "yuanwei", name).read_bytes()


def conf(h):
    return json.loads(read(h, "config.json"))


def toml(h):
    return read(h, "yuanwei.toml").decode("utf-8")


def tree(h):
    return {str(p.relative_to(h)): (p.read_bytes() if p.is_file() else None) for p in sorted(Path(h).rglob("*"))}


def consistent(h):
    """安装记录里每个指纹都和文件对得上，没有没做完的改动，没有临时文件。"""
    man = json.loads(read(h, "install.json"))
    assert "pending" not in man, man.get("pending")
    for rel, sha in man["files"].items():
        assert hashlib.sha256(Path(h, rel).read_bytes()).hexdigest() == sha, rel
    assert not [n for n in tree(h) if "yuanwei-tmp" in n]
    return man


# ================================================================== 同时运行
def paused_at_first_write(monkeypatch, other):
    """第一条命令停在它写第一个文件之前；这时启动另一条（other 返回一个「等它结束」的函数），给它一点时间跑完（拿得到锁才跑得完），再放第一条走。"""
    real, state = os.replace, {"paused": False, "join": None}

    def replace(src, dst):
        if not state["paused"] and threading.current_thread() is threading.main_thread():
            state["paused"] = True
            state["join"] = other()
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    return state


def in_thread(fn):
    def start():
        box = {}
        done = threading.Event()

        def work():
            try:
                box["value"] = fn()
            except BaseException as e:                              # noqa: BLE001
                box["error"] = e
            finally:
                done.set()
        t = threading.Thread(target=work)
        t.start()
        done.wait(1.0)                                              # 有锁：这里等不到它结束，第一条先走完

        def join():
            t.join(20)
            assert not t.is_alive() and "error" not in box, box
            return box["value"]
        return join
    return start


OTHERS = {
    "organize_off": (lambda h: OG.settings(h, "off", apply=True), lambda h: "organize = false" in toml(h)),
    "owners_set": (lambda h: OW.settings(h, "set", "telegram", ["42"], apply=True), lambda h: conf(h)["owners"] == {"telegram": ["42"]}),
    "trial_off": (lambda h: OG.settings(h, "off", apply=True), lambda h: "organize = false" in toml(h)),
}


@pytest.mark.parametrize("first,second", [("note_on", "organize_off"), ("note_on", "owners_set"), ("organize_on", "owners_set"), ("owners", "organize_off")])
def test_two_switches_at_once_leave_both_changes_and_matching_fingerprints(tmp_path, monkeypatch, first, second):
    h = install(tmp_path)
    if first == "organize_on":
        OG.settings(h, "off", apply=True)
    do, check = OTHERS[second]
    state = paused_at_first_write(monkeypatch, in_thread(lambda: do(h)))
    if first == "note_on":
        NS.settings(h, "on", apply=True)
    elif first == "organize_on":
        OG.settings(h, "on", apply=True)
    else:
        OW.settings(h, "set", "weixin", ["7"], apply=True)
    state["join"]()
    monkeypatch.undo()
    consistent(h)
    assert check(h)
    if first == "note_on":
        assert conf(h)["mode"] == "note"
    elif first == "organize_on":
        assert "organize" not in toml(h)
    else:
        assert conf(h)["owners"]["weixin"] == ["7"]


@pytest.mark.parametrize("preset", [True, False])
def test_a_switch_that_runs_while_setup_is_writing_is_not_lost(tmp_path, monkeypatch, preset):
    h = install(tmp_path, preset=preset)
    state = paused_at_first_write(monkeypatch, in_thread(lambda: NS.settings(h, "on", apply=True)))
    code, _, err = run(setup_argv(h, "--read-scope", "isolated", preset=preset))
    assert code == 0, err
    state["join"]()
    monkeypatch.undo()
    consistent(h)
    assert conf(h)["mode"] == "note" and conf(h)["read_scope"] == "isolated"


def test_two_processes_note_on_and_organize_off(tmp_path, monkeypatch):
    h = install(tmp_path)
    code = "import sys; sys.path.insert(0, %r); from yuanwei import cli; sys.exit(cli.main(['organize', 'off', '--yes', '--hermes-home', %r]))" % (SRC, h)

    def other():
        p = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(3.0)

        def join():
            out, err = p.communicate(timeout=30)
            assert p.returncode == 0, (out, err)
        return join
    state = paused_at_first_write(monkeypatch, other)
    assert NS.settings(h, "on", apply=True)["applied"]
    state["join"]()
    monkeypatch.undo()
    consistent(h)
    assert conf(h)["mode"] == "note" and "organize = false" in toml(h)


@pytest.mark.parametrize("preset", [True, False])
def test_setup_decides_the_mode_and_the_switches_at_the_moment_it_writes(tmp_path, monkeypatch, preset):
    """列完计划、还没写的时候别的命令改了设置：安装以那一刻的设置为准。"""
    h = install(tmp_path, preset=preset)
    target, name = (WZ, "apply_plan") if preset else (HS, "apply_install")        # 两条安装的路；不带预设的那条不写 yuanwei.toml
    real = getattr(target, name)

    def late(*a, **kw):
        NS.settings(h, "on", apply=True)
        if preset:
            OG.settings(h, "off", apply=True)
        monkeypatch.setattr(target, name, real)
        return real(*a, **kw)
    monkeypatch.setattr(target, name, late)
    code, _, err = run(setup_argv(h, preset=preset))
    assert code == 0, err
    consistent(h)
    assert conf(h)["mode"] == "note" and (not preset or "organize = false" in toml(h))


def test_changing_the_vectors_does_not_undo_a_switch_made_in_the_meantime(tmp_path, monkeypatch):
    h = install(tmp_path)
    real = WZ.vectors_setup

    def late(*a, **kw):                                             # 命令行已经把设置读进来了，这时别的命令改了它
        NS.settings(h, "on", apply=True)
        OW.settings(h, "set", "telegram", ["42"], apply=True)
        OG.settings(h, "off", apply=True)
        return real(*a, **kw)
    monkeypatch.setattr(WZ, "vectors_setup", late)
    code, out, err = cmd(h, "vectors setup --vectors none --yes")
    assert code == 0, (out, err)
    consistent(h)
    assert conf(h)["mode"] == "note" and conf(h)["owners"] == {"telegram": ["42"]} and "organize = false" in toml(h)


# ================================================================== 中途停下
class Stopped(BaseException):
    """进程在这里没了：不走任何「写不成就回滚」的分支。"""


def stop_before(monkeypatch, k):
    """第 k 次落盘（换文件、写文件、做备份）之前停掉。返回计数器。"""
    n = [0]

    def wrap(real):
        def f(*a, **kw):
            n[0] += 1
            if n[0] == k:
                raise Stopped()
            return real(*a, **kw)
        return f
    monkeypatch.setattr(os, "replace", wrap(os.replace))
    monkeypatch.setattr(Path, "write_text", wrap(Path.write_text))
    monkeypatch.setattr(HS, "copy_with_same_mode", wrap(HS.copy_with_same_mode))
    return n


def every_stop(tmp_path, monkeypatch, prepare, action, after):
    """action 在每一步之前各停一次；每次停完交给 after(家目录, k) 核。返回停过几处。"""
    k = 0
    while True:
        k += 1
        h = prepare(tmp_path / ("s%d" % k))
        with monkeypatch.context() as m:
            stop_before(m, k)
            try:
                action(h)
                return k - 1
            except Stopped:
                pass
        after(h, k)


def prepare_installed(p):
    p.mkdir()
    return install(p)


SWITCHES = {
    "note_on": (lambda h: NS.settings(h, "on", apply=True), lambda h: conf(h)["mode"] == "note"),
    "trial_on": (lambda h: NS.trial(h, "on", apply=True), lambda h: conf(h).get("note_trial") is True),
    "organize_off": (lambda h: OG.settings(h, "off", apply=True), lambda h: "organize = false" in toml(h)),
    "owners_set": (lambda h: OW.settings(h, "set", "telegram", ["42"], apply=True), lambda h: conf(h)["owners"] == {"telegram": ["42"]}),
}


def read_only_commands_write_nothing(h):
    before = tree(h)
    for line in ("note status", "note on", "organize status", "organize off", "owners list", "note trial status", "note trial on", "status hermes", "uninstall hermes"):
        code, out, err = cmd(h, line)
        assert code == 0, (line, out, err)
        if line == "status hermes":
            assert set(out["plugin_files"].values()) == {"ok"}, out["plugin_files"]
    assert run(setup_argv(h, yes=False))[0] == 0
    assert tree(h) == before


@pytest.mark.parametrize("name", sorted(SWITCHES))
def test_a_switch_stopped_between_any_two_writes_can_be_finished(tmp_path, monkeypatch, name):
    act, done = SWITCHES[name]
    unfinished = []

    def after(h, k):
        was = done(h)
        unfinished.append("pending" in json.loads(read(h, "install.json")))
        read_only_commands_write_nothing(h)
        assert done(h) == was
        act(h)                                                      # 同一条命令再跑一次就收好
        consistent(h)
        assert done(h)
    stops = every_stop(tmp_path, monkeypatch, prepare_installed, act, after)
    assert stops >= 5 and any(unfinished) and not all(unfinished)


@pytest.mark.parametrize("follow", ["note off --yes", "note on --yes", "organize off --yes", "note trial on --yes", "setup", "uninstall"])
def test_after_a_stopped_note_on_every_writing_command_still_works(tmp_path, monkeypatch, follow):
    def after(h, k):
        mode = conf(h)["mode"]
        if follow == "setup":
            code, _, err = run(setup_argv(h))
            assert code == 0, err
            consistent(h)
            assert conf(h)["mode"] == mode                          # 重装沿用文件里实际的模式
        elif follow == "uninstall":
            for line in ("uninstall hermes --yes", "uninstall hermes --host-reloaded --yes"):
                code, out, err = cmd(h, line)
                assert code == 0 and "kept_modified" not in json.dumps(out), (out, err)
            assert not Path(h, "yuanwei", "config.json").exists() and not Path(h, "yuanwei", "install.json").exists()
        else:
            code, out, err = cmd(h, follow)
            assert code == 0, (out, err)
            if follow == "note off --yes":
                assert conf(h)["mode"] == "tools_only"
            if out.get("applied"):
                consistent(h)
    every_stop(tmp_path, monkeypatch, prepare_installed, SWITCHES["note_on"][0], after)


@pytest.mark.parametrize("preset", [True, False])
@pytest.mark.parametrize("first_time", [True, False])
def test_setup_stopped_between_any_two_writes_can_be_run_again(tmp_path, monkeypatch, first_time, preset):
    def prepare(p):
        p.mkdir()
        return fresh(p) if first_time else install(p, preset=preset)
    extra = ["--mode", "note", "--read-scope", "isolated"]

    def act(h):
        code, _, err = run(setup_argv(h, *extra, preset=preset))
        assert code == 0, err

    def after(h, k):
        act(h)
        consistent(h)
        assert conf(h)["mode"] == "note" and conf(h)["read_scope"] == "isolated"
        for line in ("uninstall hermes --yes", "uninstall hermes --host-reloaded --yes"):
            code, out, err = cmd(h, line)
            assert code == 0 and "kept_modified" not in json.dumps(out), (out, err)
        assert Path(h, "config.yaml").read_text(encoding="utf-8") == BEFORE               # 装之前的提供者还记得，卸载时换回去
    assert every_stop(tmp_path, monkeypatch, prepare, act, after) >= 4


def test_uninstall_stopped_between_any_two_writes_can_be_followed_by_setup_or_uninstall(tmp_path, monkeypatch):
    def act(h):
        code, out, err = cmd(h, "uninstall hermes --yes")
        assert code == 0, err
    for follow in ("uninstall", "setup"):
        def after(h, k, follow=follow):
            if follow == "setup":
                code, _, err = run(setup_argv(h))
                assert code == 0, err
                consistent(h)
            else:
                for line in ("uninstall hermes --yes", "uninstall hermes --host-reloaded --yes"):
                    code, out, err = cmd(h, line)
                    assert code == 0 and "kept_modified" not in json.dumps(out), (out, err)
                assert Path(h, "config.yaml").read_text(encoding="utf-8") == BEFORE
        sub = tmp_path / follow
        sub.mkdir()
        assert every_stop(sub, monkeypatch, prepare_installed, act, after) >= 3


def stopped_note_on(monkeypatch, h, k):
    with monkeypatch.context() as m:
        stop_before(m, k)
        with contextlib.suppress(Stopped):
            NS.settings(h, "on", apply=True)


def test_a_file_that_is_neither_old_nor_new_is_left_alone_as_modified(tmp_path, monkeypatch):
    h = install(tmp_path)
    stopped_note_on(monkeypatch, h, 5)                              # 两个备份、记下待完成、换了 config.json，停在写安装记录之前
    assert conf(h)["mode"] == "note" and "pending" in json.loads(read(h, "install.json"))
    mine = dict(conf(h), extra=1)
    Path(h, "yuanwei", "config.json").write_text(json.dumps(mine), encoding="utf-8")
    before = tree(h)
    for line in ("note off --yes", "organize off --yes", "owners set telegram --id 1 --yes", "note trial on --yes", "note off", "organize off"):
        code, _, err = cmd(h, line)
        assert code == 2 and err["error"] == "config_modified", (line, err)
    code, _, err = run(setup_argv(h))
    assert code == 2 and err["error"] == "config_modified" and tree(h) == before
    assert HS.kept_mode(h) == "tools_only"
    code, out, err = cmd(h, "status hermes")
    assert code == 0 and out["plugin_files"]["yuanwei/config.json"] == "modified"
    for line in ("uninstall hermes --yes", "uninstall hermes --host-reloaded --yes"):              # 卸载照旧：改过的文件不删
        assert cmd(h, line)[0] == 0
    assert conf(h) == mine


@pytest.mark.parametrize("first_time", [True, False])
def test_when_the_provider_line_cannot_be_written_the_install_record_is_put_back(tmp_path, monkeypatch, first_time):
    if first_time:
        h = fresh(tmp_path)
    else:
        h = install(tmp_path)
        Path(h, "config.yaml").write_text(BEFORE, encoding="utf-8")            # 用户后来换回了别家：重装要再改一次这一行
    before = {n: v for n, v in tree(h).items() if "backup" not in n}
    real = Path.write_text

    def fail(path, *a, **kw):
        if path.name == "config.yaml":
            raise OSError("盘满了")
        return real(path, *a, **kw)
    monkeypatch.setattr(Path, "write_text", fail)
    with pytest.raises(OSError):
        run(setup_argv(h, "--mode", "note"))
    assert {n: v for n, v in tree(h).items() if "backup" not in n} == before


def test_the_temporary_file_left_by_a_killed_process_is_removed(tmp_path):
    h = install(tmp_path)
    left = [Path(h, "yuanwei", ".config.json.yuanwei-tmp-abc"), Path(h, "plugins", "yuanwei", ".__init__.py.yuanwei-tmp-def")]
    mine = Path(h, "yuanwei", ".my-own-note")
    for p in left + [mine]:
        p.write_text("x", encoding="utf-8")
    NS.settings(h, "on", apply=True)
    assert not any(p.exists() for p in left) and mine.exists()


def test_setup_keeps_the_permissions_it_used_to(tmp_path):
    h = install(tmp_path)
    p = Path(h, "yuanwei", "config.json")
    default = Path(tmp_path, "plain")
    default.write_text("x", encoding="utf-8")
    assert p.stat().st_mode == default.stat().st_mode                # 新装的文件权限和直接写出来的一样
    os.chmod(p, 0o600)
    NS.settings(h, "on", apply=True)
    assert run(setup_argv(h, "--read-scope", "isolated"))[0] == 0 and p.stat().st_mode & 0o777 == 0o600


# ================================================================== 锁
@contextlib.contextmanager
def held(h):
    import fcntl
    fd = os.open(h, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


WRITERS = ["note on --yes", "note trial on --yes", "organize off --yes", "owners set telegram --id 1 --yes", "uninstall hermes --yes"]


def test_while_another_command_holds_the_lock_writers_say_so_and_plans_still_work(tmp_path, monkeypatch):
    h = install(tmp_path)
    monkeypatch.setattr(HS, "LOCK_WAIT", 0.2, raising=False)
    before = tree(h)
    with held(h):
        for line in WRITERS:
            code, out, err = cmd(h, line)
            assert code == 2 and err["error"] == "settings_busy" and "另一个原委命令正在改设置，稍后再试" in err["message"], (line, out, err)
        for argv in (setup_argv(h), setup_argv(h, preset=False)):
            code, out, err = run(argv)
            assert code == 2 and err["error"] == "settings_busy", (argv, out, err)
        for line in ("note on", "note off", "note trial on", "organize off", "owners set telegram --id 1", "uninstall hermes", "note status"):
            code, out, err = cmd(h, line)
            assert code == 0, (line, err)
        assert run(setup_argv(h, yes=False))[0] == 0
    assert tree(h) == before


def test_the_lock_leaves_no_file_behind(tmp_path):
    h = install(tmp_path)
    names = set(tree(h))
    NS.settings(h, "on", apply=True)
    assert {n for n in set(tree(h)) - names if "backup" not in n} == set()


def test_a_command_for_a_home_without_yuanwei_creates_nothing(tmp_path):
    gone = str(tmp_path / "nowhere")
    for line in ("note on --yes", "organize off --yes", "owners set telegram --id 1 --yes", "note trial on --yes", "uninstall hermes --yes"):
        cmd(gone, line)
        assert not os.path.exists(gone), line


# ================================================================== 沿用模式之前先核
def linked(h, what):
    d = Path(h, "yuanwei")
    if what == "directory":
        os.rename(d, str(d) + ".real")
        os.symlink(str(d) + ".real", d)
    else:
        os.rename(d / what, d / (what + ".real"))
        os.symlink(d / (what + ".real"), d / what)


@pytest.mark.parametrize("what", ["config.json", "install.json", "directory"])
@pytest.mark.parametrize("preset", [True, False])
def test_the_mode_is_not_kept_through_a_symlink_and_the_plan_says_why(tmp_path, what, preset):
    h = install(tmp_path, preset=preset)
    NS.settings(h, "on", apply=True)
    NS.settings(h, "off", apply=True)
    NS.trial(h, "on", apply=True)
    NS.settings(h, "on", apply=True)
    linked(h, what)
    assert HS.kept_mode(h) == "tools_only"
    code, out, err = run(setup_argv(h, yes=False, preset=preset))
    text = json.dumps(out, ensure_ascii=False)
    assert code == 0 and "原来的设置没有沿用" in text and "符号链接" in text and "便条        开" not in text, (out, err)
    assert run(setup_argv(h, preset=preset))[0] == 0
    assert conf(h)["mode"] == "tools_only" and "note_trial" not in conf(h)


def test_a_hand_edited_setting_is_not_taken_over_and_the_plan_says_why(tmp_path):
    h = install(tmp_path, "--mode", "note")
    p = Path(h, "yuanwei", "config.json")
    p.write_text(p.read_text(encoding="utf-8").replace('"mode": "note"', '"mode": "tools_only"'), encoding="utf-8")
    assert HS.kept_mode(h) == "tools_only"
    code, out, err = run(setup_argv(h, yes=False))
    text = json.dumps(out, ensure_ascii=False)
    assert code == 0 and "原来的设置没有沿用" in text and "指纹" in text, (out, err)
    mine = tmp_path / "other"
    mine.mkdir()
    h = install(mine)
    p = Path(h, "yuanwei", "config.json")
    p.write_text(p.read_text(encoding="utf-8").replace('"mode": "tools_only"', '"mode": "note"'), encoding="utf-8")
    assert HS.kept_mode(h) == "tools_only"                          # 手改出来的便条不沿用；要改回默认又会覆盖手改的内容，所以拒绝
    code, _, err = run(setup_argv(h, yes=False))
    assert code == 2 and err["error"] == "config_modified"


def test_a_normal_reinstall_says_nothing_about_not_keeping(tmp_path):
    h = install(tmp_path)
    NS.settings(h, "on", apply=True)
    code, out, _ = run(setup_argv(h, yes=False))
    text = json.dumps(out, ensure_ascii=False)
    assert "没有沿用" not in text and "便条        开" in text
    other = fresh(tmp_path, "new")
    assert "没有沿用" not in json.dumps(run(setup_argv(other, yes=False))[1], ensure_ascii=False)


# ================================================================== 坏的 yuanwei.toml
def test_note_off_and_status_do_not_need_a_readable_toml_but_on_does(tmp_path):
    h = install(tmp_path)
    NS.settings(h, "on", apply=True)
    Path(h, "yuanwei", "yuanwei.toml").write_text("这不是 toml = = =\n", encoding="utf-8")
    code, st, err = cmd(h, "note status")
    assert code == 0 and st["note_mode"] == "on" and st["brings"] is None and "便条：开" in st["text"] and "读取设置读不了" in st["text"], err
    code, plan, _ = cmd(h, "note off")
    assert code == 0 and plan["would_change"]
    code, done, err = cmd(h, "note off --yes")
    assert code == 0 and done["applied"] and conf(h)["mode"] == "tools_only", err
    code, st, _ = cmd(h, "note status")
    assert code == 0 and st["note_mode"] == "off" and "便条：关" in st["text"] and "读取设置读不了" in st["text"]
    before = tree(h)
    for line in ("note on", "note on --yes"):
        code, _, err = cmd(h, line)
        assert code == 2 and err["error"] == "note_config_unreadable"
    assert tree(h) == before
    assert Path(h, "yuanwei", "yuanwei.toml").read_text(encoding="utf-8") == "这不是 toml = = =\n"


# ================================================================== 只算不交的开关
def test_the_trial_switch_plans_first_then_writes(tmp_path):
    h = install(tmp_path)
    assert "note_trial" not in conf(h)                                                # 没开过的人设置一个字不变
    before = tree(h)
    code, st, _ = cmd(h, "note trial status hermes")
    assert code == 0 and st["note_trial"] == "off" and "只算不交：关" in st["text"]
    code, plan, err = cmd(h, "note trial on")
    assert code == 0 and plan["would_change"] and not plan["applied"] and "--yes" in plan["hint"] and tree(h) == before, err
    for word in ("不交给助手", "note-trial.jsonl", "时间", "结果", "用时", "工作区数", "条数", "字符数", "不记问句", "原话", "编号", "指纹", "重启"):
        assert word in json.dumps(plan, ensure_ascii=False), word
    code, done, err = cmd(h, "note trial on --yes")
    assert code == 0 and done["applied"] and done["note_trial"] == "on" and done["restart_hermes"] and len(done["backups"]) == 2, err
    assert conf(h)["note_trial"] is True and conf(h)["mode"] == "tools_only"
    consistent(h)
    code, st, _ = cmd(h, "note status")
    assert st["note_trial"] == "on" and "只算不交：开" in st["text"] and st["note_mode"] == "off"
    code, again, _ = cmd(h, "note trial on --yes")
    assert not again["changed"] and not again["would_change"]
    code, off, _ = cmd(h, "note trial off --yes")
    assert off["applied"] and conf(h)["note_trial"] is False
    consistent(h)


def test_the_trial_switch_does_nothing_while_the_note_is_on(tmp_path):
    h = install(tmp_path)
    NS.trial(h, "on", apply=True)
    NS.settings(h, "on", apply=True)
    before = tree(h)
    for line in ("note trial on --yes", "note trial on"):
        code, out, err = cmd(h, line)
        assert code == 0 and not out["changed"] and "便条开着，这个开关不起作用" in out["note"], (out, err)
    assert tree(h) == before
    code, out, _ = cmd(h, "note off")
    assert "只算不交开关还开着" in out["note"]
    code, out, _ = cmd(h, "note trial off --yes")                                     # 便条开着也关得掉它：关了便条以后不会又算起来
    assert code == 0 and out["changed"] and conf(h)["note_trial"] is False and conf(h)["mode"] == "note"
    consistent(h)


def test_setup_after_half_an_uninstall_can_be_uninstalled_again(tmp_path):
    h = install(tmp_path)
    assert run(["uninstall", "hermes", "--yes", "--hermes-home", h])[0] == 0
    assert "honcho" in Path(h, "config.yaml").read_text(encoding="utf-8")
    assert run(setup_argv(h))[0] == 0
    assert "yuanwei" in Path(h, "config.yaml").read_text(encoding="utf-8")
    for extra in ([], ["--host-reloaded"]):
        assert run(["uninstall", "hermes", "--yes", "--hermes-home", h] + extra)[0] == 0
    assert Path(h, "config.yaml").read_text(encoding="utf-8") == BEFORE
    assert all("yuanwei-backup" in p.name for p in Path(h, "plugins", "yuanwei").glob("*"))              # 重装时留的备份照旧不删


@pytest.mark.parametrize("mode", ["reminder", "directory"])
def test_the_trial_switch_says_it_has_no_effect_in_other_modes(tmp_path, mode):
    h = install(tmp_path, "--mode", mode)
    code, out, _ = cmd(h, "note trial on --yes")
    assert code == 0 and out["applied"] and mode in out["note"] and "不起作用" in out["note"]


@pytest.mark.parametrize("preset", [True, False])
def test_reinstall_keeps_the_trial_switch(tmp_path, preset):
    h = install(tmp_path, preset=preset)
    NS.trial(h, "on", apply=True)
    for extra in ([], ["--mode", "tools_only"], ["--read-scope", "isolated"]):
        assert run(setup_argv(h, *extra, preset=preset))[0] == 0
        assert conf(h)["note_trial"] is True
        consistent(h)
    assert cmd(h, "vectors setup --vectors none --yes")[0] == 0 and conf(h)["note_trial"] is True
    NS.settings(h, "on", apply=True)
    NS.settings(h, "off", apply=True)
    OW.settings(h, "set", "telegram", ["1"], apply=True)
    assert conf(h)["note_trial"] is True


def test_the_trial_command_is_in_the_help():
    assert "note trial on|off|status" in cli.USER_HELP
    with pytest.raises(SystemExit):
        cli.main(["note", "trial", "maybe"])


# ================================================================== 卸载以后不多留东西
def test_uninstall_removes_the_trial_record_and_temporary_files(tmp_path):
    h = install(tmp_path)
    NS.trial(h, "on", apply=True)
    for n in ("note-trial.jsonl", "note-trial.jsonl.1", "note-trial.lock", ".install.json.yuanwei-tmp-x"):
        Path(h, "yuanwei", n).write_text("{}\n", encoding="utf-8")
    keep = Path(h, "yuanwei", "my-note-trial.txt")
    keep.write_text("mine", encoding="utf-8")
    for line in ("uninstall hermes --yes", "uninstall hermes --host-reloaded --yes"):
        code, _, err = cmd(h, line)
        assert code == 0, err
    left = sorted(n for n in tree(h) if "backup" not in n)
    assert left == ["config.yaml", "plugins", "yuanwei", "yuanwei/my-note-trial.txt"], left
