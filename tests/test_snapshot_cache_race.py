"""删除和读取撞在一起时，进程内的读取缓存里不留被删掉的话：快照的「还有效吗」和「放进去」之间、读世代和建缓存桶之间。用打桩让删除正好发生在那一步，全部自造数据。"""
import gc
import sys
import threading
import weakref

from helpers import make_mem, out_thread, say, sids_of, Scripted
from test_deletion_core import MARK, delete, world
from yuanwei import loadcache as LC
from yuanwei import reader as RD


def residue(mark=MARK):
    """进程里所有还挂着的缓存中，带这个记号的东西。"""
    gc.collect()
    out = []
    for r in list(RD._READERS):
        for s in r._snaps.values():
            out += [x["content"] for x in s.rows if mark in x["content"]] + [a.text for a in s.anchors if mark in a.text]
    for b in LC._buckets.values():
        for name in ("terms", "stop_terms", "dates", "vocab"):
            out += [k for k in getattr(b, name) if isinstance(k, str) and mark in k]
    return out


def in_thread(fn):
    """在另一个线程里做删除；等它一会儿（改好以后它会在清缓存那一步等读取这边放开锁，不能在这里干等到它结束）。"""
    box = {}
    t = threading.Thread(target=lambda: box.update(result=fn()))
    t.start()
    t.join(1.5)
    return t, box


def test_deletion_between_the_check_and_the_registration_leaves_nothing_cached(tmp_path, monkeypatch):
    mem, _c = world(tmp_path)
    real, started = LC.current, []

    def current(path):
        bucket = real(path)
        if not started:
            started.append(in_thread(lambda: delete(mem)))
        return bucket

    monkeypatch.setattr(LC, "current", current)
    chosen = mem._reader.select(MARK)
    assert started, "删除没有发生在这一步"
    thread, box = started[0]
    thread.join(20)
    assert box["result"].status == "complete", box
    ref = weakref.ref(chosen["snapshot"])
    del chosen
    assert residue() == []
    assert ref() is None, "删掉以后这份旧快照还被什么拿着"


def test_deletion_between_the_last_look_at_the_epoch_and_the_registration(tmp_path, monkeypatch):
    mem, _c = world(tmp_path)
    real, started = mem.store.read_epoch, []

    def read_epoch():
        epoch = real()
        if not started and sys._getframe(1).f_code.co_name == "_register":
            started.append(in_thread(lambda: delete(mem)))
        return epoch

    monkeypatch.setattr(mem.store, "read_epoch", read_epoch)
    mem._reader.select(MARK)
    assert started, "删除没有发生在这一步"
    thread, box = started[0]
    thread.join(20)
    assert box["result"].status == "complete", box
    assert residue() == []


def test_deletion_between_reading_the_epoch_and_creating_the_bucket(tmp_path, monkeypatch):
    mem, _c = world(tmp_path)
    mem._reader.select(MARK)                                                # 先有一个桶和一份快照
    real, fired = mem.store.read_epoch, []

    def read_epoch():
        epoch = real()
        if not fired:
            fired.append(1)
            assert delete(mem).status == "complete"
        return epoch

    monkeypatch.setattr(mem.store, "read_epoch", read_epoch)
    try:
        mem._reader.select(MARK)
    except Exception as e:                                                  # noqa: BLE001  同一个工作区：截点里的删除版本对不上，读取被拒
        assert type(e).__name__ == "HistoryDeleted", e
    assert fired and residue() == []


def test_no_snapshot_is_left_on_a_bucket_that_is_already_out_of_date(tmp_path, monkeypatch):
    """删的是同一个库里另一个工作区：这边读得成，但新建的桶已经是旧世代的，快照不能挂上去。"""
    mem, clock = world(tmp_path)
    other = make_mem(tmp_path, ws="v", provider=Scripted("skip"), clock=clock)
    say(other, "S9", 4, prefix="另一个区的话", date="2027-01-03")
    other.end_session("h", "S9")
    other.run()
    real, fired = other.store.read_epoch, []

    def read_epoch():
        epoch = real()
        if not fired:
            fired.append(1)
            assert delete(mem).status == "complete"
        return epoch

    monkeypatch.setattr(other.store, "read_epoch", read_epoch)
    snap = other._reader.snapshot()
    assert fired and len(snap.rows) == 4
    now = real()
    assert [s for s in other._reader._snaps.values() if s.cache.epoch != now] == []
    again = other._reader.snapshot()                                        # 下一次读照常缓存
    assert other._reader.snapshot() is again


def test_a_snapshot_taken_inside_an_outer_transaction_is_not_cached(tmp_path):
    mem, _c = world(tmp_path)
    with mem.store.read_tx():
        inside = mem._reader.snapshot()
    assert inside not in mem._reader._snaps.values()
    again = mem._reader.snapshot()
    assert mem._reader.snapshot() is again
