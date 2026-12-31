"""整理开关（0.1.0a7）：`yuanwei organize on|off|status [hermes]`。

「整理」是原委用一个大模型把原话归到各条主线上。关掉以后：原话、切句、索引、向量、封步都照常，但不拉起整理、不发请求、不花钱、不要密钥；
查回来的原话不挂「未整理」；关着时封好的步留着，再打开时按封步顺序补。默认开着。

开关是 Config 的 `organize`，按机器人（Hermes 家目录）存在这个机器人的 yuanwei.toml 里，所有工作区一起生效。
改设置要拿的锁、中途停下怎么收尾，见 hermes_setup.py。
改它只动 yuanwei.toml 和安装记录 install.json 里它的指纹（备份二者）；不加 --yes 只列计划。用户自己的配置文件（--config 给的）原委不改，只说要加哪一行。
不读 Hermes 会话、密钥或记忆库的内容（关着时「封好几步」只数库里步的状态）。
"""
import contextlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

from . import hermes_profile as HP
from . import hermes_setup as HS

ACTIONS = ("on", "off", "status")
LINE_OFF = "organize = false"


def _atomic(path, data, mode=0o600):
    HS.atomic_write(path, data, mode)


@contextlib.contextmanager
def changing(home, code):
    """要改设置的命令用：先核设置和归属（没装原委的目录什么都不建），拿锁，把上次没做完的改动收尾。锁里的读、核、写都重新做。"""
    _load(home, code)
    with HS.settings_lock(home):
        _load(home, code)
        HS.recover(home)
        yield


def edit_toml(text, off):
    """给原委自己写的 yuanwei.toml 改整理开关：关＝顶层加一行 `organize = false`（在第一个 [表] 之前），开＝把这一行去掉（回到默认的样子）。
    改完用 tomllib 重读：organize 的值对、别的项一个没变，才交回；不对就抛 ValueError。"""
    import tomllib
    before = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    first = next((i for i, l in enumerate(lines) if l.lstrip().startswith("[")), len(lines))
    kept = [l for i, l in enumerate(lines) if not (i < first and re.match(r"\s*organize\s*=", l))]
    first = next((i for i, l in enumerate(kept) if l.lstrip().startswith("[")), len(kept))
    if off:
        at = first
        while at > 0 and kept[at - 1].strip() == "":
            at -= 1
        if at > 0 and not kept[at - 1].endswith("\n"):
            kept[at - 1] += "\n"
        kept.insert(at, LINE_OFF + "\n")
    new = "".join(kept)
    after = tomllib.loads(new)
    got = after.pop("organize", True)
    before.pop("organize", None)
    if got is not (not off) or after != before:
        raise ValueError("改完的设置和预期不一样")
    return new


def waiting_steps(db):
    """库里封了但还没整理的步数（所有工作区；状态是 sealed 或 failed）。只读；库不在或读不了返回 None（不冒充 0）。"""
    if not db or not os.path.exists(db):
        return None
    try:
        c = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=3.0)
        try:
            return c.execute("SELECT COUNT(*) FROM steps WHERE status IN ('sealed','failed')").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return None


def state_text(on, waiting):
    if on:
        return "整理：开"
    t = "整理：关"
    if waiting:
        t += "；关着时封好的 %d 步，打开后按封步顺序补" % waiting
    elif waiting == 0:
        t += "；现在没有封好等着补的步"
    return t


def _load(home, code="organize"):
    """读这个机器人的安装设置。返回 (config.json 内容, config.json 路径, install.json 路径, 原始字节)。读不了或归属不对抛 HS.SetupRefused。
    code＝拒绝原因的前缀（便条开关也用这一份，见 noteswitch.py）。"""
    directory = Path(home) / "yuanwei"
    cp, mp = directory / "config.json", directory / "install.json"
    if directory.is_symlink() or cp.is_symlink() or mp.is_symlink():
        raise HS.SetupRefused(code + "_settings_symlink", "原委设置是符号链接：没有读取或修改。")
    try:
        raw = cp.read_bytes()
        config = json.loads(raw)
    except (OSError, ValueError):
        raise HS.SetupRefused(code + "_settings_unreadable", "没有可读的原委 config.json；请先为这个 Hermes 安装原委。")
    if not isinstance(config, dict):
        raise HS.SetupRefused(code + "_settings_unreadable", "原委 config.json 格式不对。")
    check = HP.home_check(config, str(home))
    if not check["ok"]:
        raise HS.SetupRefused(check["state"], "这份原委设置不属于当前 Hermes 或归属无法确认；没有读取或修改。")
    return config, cp, mp, raw


def read_installed(path, mp, rel, code):
    """要改的那个原委文件和安装记录：读出来，并核文件和安装时记的指纹一样。返回 (文件字节, 安装记录字节, 安装记录)。"""
    try:
        old = path.read_bytes()
        old_manifest = mp.read_bytes()
        manifest = json.loads(old_manifest)
    except (OSError, ValueError):
        raise HS.SetupRefused(code + "_install_unreadable", "没有可读的原委配置或安装记录；没有改设置。")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise HS.SetupRefused(code + "_install_unreadable", "原委安装记录格式不对；没有改设置。")
    manifest = HS.resolve_pending(mp.parent.parent, manifest)                  # 只读的计划也按收尾规则判断；要写的命令在锁里已经收过尾了
    if manifest["files"].get(rel) != HS._sha(old):
        raise HS.SetupRefused("config_modified", "原委 %s 被改过或没有安装指纹：不覆盖，请先核对设置。" % path.name)
    return old, old_manifest, manifest


