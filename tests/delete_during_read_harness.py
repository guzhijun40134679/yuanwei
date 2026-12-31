"""读取和删除撞在一起的装置：让读取停在它走到的某一行，在另一个线程里把一段对话删完（至少删除的那一笔提交掉），再放行。全部自造数据。

看三样：库和配置目录的字节里没有被删原话、也没有被删消息的编号；交出去的文字里没有它们（删除发生在这次读取全部「交出」登记提交之后的那几行除外）；删除最后是 complete。"""
import glob
import json
import os
import shutil
import sqlite3
import sys
import threading
import time

from helpers2 import fill
from test_hermes_workspace import World, call, turn
from yuanwei import hermes_workspace as HW
from yuanwei.deletion import DeletionService, legacy_conv_id

FILES = ("access.py", "cross_recall.py", "hermes_adapter.py", "modes.py", "note.py", "paging.py", "ranked_pages.py", "reader.py", "tools.py", "sqlstore.py")
MARK = "蓝色标记甲"                                     # 只出现在要删的那段对话里
NAMES = {"life": "生活", "proj:p-a": "甲项目", "proj:p-b": "乙项目"}


def texts(prefix, n, size=1):
    return ["%s第%d句：预算相关的事情 %d。" % (prefix, i, i) + "补充说明" * size for i in range(1, n + 1)]


class DelWorld(World):
    """每个工作区两段对话：del-<区>（带记号，要删）、keep-<区>（留着）。"""

    def __init__(self, tmp_path, keys=("life",), n=3, size=1, mode="tools_only", scope=None, mem_cfg=None, **cfg):
        super().__init__(tmp_path, scope=scope or ("isolated" if len(keys) == 1 else "all_open"), seed=False, mem_cfg=mem_cfg)
        self.adapters = []
        self.cfg["mode"] = mode
        self.cfg.update(cfg)
        for key in keys:
            fill(self.mem(key), "del-" + key, texts(MARK + NAMES[key], n, size), host="hermes")
            fill(self.mem(key), "keep-" + key, texts("绿色保留" + NAMES[key], 2, size), host="hermes")
            HW.remember(str(self.home), {"key": key, "kind": "life" if key == "life" else "project", "label": NAMES[key], "reason": None})

    def adapter(self, *args, **kw):
        self.adapters.append(super().adapter(*args, **kw))
        return self.adapters[-1]

    def discard(self):
        """这一个停点用完：关掉自己开的库，删掉自己建的这个目录（在测试的 tmp_path 里）。"""
        for a in self.adapters:
            a.shutdown()
        for m in self.mems.values():
            m.close()
        shutil.rmtree(self.tmp)

    @property
    def db(self):
        return next(iter(self.mems.values())).db_path

    def doomed(self, key):
        """要删的那段对话：(消息编号们)。"""
        m = self.mem(key)
        return [r["msg_id"] for r in m.store.list_messages(m.ns) if r["session_id"] == "del-" + key]

    def delete(self, key):
        m = self.mem(key)
        svc = DeletionService(m.db_path, config_dir=m.config_dir, clock=m.clock)
        try:
            r = svc.delete_conversation(legacy_conv_id("hermes", "del-" + key, ""))
            for _ in range(20):
                if r.status == "complete" or not svc.incomplete():
                    break
                time.sleep(0.05)
                r = svc.finish(r.del_id)
            return r
        finally:
            svc.close()


def _probe(db, sql=None):
    c = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        if sql:
            return c.execute(sql).fetchall()
        c.execute("BEGIN IMMEDIATE")
        c.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        c.close()


def returned_rows(db):
    return _probe(db, "SELECT COUNT(*) FROM read_log WHERE kind='returned'")[0][0]


def mark_of(key):
    return MARK + NAMES[key]


def leftovers(world, key, ids):
    blob = b""
    db = world.db
    for p in [db, db + "-wal"] + glob.glob(os.path.join(db + ".d", "*")):
        if os.path.isfile(p):
            with open(p, "rb") as f:
                blob += f.read()
    return [x for x in [mark_of(key)] + list(ids) if x.encode() in blob]


