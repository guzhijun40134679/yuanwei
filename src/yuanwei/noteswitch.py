"""便条开关：`yuanwei note on|off|status [hermes]`，和只算不交开关：`yuanwei note trial on|off|status [hermes]`。

便条模式＝每轮回答前先从记忆里找一张便条交给助手；默认是「只给工具」（tools_only），助手自己决定查不查。
开关是这个机器人 `yuanwei/config.json` 里的 `mode`（开＝note，关＝tools_only）。改它只动 config.json 和安装记录 install.json 里它的指纹（备份二者）；
不加 --yes 只列计划；已运行的 Hermes 不会热加载，要重启。备份、指纹、归属核对、符号链接拒绝、锁和中途停下的收尾和整理开关是同一套（organize.py、hermes_setup.py）。
只算不交是同一个文件里的 `note_trial`（布尔）：只在只给工具模式下起作用，每一轮在后台照便条模式算一张，只记用时和条数，不交给助手。
关便条和看状态不依赖 yuanwei.toml 读得了；开便条要读得了。
不读 Hermes 会话、密钥或记忆库的内容。
"""
import json
from pathlib import Path

from . import hermes_setup as HS
from . import organize as OG

ACTIONS = ("on", "off", "status")
MODE_ON, MODE_OFF = "note", "tools_only"
REL = "yuanwei/config.json"
TRIAL_KEY, TRIAL_RECORD = "note_trial", "note-trial.jsonl"
TRIAL_WHAT = ("打开以后：只给工具模式下，每一轮回答前在后台照便条的办法算一张，只算、不交给助手，助手这边一切照旧，也不拖慢回答。记在 %s，一轮一行，只记："
              "时间、结果（算出来了／没有候选／免查／超时／上一次没完／禁读／出错的类型名）、用时、工作区数、候选条数、选中条数、便条的字符数和估算词元、用的是关键词还是混合。"
              "不记问句、原话、消息和会话的编号、指纹。超过 1 MiB 换一个新文件，只留上一份。")


def brought(config_path):
    """便条开着时带上的读取设置（按这个机器人的配置文件算，明写的值优先）。读不了配置抛 HS.SetupRefused：不知道就不说。"""
    from .config import Config
    try:
        cfg = (Config.load(config_path) if config_path else Config()).for_mode(MODE_ON)
    except Exception as e:                                       # noqa: BLE001
        raise HS.SetupRefused("note_config_unreadable", "读不了原委的配置文件（%s）：不知道便条开着时会带上哪几样。" % type(e).__name__)
    return {"search_version": cfg.search_version, "recall_min_budget": cfg.recall_min_budget, "act_reminder": cfg.act_reminder, "note_timeout_s": cfg.note_timeout_s}


def brought_text(b):
    floor = "助手自己带的额度低于 %s 就抬到 %s" % ((format(b["recall_min_budget"], ","),) * 2) if b["recall_min_budget"] else "不设额度下限"
    return "找法 %d、%s、读取结果末尾%s提醒、便条取材最多等 %g 秒" % (b["search_version"], floor, "加一句" if b["act_reminder"] else "不加", b["note_timeout_s"])


def state_text(mode, b):
    """b＝None：带上哪几样不知道（读不了配置文件），只说开还是关。"""
    if mode == MODE_ON:
        return "便条：开（%s）" % brought_text(b) if b else "便条：开"
    return "便条：关（现在是 %s 模式）" % mode


def trial_text(on, mode):
    if not on:
        return "只算不交：关"
    if mode == MODE_ON:
        return "只算不交：开（便条开着，不起作用）"
    return "只算不交：开" if mode == MODE_OFF else "只算不交：开（现在是 %s 模式，不起作用）" % mode


def settings(home, action="status", apply=False):
    """status 看；on／off 改。改默认只列计划；加 apply（--yes）才写。"""
    if action not in ACTIONS:
        raise HS.SetupRefused("bad_note_action", "操作只能是 on、off 或 status。")
    if apply and action != "status":
        with OG.changing(home, "note"):
            return _settings(home, action, apply)
    return _settings(home, action, apply)


def trial(home, action="status", apply=False):
    """只算不交开关：status 看；on／off 改。规矩和便条开关一样。"""
    if action not in ACTIONS:
        raise HS.SetupRefused("bad_note_action", "操作只能是 on、off 或 status。")
    if apply and action != "status":
        with OG.changing(home, "note"):
            return _trial(home, action, apply)
    return _trial(home, action, apply)