def replace_installed(path, mp, rel, old, old_manifest, manifest, new, code, label, write=None):
    """换掉一个原委文件，连安装记录里它的指纹一起改：先备份两个文件；记下待完成、换文件、清掉待完成；写不成就回滚。返回两个备份的路径。在锁里调。"""
    write = write or _atomic
    journal = HS.manifest_bytes(dict(manifest, pending=[{"file": rel, "old": HS._sha(old), "new": HS._sha(new)}]))
    manifest["files"][rel] = HS._sha(new)
    new_manifest = HS.manifest_bytes(manifest)
    mode_t, mode_m = stat.S_IMODE(path.stat().st_mode), stat.S_IMODE(mp.stat().st_mode)
    ts = time.strftime("%Y%m%dT%H%M%S")
    backups = [HS._unique_backup(p, ts) for p in (path, mp)]
    try:
        if path.read_bytes() != old or mp.read_bytes() != old_manifest:
            raise HS.SetupRefused(code + "_settings_changed", "设置在这次操作中发生变化，请重试。")
        for src, backup in zip((path, mp), backups):
            HS.copy_with_same_mode(src, backup)
        try:
            write(mp, journal, mode_m)
            write(path, new, mode_t)
            write(mp, new_manifest, mode_m)
        except OSError:
            try:
                if path.read_bytes() != old:
                    write(path, old, mode_t)
                if mp.read_bytes() != old_manifest:
                    write(mp, old_manifest, mode_m)
            except OSError as rollback_error:
                raise HS.SetupRefused(code + "_settings_rollback_failed",
                                      "安装指纹写入失败，而且设置回滚没有完成。请先从备份恢复 %s 和 install.json，再重试；备份分别是 %s、%s。"
                                      % ((path.name,) + tuple(str(p) for p in backups))) from rollback_error
            raise
    except OSError as exc:
        raise HS.SetupRefused(code + "_settings_write_failed", "%s写入失败；原文件备份保留在 yuanwei 目录（%s）。" % (label, type(exc).__name__)) from exc
    return [str(p) for p in backups]


def read_state(home):
    """只读：{"on": bool, "config_path", "ours": 这份配置是不是原委自己写的 yuanwei.toml, "waiting": 封了没整理的步数或 None, "text"}。"""
    from .config import Config
    config, _cp, _mp, _raw = _load(home)
    cpath = config.get("config_path")
    if not cpath:
        on = True                                                    # 没有配置文件：默认配置，整理开着
    else:
        try:
            on = Config.load(cpath).organize
        except Exception as e:                                       # noqa: BLE001  读不出来要报出来，不当成开着
            raise HS.SetupRefused("organize_config_unreadable", "读不了原委的配置文件（%s）：不知道整理现在是开是关。" % type(e).__name__)
    ours = bool(cpath) and os.path.realpath(cpath) == os.path.realpath(str(Path(home) / "yuanwei" / "yuanwei.toml"))
    waiting = waiting_steps(config.get("db"))
    return {"on": on, "config_path": cpath, "ours": ours, "waiting": waiting, "text": state_text(on, waiting), "db": config.get("db")}


def settings(home, action="status", apply=False):
    """status 看；on／off 改。改默认只列计划；加 apply（--yes）才写。已运行的 Hermes 不会热加载：返回 restart_hermes 提醒用户自行重启。"""
    if action not in ACTIONS:
        raise HS.SetupRefused("bad_organize_action", "操作只能是 on、off 或 status。")
    if apply and action != "status":
        with changing(home, "organize"):
            return _settings(home, action, apply)
    return _settings(home, action, apply)


def _settings(home, action, apply):
    st = read_state(home)
    out = {"action": action, "organize": "on" if st["on"] else "off", "text": st["text"], "sealed_steps_waiting": st["waiting"], "config_path": st["config_path"], "applied": False,
           "changed": False, "would_change": False}
    if action == "status":
        return out
    want_on = action == "on"
    out["would_change"] = st["on"] != want_on
    if not out["would_change"]:
        out["note"] = "整理本来就是%s的，没有要改的。" % ("开" if want_on else "关")
        return out
    if not st["ours"]:
        out["editable"] = False
        out["hint"] = ("你用的是自己的配置文件（%s）：原委不改它。要%s整理，请你自己%s，然后重启 Hermes。"
                       % (st["config_path"], "打开" if want_on else "关掉", "把顶层的 `organize = false` 这一行删掉（或改成 organize = true）" if want_on else "在它顶层（第一个 [表] 之前）加一行 `organize = false`"))
        return out
    directory = Path(home) / "yuanwei"
    mp, tp = directory / "install.json", directory / "yuanwei.toml"
    old_toml, old_manifest, manifest = read_installed(tp, mp, "yuanwei/yuanwei.toml", "organize")
    try:
        new_toml = edit_toml(old_toml.decode("utf-8"), off=not want_on).encode("utf-8")
    except (ValueError, UnicodeDecodeError) as e:
        raise HS.SetupRefused("organize_toml_unsafe", "没能安全地改 yuanwei.toml（%s）；没有改设置。" % type(e).__name__)
    out["restart_hermes"] = bool(apply)
    if not apply:
        out["hint"] = "加 --yes 才会真的改"
        return out
    backups = replace_installed(tp, mp, "yuanwei/yuanwei.toml", old_toml, old_manifest, manifest, new_toml, "organize", "整理开关")
    out.update(applied=True, changed=True, organize="on" if want_on else "off", backups=backups,
               text=state_text(want_on, st["waiting"]))
    return out