class Stepper:
    """在读取走到第一处 target（(文件, 行号, 第几次)）之后、第一个没有人拿着写事务的行上，跑 action。target＝None 只记录走过哪些行。"""

    def __init__(self, db, target=None, action=None):
        self.db, self.target, self.action = db, target, action
        self.seen, self.names, self.count, self.armed, self.fired, self.thread = [], {}, {}, False, None, None
        self.box = {}

    def _line(self, frame, event, arg):
        if event == "line" and self.fired is None:
            key = (frame.f_code.co_filename, frame.f_lineno)
            n = self.count.get(key, 0) + 1
            self.count[key] = n
            if self.target is None:
                if n <= 2:
                    self.seen.append(key + (n,))
                    self.names[key + (n,)] = frame.f_code.co_name
            elif self.armed or key + (n,) == self.target:
                self.armed = True
                if _probe(self.db):
                    self._fire()
        return self._line

    def _global(self, frame, event, arg):
        path = frame.f_code.co_filename
        if threading.current_thread().name == "deleter" or os.path.basename(path) not in FILES or os.path.basename(os.path.dirname(path)) != "yuanwei":
            return None
        return self._line

    def _fire(self):
        self.fired = returned_rows(self.db)
        before = _probe(self.db, "SELECT SUM(del_ver) FROM workspaces")[0][0]

        def work():
            sys.settrace(None)
            try:
                self.box["result"] = self.action()
            except BaseException as e:                              # noqa: BLE001
                self.box["error"] = e
        self.thread = threading.Thread(target=work, name="deleter")
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline and self.thread.is_alive():
            r = _probe(self.db, "SELECT SUM(del_ver) FROM workspaces")
            if r and r[0][0] != before:
                break
            time.sleep(0.002)
        self.thread.join(0.3)                                       # 删除可能在等读取放开缓存锁或读事务：不在这里干等

    def run(self, op):
        old = sys.gettrace()
        threading.settrace(self._global)
        sys.settrace(self._global)
        try:
            return op()
        finally:
            sys.settrace(old)
            threading.settrace(None)


# 平时只从「取完材料以后要写库、要交出」的这些函数里均匀取最多 POINTS 个停点；设 YUANWEI_EVERY_LINE=1 时走过的每一行都停（很慢）。
POINTS = 40
WRITE_AND_DELIVER = {"assembled", "finish_read", "_deleted", "_log", "_log_ticket", "put_cursor", "update_cursor", "recall_first", "recall_next", "first", "page", "persist", "_finish",
                     "_note", "_note_multi", "_sources_blocked", "execute", "_check_sources", "_deleted_at_end", "_multi_legacy", "get_messages_fit", "_read_with_permit", "_deliver"}


def evenly(points, n):
    """从头到尾均匀取最多 n 个，首尾都取。"""
    if len(points) <= n:
        return points
    return [points[round(i * (len(points) - 1) / (n - 1))] for i in range(n)]


def sweep(make, victim, tmp_path):
    """make(tmp) → (world, op)：op() 返回交给助手的文字。victim＝删哪个工作区的那段对话。一行一行停，返回出问题的点。"""
    world, op = make(tmp_path / "discover")
    base = returned_rows(world.db)
    st = Stepper(world.db)
    plain = st.run(op)
    total = returned_rows(world.db) - base
    ids = world.doomed(victim)
    assert world.delete(victim).status == "complete"
    control = leftovers(world, victim, ids)
    assert control == [], "读完以后再删都清不干净（和撞在一起无关）：%r" % control
    world.discard()
    bad, points = [], list(dict.fromkeys(st.seen))
    if os.environ.get("YUANWEI_EVERY_LINE") != "1":
        points = evenly([p for p in points if p[2] == 1 and st.names[p] in WRITE_AND_DELIVER], POINTS)
    for i, point in enumerate(points):
        world, op = make(tmp_path / ("p%d" % i))
        ids = world.doomed(victim)
        start = returned_rows(world.db)
        stepper = Stepper(world.db, point, lambda: world.delete(victim))
        try:
            out = stepper.run(op)
        except Exception as e:                                      # noqa: BLE001  读取被删除打断可以报错，不能交出被删的话
            out = "%s" % e
        if stepper.fired is None:
            world.discard()
            continue
        stepper.thread.join(30)
        where = "%s:%d#%d" % (os.path.basename(point[0]), point[1], point[2])
        if "error" in stepper.box or stepper.box.get("result") is None:
            bad.append((where, "删除出错", repr(stepper.box.get("error"))))
            if not stepper.thread.is_alive():                       # 删除线程还活着就留着目录，不在它脚下删
                world.discard()
            continue
        result = stepper.box["result"]
        if result.status != "complete":                             # 读取结束以后接着做完
            svc = DeletionService(world.db, config_dir=world.db + ".d", clock=world.mem(victim).clock)
            try:
                result = svc.finish(result.del_id)
            finally:
                svc.close()
        if result.status != "complete":
            bad.append((where, "删除没做完", "%s %s" % (result.status, result.code)))
        left = leftovers(world, victim, ids)
        if left:
            bad.append((where, "库里还有", "%d 样" % len(left)))
        if (mark_of(victim) in out or any(x in out for x in ids)) and not (total and stepper.fired - start >= total):
            bad.append((where, "交出了被删的话", out[:60]))
        world.discard()
    return plain, len(points), bad
