"""读取侧的进程内缓存（只在内存里，不落盘）：每个库一个桶。

桶里几样东西：句子文字 → 切词结果（去英文常用词的另放一份）；消息文字 → 解析出来的日期（按时间找用）；编码身份 → 最近一次建索引用的那份文档向量矩阵（已归一化）。
删除版本、库编号、库文件任何一个变了，整个桶丢掉（见 Reader._sync）；同进程的删除由 reader.purge_all 当场丢。
正在进行中的读取手里拿的是自己开始那一刻的桶：桶被丢掉以后它写进去的东西跟着这次读取一起消失，进不了新桶。
"""
import threading

MATRIX_LIMIT = 300 * 1024 * 1024        # 全进程留着的向量矩阵合计不超过这么多字节；单份超过就不留


class Bucket:
    def __init__(self, epoch):
        self.epoch = epoch
        self.terms = {}                 # 句子文字 → ({词项: 次数}, 词项数)
        self.stop_terms = {}            # 同上，去掉英文常用词的（找法 2）；和 terms 分开放，不串
        self.dates = {}                 # 消息文字 → 正文里写明的日期（when.found 的结果）
        self.vocab = {}                 # 同一个词项字符串只存一份（不用 sys.intern：丢桶时要跟着一起放掉）
        self.matrices = {}              # 编码身份 → (矩阵, {文字哈希: (行号, 库里的 rowid)})

    def clear(self):
        self.terms.clear()
        self.stop_terms.clear()
        self.dates.clear()
        self.vocab.clear()
        self.matrices.clear()


_lock = threading.RLock()
_buckets = {}
lock = _lock                            # 删除清理和「快照登记」用同一把锁（见 reader.purge_all、Reader._register）。拿着它的时候可以再拿库连接的锁，反过来不行


def current(path):
    return _buckets.get(path)


def get(path, epoch):
    """这个库现在世代的桶。返回 (桶, 是不是刚把一个旧世代的桶丢掉了)。"""
    with _lock:
        b = _buckets.get(path)
        if b is not None and b.epoch == epoch:
            return b, False
        stale = b is not None
        if stale:
            b.clear()
        b = _buckets[path] = Bucket(epoch)
        return b, stale


def drop(path=None):
    """丢掉一个库的桶；path＝None 是全部。"""
    with _lock:
        for p in list(_buckets):
            if path is None or p == path:
                _buckets.pop(p).clear()


def keep_matrix(path, bucket, fp, matrix, rows):
    """留下这一份矩阵（替换掉这个库原来留的）。桶已经被丢掉、或超过上限，就不留。返回留没留。"""
    with _lock:
        if _buckets.get(path) is not bucket:
            return False
        bucket.matrices.clear()
        if matrix.nbytes > MATRIX_LIMIT:
            return False
        others = [b for b in _buckets.values() if b is not bucket]
        if matrix.nbytes + sum(m.nbytes for b in others for m, _ in b.matrices.values()) > MATRIX_LIMIT:
            for b in others:
                b.matrices.clear()
        bucket.matrices[fp] = (matrix, rows)
        return True