def _rewrite(cp, mp, key, value):
    """config.json 改一项以后的内容（写法和安装时一样）。返回 (原字节, 安装记录字节, 安装记录, 新字节)。"""
    old, old_manifest, manifest = OG.read_installed(cp, mp, REL, "note")
    try:
        installed = json.loads(old)
        installed[key] = value
        new = (json.dumps(installed, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")
    except (ValueError, TypeError):
        raise HS.SetupRefused("note_settings_unreadable", "原委 config.json 格式不对。")
    return old, old_manifest, manifest, new


def _settings(home, action, apply):
    config, cp, mp, _raw = OG._load(home, "note")
    mode = config.get("mode", MODE_OFF)                          # 没写就是默认的只给工具（和接头读法一样）
    on = mode == MODE_ON
    trying = config.get(TRIAL_KEY) is True
    b, problem = None, None
    if action != "off":                                          # 关便条不读 yuanwei.toml：它坏了也关得掉
        try:
            b = brought(config.get("config_path"))
        except HS.SetupRefused as e:
            if action == "on":
                raise
            problem = e
    text = state_text(mode, b)
    if problem is not None:
        text += "；读取设置读不了（配置文件打不开或写错了），不知道便条开着时会带上哪几样"
    if trying:
        text += "；" + trial_text(trying, mode)
    out = {"action": action, "note_mode": "on" if on else "off", "mode": mode, "text": text, "brings": b if on else None,
           "note_trial": "on" if trying else "off", "config_path": str(cp), "applied": False, "changed": False, "would_change": False}
    if problem is not None:
        out["settings_problem"] = problem.code
    if action == "status":
        return out
    want_on = action == "on"
    out["would_change"] = on != want_on
    resumes = "" if want_on or not trying else "只算不交开关还开着：便条关着的时候（只给工具模式）它会在后台算。不要的话用 yuanwei note trial off。"
    if not out["would_change"]:
        out["note"] = "便条本来就开着，没有要改的。" if want_on else "便条本来就没开（现在是 %s 模式）：不动它。" % mode
        return out
    target = MODE_ON if want_on else MODE_OFF
    out["new_mode"] = target
    out["note"] = "会把模式从 %s 改成 %s。" % (mode, target) + resumes
    if want_on:
        out["note"] += "开着时会带上：%s。" % brought_text(b)
    old, old_manifest, manifest, new = _rewrite(cp, mp, "mode", target)
    out["restart_hermes"] = bool(apply)
    if not apply:
        out["hint"] = "加 --yes 才会真的改；改完要重启 Hermes"
        return out
    backups = OG.replace_installed(cp, mp, REL, old, old_manifest, manifest, new, "note", "便条开关")
    out.update(applied=True, changed=True, note_mode="on" if want_on else "off", mode=target, text=state_text(target, b), brings=b if want_on else None,
               backups=backups, hint="要重启 Hermes 才生效")
    return out


def _trial(home, action, apply):
    config, cp, mp, _raw = OG._load(home, "note")
    mode = config.get("mode", MODE_OFF)
    on = config.get(TRIAL_KEY) is True
    record = str(Path(home) / "yuanwei" / TRIAL_RECORD)
    out = {"action": action, "note_trial": "on" if on else "off", "mode": mode, "text": trial_text(on, mode), "record": record,
           "config_path": str(cp), "applied": False, "changed": False, "would_change": False}
    if action == "status":
        return out
    if mode == MODE_ON and action == "on":                       # 关照样给关：不然关了便条它又悄悄算起来
        out["note"] = "便条开着，这个开关不起作用：没有改。"
        return out
    want_on = action == "on"
    out["would_change"] = on != want_on
    if not out["would_change"]:
        out["note"] = "只算不交本来就是%s的，没有要改的。" % ("开" if want_on else "关")
        return out
    out["note"] = TRIAL_WHAT % record if want_on else "关掉以后不再在后台算；已经记下的 %s 留着。" % record
    if want_on and mode != MODE_OFF:
        out["note"] += "现在是 %s 模式：这个开关只在只给工具模式下起作用，开了也不起作用。" % mode
    old, old_manifest, manifest, new = _rewrite(cp, mp, TRIAL_KEY, want_on)
    out["restart_hermes"] = bool(apply)
    if not apply:
        out["hint"] = "加 --yes 才会真的改；改完要重启 Hermes"
        return out
    backups = OG.replace_installed(cp, mp, REL, old, old_manifest, manifest, new, "note", "只算不交开关")
    out.update(applied=True, changed=True, note_trial="on" if want_on else "off", text=trial_text(want_on, mode), backups=backups, hint="要重启 Hermes 才生效")
    return out
