"""配置：一个普通的数据类，能从字典或 TOML 文件读。密钥不进配置，只写环境变量的名字。"""
import dataclasses
import hashlib
import json
import os
from typing import Optional

from .cards import LightConfig
from .errors import ConfigError

PROMPT_VERSIONS = ("B0", "A")
LEGACY_PAGE_CHARS = 30000      # 旧做法：recall 一页最多 30,000 字符（recall_page_tokens＝None 的旧参照，和按时间分页的旧路径用）
LONG_LIMIT = 1500              # 超过这个码点数的单条不送去整理（记「超长未整理」），全文照存、全文建索引
MAX_PROVIDER_PARAMS = {"model": "deepseek-flash", "temperature": 0, "reasoning_effort": "high", "max_tokens": 65536}


@dataclasses.dataclass
class Config:
    # ---- 整理（写入）
    organize: bool = True                     # 整理开关（0.1.0a7 起，按机器人存）：True＝照旧整理（默认）；False＝不整理：原话、切句、索引、向量、封步照常，但不拉起整理、不发请求、不要密钥，查回来不挂「未整理」；再打开时按封步顺序补。不进 write_snapshot（不影响整理输入的指纹）
    write_prompt: str = "B0"                  # B0（默认）或 A：切换只影响以后封的步
    allow_summary_edit: bool = True
    strict_grouping: bool = False
    light: LightConfig = dataclasses.field(default_factory=LightConfig)
    long_limit: int = LONG_LIMIT
    # ---- 封步（暂定的工程参数，不是验证过的）
    idle_minutes: int = 30
    max_step_messages: int = 40
    max_step_chars: int = 8000
    # ---- 读取
    retrieval: str = "keyword"                # keyword（基础，纯标准库）或 hybrid（要向量）
    vector_fallback: str = "strict"           # 混合模式缺向量时：strict＝报错（库默认，研究装置的护栏）；partial＝有向量的照走、缺的只靠关键词，并登记（向导写这个）
    index_version: int = 3                    # 新工作区用 3（单条不限 98 段，另认英文句末）；2＝旧切法（已有工作区照存着的版本）；参照回放用 1
    ruler_version: int = 2                    # 估算词元的尺子：2＝尺子 2（按字符类加权，英文不再多算）；1＝旧尺（研究回放和旧参照用）
    relevance_floor: bool = True              # 相关度下限：True＝开（默认，关键词命中或达到已标定语义下限才算候选）；False＝关，恢复小修 31 之前的取材（研究回放和旧参照用，不带来源说明）
    split_version: str = "split-2"            # 整理句子的切法：split-2＝另认英文句末；split-1＝旧切法。只影响以后封的步（封步时写进快照）
    first_budget: int = 16000                 # 第一遍（主线优先）的上限（尺子的估算词元）；实际第一遍＝min(first_budget，总额×2÷3)（recall_budget 开着时）
    total_budget: int = 24000                 # 一次查询总额的上限（助手带 budget 也最多到这里）
    recall_budget: Optional[int] = 8000       # 不带 budget 的主动查，每次总共交多少（0.1.0a4 起默认 8,000）；总额＝min(带的 budget 或这个值，total_budget)；None＝旧算法（不带 budget 就是 total_budget，第一遍＝min(first_budget，总额)），旧参照用
    pool_cap: int = 10
    neighbors: int = 1
    recall_ranked_pages: bool = True          # True：按选料名次整组分页，页内按时间；False：旧参照按整份时间分页
    recall_page_tokens: Optional[int] = 14000 # recall 一页的主上限，按 ruler_version 的尺子量（尺子 2 下中文约 3 万字、英文远多于 3 万字符）；整组不拆；宿主硬限制另外独立核。None＝旧做法：只按字符分页（旧参照）
    recall_page_chars: Optional[int] = None   # 额外的字符上限（宿主单次返回上限更小时调小）；None＝不设（recall_page_tokens 开着时）；旧参照（recall_page_tokens＝None）和按时间分页的旧路径里 None 就是 30,000
    get_messages_page_tokens: int = 8000
    # ---- 便条（自动档）：数值是离线测量前的暂定值；相关度门的门槛待测量后定，在那之前写「关」(None) 并标「待定」
    note_chars: int = 24000                   # 字符上限，只当安全兜底：默认值不会先于词元额度顶住（尺子 2 最轻的字符 177‰，4,200 词元最多约 23,700 字符）；宿主钩子路径的上限另外独立核；旧参照写 8000
    note_tokens: int = 4200                   # 便条的主上限（估算词元，按 ruler_version 的尺子量）；首段占三分之二
    note_oversize: str = "stop"               # 整条放不下：stop＝停（研究原规则），skip＝跳过接着装。两种在测量里分不出，默认保持 stop
    note_free_gate: bool = True               # 免查门（只管整句寒暄、应答和显式标明的宿主命令不查）；读取权限（禁读）不受这个开关影响，始终执行
    note_tau_kw: float = None                 # 关键词覆盖率门槛；None＝关（默认）
    note_tau_vec: float = None                # 向量相似度门槛；None＝关（默认）；纯关键词模式不起作用
    note_gates_status: str = "预览候选：关"
    rule_in_note: bool = False                # True：把常驻规矩那句放进便条开头
    note_max_listed: int = 10
    # ---- 费用（软阈值）
    daily_cap_cny: float = None               # 每日软阈值；None＝不设
    price_in_miss_cny_per_m: float = 2.0
    price_in_hit_cny_per_m: float = 0.04
    price_out_cny_per_m: float = 8.0
    worst_out_factor: int = 2
    # ---- 提供方（密钥只写环境变量名）
    provider: dict = dataclasses.field(default_factory=lambda: {"base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY", "timeout": 600,
                                                                 "params": dict(MAX_PROVIDER_PARAMS)})
    # 向量服务；还可以有：identity、runtime、timeout_query（10）、timeout_worker（60）、backfill_batch（16）、breaker_seconds（30）、worker_max_run_seconds（600）、backoff_seconds、allow_remote、weak_identity
    embedding: dict = dataclasses.field(default_factory=lambda: {"base_url": None, "api_key_env": None, "model": None, "timeout": 120})
    answer_timezone: str = "Asia/Bangkok"
    # ---- 新设置一律加在最后：按位置传参的旧代码靠前面各项的次序
    # 下面三项只管读取；None＝跟着模式走（见 for_mode），没调过 for_mode 的直接用法（库接口、命令行、MCP）按 1／0／False
    search_version: Optional[int] = None      # 找法版本：1＝现行；2＝去英文常用词、向量取前 200、查询向量加检索提示、按时间找（便条模式默认 2）
    recall_min_budget: Optional[int] = None   # 带了 budget 而且低于它就抬到它（仍不超过 total_budget）；0＝不设；没带 budget 的照旧（便条模式默认 8,000）
    act_reminder: Optional[bool] = None       # recall、get_messages、attachments 成功返回的末尾加一句提醒（rules.ACT_REMINDER）（便条模式默认开）
    note_timeout_s: float = 6.0               # 便条模式取材最多等几秒；要小于宿主外层的 8 秒

    def validate(self):
        if not isinstance(self.organize, bool):
            raise ConfigError("organize 只能是 true 或 false，实际 %r" % (self.organize,))
        if self.write_prompt not in PROMPT_VERSIONS:
            raise ConfigError("write_prompt 只能是 %s，实际 %r" % (PROMPT_VERSIONS, self.write_prompt))
        if self.search_version is not None and (self.search_version not in (1, 2) or isinstance(self.search_version, bool)):
            raise ConfigError("search_version 只能是 1 或 2（不设＝跟着模式走），实际 %r" % (self.search_version,))
        v = self.recall_min_budget
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
            raise ConfigError("recall_min_budget 要么不设（None），要么是 0 或正整数，实际 %r" % (v,))
        if self.act_reminder is not None and not isinstance(self.act_reminder, bool):
            raise ConfigError("act_reminder 只能是 true 或 false（不设＝跟着模式走），实际 %r" % (self.act_reminder,))
        v = self.note_timeout_s
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 8:
            raise ConfigError("note_timeout_s 要是大于 0、小于 8 的秒数（Hermes 外层只等 8 秒），实际 %r" % (v,))
        if not isinstance(self.recall_ranked_pages, bool):
            raise ConfigError("recall_ranked_pages 必须是布尔值")
        for k in ("recall_page_tokens", "recall_page_chars", "recall_budget"):
            v = getattr(self, k)
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
                raise ConfigError("%s 要么不设（None），要么是正整数，实际 %r" % (k, v))
        if self.retrieval not in ("keyword", "hybrid"):
            raise ConfigError("retrieval 只能是 keyword 或 hybrid，实际 %r" % (self.retrieval,))
        if self.vector_fallback not in ("strict", "partial"):
            raise ConfigError("vector_fallback 只能是 strict 或 partial，实际 %r" % (self.vector_fallback,))
        if self.index_version not in (1, 2, 3):
            raise ConfigError("index_version 只能是 1、2 或 3")
        if self.ruler_version not in (1, 2) or isinstance(self.ruler_version, bool):
            raise ConfigError("ruler_version 只能是 1 或 2，实际 %r" % (self.ruler_version,))
        if not isinstance(self.relevance_floor, bool):
            raise ConfigError("relevance_floor 只能是 true 或 false，实际 %r" % (self.relevance_floor,))
        if self.split_version not in ("split-1", "split-2"):
            raise ConfigError("split_version 只能是 split-1 或 split-2，实际 %r" % (self.split_version,))
        if self.note_oversize not in ("stop", "skip"):
            raise ConfigError("note_oversize 只能是 stop 或 skip，实际 %r" % (self.note_oversize,))
        for k in ("note_tau_kw", "note_tau_vec"):
            v = getattr(self, k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1):
                raise ConfigError("%s 要么不设（关），要么是 0 到 1 之间的数，实际 %r" % (k, v))
        for k in ("note_chars", "note_tokens", "note_max_listed"):
            v = getattr(self, k)
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise ConfigError("%s 必须是正整数" % k)
        for k in ("idle_minutes", "max_step_messages", "max_step_chars", "long_limit", "first_budget", "total_budget"):
            v = getattr(self, k)
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise ConfigError("%s 必须是正整数" % k)
        return self

    def for_mode(self, mode):
        """返回一份把跟着模式走的项（None）换成实际值的副本：便条模式＝找法 2、带的额度最低 8,000、加提醒；其余模式＝找法 1、不设、不加。明写了的值不动。"""
        note = mode == "note"
        fill = {"search_version": 2 if note else 1, "recall_min_budget": 8000 if note else 0, "act_reminder": note}
        return dataclasses.replace(self, **{k: v for k, v in fill.items() if getattr(self, k) is None})

    def page_chars_cap(self):
        """旧做法（按字符）的页上限：显式设了用显式值，没设就是 30,000。"""
        return self.recall_page_chars if self.recall_page_chars is not None else LEGACY_PAGE_CHARS

    def read_budgets(self, total_budget=None, first_budget=None):
        """（总额，第一遍）。recall_budget 开着：总额＝min(带的 total_budget 或 recall_budget，total_budget 上限)，第一遍＝min(first_budget，总额×2÷3 向下取整)；
        recall_budget＝None（旧算法）：总额＝min(带的 total_budget 或 total_budget 上限，上限)，第一遍＝min(first_budget，总额)。
        recall_min_budget 设了：带的 total_budget 低于它先抬到它（上限照旧管）；没带的不受影响。"""
        if total_budget and self.recall_min_budget and total_budget < self.recall_min_budget:
            total_budget = self.recall_min_budget
        if self.recall_budget is None:
            total = min(total_budget or self.total_budget, self.total_budget)
            return total, min(first_budget or self.first_budget, total)
        total = min(total_budget or self.recall_budget, self.total_budget)
        return total, min(first_budget or self.first_budget, total * 2 // 3)

    def relaxable_budget(self, total_budget, total):
        """选空了（有相关候选、第一条整条装不下）时，能不能把这一次放宽到 total_budget 再选：只有新算法（recall_budget 开着）、调用方没带 budget、
        而且这次的总额还没到 total_budget 才行。旧算法（recall_budget＝None）永远不放宽，和以前一样。"""
        return self.recall_budget is not None and not total_budget and total < self.total_budget

    def write_snapshot(self, legacy=False):
        """影响整理输入的那些项的完整快照（封步时存进这一步，执行和重试都按它来）。
        切句版本和尺子版本记在顶层（split_version、ruler_version）；两样都是旧版（split-1、尺子 1）时不写这两项，快照和指纹和升级前逐字一样；
        没有这两项的旧步，执行时按 split-1 和尺子 1 处理（见 snapshot_versions）。legacy＝True：只给「没有存快照的旧步」核指纹用，永远是旧格式。"""
        snap = {"light": self.light.as_dict(), "allow_summary_edit": self.allow_summary_edit, "strict_grouping": self.strict_grouping, "long_limit": self.long_limit}
        if not legacy and (self.split_version != "split-1" or self.ruler_version != 1):
            snap["split_version"], snap["ruler_version"] = self.split_version, self.ruler_version
        return snap

    @staticmethod
    def snapshot_versions(snap):
        """快照里的（切句版本，尺子版本）；没有这两项的旧快照是（split-1，尺子 1）。"""
        return snap.get("split_version", "split-1"), snap.get("ruler_version", 1)

    @staticmethod
    def snapshot_version(snap):
        """快照的指纹（就是写进每一步的配置版本）。"""
        return hashlib.sha256(json.dumps(snap, sort_keys=True).encode("utf-8")).hexdigest()[:12]

    def config_version(self, legacy=False):
        """写进每一步的配置版本：影响整理输入的那些项的指纹。"""
        return self.snapshot_version(self.write_snapshot(legacy))

    @classmethod
    def from_dict(cls, d):
        d = dict(d or {})
        light = d.pop("light", None)
        c = cls(**d)
        if light:
            c.light = LightConfig(**light)
        return c.validate()

    @classmethod
    def load(cls, path):
        try:
            import tomllib
            with open(path, "rb") as f:
                return cls.from_dict(tomllib.load(f))
        except OSError as e:
            raise ConfigError("读不到配置文件：%s" % e)


def api_key(env_name, key_file=None):
    """取密钥：先读这个机器人自己的密钥文件（key_file，权限要对），再读全局密钥文件（只有给了 key_file 才看），再读环境变量；都没有就报错（文字里只有变量名，没有值）。"""
    from . import keystore
    v, src = keystore.lookup(env_name, key_file)
    if not v:
        if src.startswith("file_unusable"):
            raise ConfigError("密钥文件不能用（%s），环境变量 %s 也没有设置" % (src.split(":", 1)[1], env_name))
        raise ConfigError("环境变量 %s 没有设置" % env_name)
    return v
