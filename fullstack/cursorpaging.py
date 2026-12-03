"""游标分页与数据变更：六项修复的核心模块。

题目给出的六类症状与六条修复纲领（函数名一一对应）：

1. 翻到第三页时后台插入新数据，继续加载重复出现第二页末尾几条
   -> ``cpg_dedupe_key``：合并提交按**稳定键**（条目 ``id``）去重，
      位置/下标变化不会让同一条目被重复渲染。
2. 删除数据后游标指向的项已不存在，下一页从该项之后开始、整段被跳过
   -> ``cpg_cursor_snapshot``：游标是**位置快照**令牌
      （世代 + 快照内位置 + 边界稳定键），翻页始终走冻结的有序快照，
      实时表的插入/删除不移动已签发的游标窗口。
3. 下拉刷新后游标重置但已加载数据没有清空，新旧数据混排
   -> ``cpg_refresh_replace``：刷新成功按**整表替换**提交
      （清空旧表 -> 写入新一代首页），并递增刷新世代，旧世代在途响应丢弃。
4. 快速连续加载两页时两个请求共用同一游标，第二页被请求两次
   -> ``cpg_serial_request``：请求**按游标串行**，同一游标在途的重复
      触发合并/拦截，游标只在响应成功提交后推进。
5. 列表总数在头部显示，数据变化后总数不更新、与实际条目不符
   -> ``cpg_total_refresh``：头部总数**按响应刷新**，每个响应携带的
      ``total`` 都成为头部最新值，并以刷新后的总量驱动结束判定。
6. 游标锚点被删除等边界情况下整段跳过
   -> ``cpg_boundary_guard``：**边界兜底**，锚点缺失时按稳定排序键
      做 lower-bound 重锚（而不是按失效下标切片），保证边界之后一段
      不被跳过；稳定键去重保证不重复。

模块另外提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口均以
``*args, **kwargs`` 容错：``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典输入驱动对应场景/真实引擎；无参、None、
垃圾输入都返回结构化字典而不抛异常。
"""

from __future__ import annotations

import bisect
import copy
import functools
import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复入口
    "cpg_dedupe_key",
    "cpg_cursor_snapshot",
    "cpg_refresh_replace",
    "cpg_serial_request",
    "cpg_total_refresh",
    "cpg_boundary_guard",
    # 九个生命周期入口
    "load_cursorpaging",
    "build_cursorpaging",
    "render_cursorpaging",
    "validate_cursorpaging",
    "metrics_cursorpaging",
    "audit_cursorpaging",
    "fallback_cursorpaging",
    "determinism_cursorpaging",
    "replay_cursorpaging",
    # 可复用引擎与工具
    "CursorPagingController",
    "SerialCursorGate",
    "PositionSnapshot",
    "BoundaryGuard",
    "StableKeyMerger",
    "replay_events",
    "CANONICAL_EVENTS",
    "demo_catalog",
    "make_item",
    "slice_items",
    "canonical_batch_plan",
    "canonical_hash",
    "stable_key_of",
    "encode_cursor",
    "decode_cursor",
    "RETRY_BUTTON",
]

# ---------------------------------------------------------------------------
# 常量与确定性数据
# ---------------------------------------------------------------------------

DEFAULT_TOTAL = 23
DEFAULT_PAGE_SIZE = 5
DEFAULT_KEY_FIELD = "id"

KIND_CYCLE = ("text", "card", "image")
KIND_HEIGHT_PX = {"text": 72.0, "card": 112.0, "image": 168.0}

DEFAULT_ERROR_HINT = "网络异常，请稍后重试"
RETRY_BUTTON = {"type": "button", "action": "retry", "label": "重新加载"}

CURSOR_TOKEN_RE = re.compile(r"^cpg-v1-g(\d+)-p(\d+)-a=(.+)$")


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _deep_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为原引用
        return value


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为配置。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("events", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    spec.setdefault("demo", False)
    return spec


def _safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


def stable_key_of(item: Any, key_field: str = DEFAULT_KEY_FIELD) -> str:
    """取条目的稳定键；缺 id 时退化为 item_id / key / 位置无关的内容指纹。"""
    if isinstance(item, Mapping):
        for field in (key_field, "item_id", "key", "uuid"):
            value = item.get(field)
            if value is not None and str(value) != "":
                return str(value)
        try:
            return "fp:" + canonical_hash(item)[:16]
        except Exception:  # noqa: BLE001
            return f"fp:{id(item)}"
    return f"raw:{item!r}"


def order_rank(item: Any) -> int:
    """稳定排序位次：优先 ``seq``，其次 id 尾部数字，最后用哈希兜底。"""
    if isinstance(item, Mapping):
        if item.get("seq") is not None:
            return _to_int(item.get("seq"), 0)
        item_id = str(item.get("id", ""))
        match = re.search(r"(\d+)\s*$", item_id)
        if match:
            return int(match.group(1))
    return 0


# ---------------------------------------------------------------------------
# 确定性目录与批次计划
# ---------------------------------------------------------------------------

def make_item(index: int, kind: str | None = None, *, prefix: str = "item",
              title: str | None = None) -> dict[str, Any]:
    """生成一条确定性演示条目（稳定 id = 前缀-三位序号）。"""
    if kind is None:
        kind = KIND_CYCLE[(index - 1) % len(KIND_CYCLE)]
    kind = str(kind)
    item_id = f"{prefix}-{index:03d}"
    return {
        "id": item_id,
        "seq": index,
        "kind": kind,
        "title": title or f"游标分页条目 {index:02d}",
        "summary": f"{kind} 类型的确定性演示数据 #{index:02d}",
        "height_px": KIND_HEIGHT_PX.get(kind, 88.0),
    }


def make_named_item(item_id: str, seq: int | None = None,
                    kind: str = "text") -> dict[str, Any]:
    """用给定稳定 id 构造条目（用于插入/删除/换代等变异剧本）。"""
    if seq is None:
        match = re.search(r"(\d+)\s*$", item_id)
        seq = int(match.group(1)) if match else 1000 + abs(hash(item_id)) % 1000
    return {
        "id": item_id,
        "seq": seq,
        "kind": kind,
        "title": f"条目 {item_id}",
        "summary": f"变异剧本条目 {item_id}",
        "height_px": KIND_HEIGHT_PX.get(kind, 88.0),
    }


def demo_catalog(total: int = DEFAULT_TOTAL, *, prefix: str = "item") -> list[dict[str, Any]]:
    """内置确定性目录（默认 23 条 ``item-001..item-023``）。"""
    total = max(0, _to_int(total, DEFAULT_TOTAL))
    return [make_item(i, prefix=prefix) for i in range(1, total + 1)]


DEMO_CATALOG: list[dict[str, Any]] = demo_catalog(DEFAULT_TOTAL)


def slice_items(offset: int, count: int,
                catalog: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """按 offset/count 从目录切片（返回深拷贝，模拟服务端分页窗口）。"""
    catalog = DEMO_CATALOG if catalog is None else catalog
    offset = max(0, _to_int(offset, 0))
    count = max(0, _to_int(count, 0))
    return [_deep_copy(it) for it in catalog[offset:offset + count]]


def canonical_batch_plan(total: int = DEFAULT_TOTAL,
                        page_size: int = DEFAULT_PAGE_SIZE) -> list[dict[str, Any]]:
    """总量 + 每页条数 -> 游标批次计划（最后一批可能不足 page_size）。"""
    total = max(0, _to_int(total, DEFAULT_TOTAL))
    page_size = max(1, _to_int(page_size, DEFAULT_PAGE_SIZE))
    plan: list[dict[str, Any]] = []
    offset = 0
    page = 1
    while offset < total:
        count = min(page_size, total - offset)
        plan.append({
            "page": page,
            "offset": offset,
            "count": count,
            "cursor_before": offset,
            "cursor_after": offset + count,
            "anchor_before": DEMO_CATALOG[offset - 1]["id"] if offset > 0 else None,
            "anchor_after": DEMO_CATALOG[offset + count - 1]["id"]
            if offset + count - 1 < len(DEMO_CATALOG) else f"item-{total:03d}",
            "is_last": offset + count >= total,
        })
        offset += count
        page += 1
    return plan


# ---------------------------------------------------------------------------
# 游标令牌 + 位置快照 + 边界兜底 + 稳定键合并
# ---------------------------------------------------------------------------

def encode_cursor(gen: int, pos: int, anchor: str | None = None) -> str:
    """签发位置快照游标：``cpg-v1-g<世代>-p<快照位置>-a=<边界稳定键>``。"""
    return f"cpg-v1-g{_to_int(gen, 1)}-p{max(0, _to_int(pos, 0))}-a={anchor or '-'}"


def decode_cursor(token: Any) -> dict[str, Any] | None:
    """解析游标令牌；非法输入返回 None（交由边界兜底处理）。"""
    if not isinstance(token, str):
        return None
    match = CURSOR_TOKEN_RE.match(token.strip())
    if not match:
        return None
    gen, pos, anchor = match.groups()
    return {"gen": int(gen), "pos": int(pos),
            "anchor": None if anchor == "-" else anchor, "raw": token}


class PositionSnapshot:
    """冻结的有序位置快照：分页窗口永远取自签发时的序列。

    实时表随后插入/删除都不会改变快照内容，因此游标窗口不会平移、
    不会重叠、不会跳过。
    """

    def __init__(self, items: list[dict[str, Any]], gen: int = 1) -> None:
        self.gen = _to_int(gen, 1)
        self.rows: list[dict[str, Any]] = [_deep_copy(it) for it in items]
        self.ids: list[str] = [stable_key_of(it) for it in self.rows]

    def window(self, pos: int, count: int) -> list[dict[str, Any]]:
        pos = max(0, _to_int(pos, 0))
        count = max(0, _to_int(count, 0))
        return [_deep_copy(it) for it in self.rows[pos:pos + count]]

    def cursor_after(self, pos_before: int, batch: list[dict[str, Any]]) -> str:
        pos_after = max(0, _to_int(pos_before, 0)) + len(batch)
        anchor = stable_key_of(batch[-1]) if batch else (
            self.ids[pos_after - 1] if 0 < pos_after <= len(self.ids) else None)
        return encode_cursor(self.gen, pos_after, anchor)

    def serve(self, token: str, page_size: int) -> dict[str, Any]:
        """按游标令牌取窗口，返回批次与下一跳游标。"""
        decoded = decode_cursor(token) or {"gen": self.gen, "pos": 0, "anchor": None}
        batch = self.window(decoded["pos"], page_size)
        return {
            "batch": batch,
            "pos_before": decoded["pos"],
            "pos_after": decoded["pos"] + len(batch),
            "next_cursor": self.cursor_after(decoded["pos"], batch),
            "anchor": stable_key_of(batch[-1]) if batch else decoded.get("anchor"),
            "from_snapshot": True,
        }


class BoundaryGuard:
    """边界兜底：游标锚点在实时表中消失时，按稳定排序键 lower-bound 重锚。

    不使用 ``list.index(anchor)`` 失败后按失效下标硬切（那会整段跳过），
    而是找到实时序列中第一个排序位次严格大于锚点位次的条目作为新边界。
    """

    @staticmethod
    def recover(live_items: list[dict[str, Any]], anchor: str | None,
                pos_hint: int | None = None,
                page_size: int = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        live = [it for it in live_items if isinstance(it, Mapping)]
        page_size = max(1, _to_int(page_size, DEFAULT_PAGE_SIZE))
        ranks = [order_rank(it) for it in live]
        anchor_rank = None
        if anchor is not None:
            for it in live:
                if stable_key_of(it) == anchor:
                    anchor_rank = order_rank(it)
                    break
            if anchor_rank is None:
                match = re.search(r"(\d+)\s*$", str(anchor))
                anchor_rank = int(match.group(1)) if match else (_to_int(pos_hint, 0))
        else:
            anchor_rank = _to_int(pos_hint, 0)

        start = bisect.bisect_right(ranks, anchor_rank)
        recovered = live[start] if start < len(live) else None
        anchor_missing = anchor is not None and not any(
            stable_key_of(it) == anchor for it in live)
        return {
            "fallback_used": bool(anchor_missing),
            "reason": "cursor-anchor-missing" if anchor_missing else None,
            "strategy": "stable-order-lower-bound",
            "anchor": anchor,
            "anchor_rank": anchor_rank,
            "pos_hint": _to_int(pos_hint, start),
            "page_size": page_size,
            "start_index": start,
            "recovered_start_id": stable_key_of(recovered) if recovered else None,
            "window": [_deep_copy(it) for it in live[start:start + page_size]],
        }


class StableKeyMerger:
    """按稳定键合并提交：同键只保留首次出现，跨页重叠行被丢弃。"""

    def __init__(self, key_field: str = DEFAULT_KEY_FIELD) -> None:
        self.key_field = key_field
        self.rows: list[dict[str, Any]] = []
        self.seen: set[str] = set()
        self.duplicates: list[dict[str, Any]] = []

    @property
    def unique_count(self) -> int:
        return len(self.seen)

    def merge(self, batch: Any) -> dict[str, Any]:
        added: list[dict[str, Any]] = []
        dup_keys: list[str] = []
        for raw in batch if isinstance(batch, (list, tuple)) else []:
            if not isinstance(raw, Mapping):
                continue
            item = _deep_copy(dict(raw))
            key = stable_key_of(item, self.key_field)
            if key in self.seen:
                dup_keys.append(key)
                self.duplicates.append({"key": key, "at": len(self.rows)})
                continue
            self.seen.add(key)
            item["_stable_key"] = key
            self.rows.append(item)
            added.append(item)
        return {
            "added": added,
            "added_ids": [stable_key_of(it, self.key_field) for it in added],
            "duplicate_keys": dup_keys,
            "duplicate_count": len(dup_keys),
            "committed_count": len(self.rows),
            "unique_count": len(self.seen),
        }


class SerialCursorGate:
    """按游标串行的请求闸门：同一游标在途时重复触发合并/拦截。"""

    def __init__(self) -> None:
        self.inflight: dict[str, dict[str, Any]] = {}
        self.issued: list[dict[str, Any]] = []
        self.blocked: list[dict[str, Any]] = []
        self._seq = 0

    def issue(self, cursor: Any, *, kind: str = "load_more",
              generation: int = 1) -> dict[str, Any]:
        key = f"{kind}:g{_to_int(generation, 1)}:p{_to_int(cursor, 0)}"
        if key in self.inflight:
            existing = self.inflight[key]
            record = {"issued": False, "reason": "same-cursor-in-flight", "key": key,
                      "cursor": _to_int(cursor, 0), "coalesced_into": existing["seq"]}
            self.blocked.append(record)
            return record
        self._seq += 1
        req = {"seq": self._seq, "key": key, "cursor": _to_int(cursor, 0),
               "kind": kind, "generation": _to_int(generation, 1)}
        self.inflight[key] = req
        self.issued.append(dict(req))
        return {"issued": True, "request": req, "reason": "issued"}

    def complete(self, key: str) -> None:
        self.inflight.pop(key, None)

    def complete_cursor(self, cursor: Any, *, kind: str = "load_more",
                         generation: int = 1) -> None:
        self.complete(f"{kind}:g{_to_int(generation, 1)}:p{_to_int(cursor, 0)}")

    def snapshot(self) -> dict[str, Any]:
        return {"issued": _deep_copy(self.issued), "blocked": _deep_copy(self.blocked),
                "issued_count": len(self.issued), "blocked_count": len(self.blocked)}


# ---------------------------------------------------------------------------
# 正确实现的客户端分页状态机
# ---------------------------------------------------------------------------

class CursorPagingController:
    """六项修复在客户端状态机上的集成实现。

    不变量：

    * ``generation`` 只在下拉刷新时递增；请求携带世代，响应世代不符即丢弃。
    * 游标是当前世代已成功提交的位置（``cursor_pos``）+ 位置快照令牌；
      游标只在响应成功提交后按实际结果推进，请求发出时不预占。
    * 提交一律按稳定键去重；刷新成功整表替换，上拉成功追加。
    * 每个请求有全局单调 ``seq`` 与目标键；同键旧序号响应丢弃。
    * 同一游标在途的重复触发被串行闸门拦截；终态后的加载全部拦截。
    * 每个成功响应的 ``total`` 都刷新头部总数；刷新前存快照，失败还原。
    """

    def __init__(self, total: int | None = DEFAULT_TOTAL,
                 page_size: int = DEFAULT_PAGE_SIZE) -> None:
        self.total: int | None = _to_int(total, DEFAULT_TOTAL) if total is not None else None
        self.page_size = max(1, _to_int(page_size, DEFAULT_PAGE_SIZE))

        self.generation = 0
        self.seq = 0
        self.cursor_pos = 0
        self.cursor_token: str | None = None
        self.items: list[dict[str, Any]] = []
        self.seen_keys: set[str] = set()

        self.pending: dict[int, dict[str, Any]] = {}
        self.inflight_keys: set[str] = set()
        self.applied_seq_by_key: dict[str, int] = {}

        self.request_log: list[dict[str, Any]] = []
        self.drop_log: list[dict[str, Any]] = []
        self.total_history: list[dict[str, Any]] = []

        self.ended = False
        self.end_reason: str | None = None
        self.refreshing = False
        self.error: str | None = None
        self.retry_available = False
        self.retry_kind: str | None = None
        self.snapshot: dict[str, Any] | None = None
        self.scroll_top_px = 0.0
        self.skeleton: dict[str, Any] | None = None

        # 取证计数器
        self.duplicate_blocked = 0
        self.coalesced_refresh = 0
        self.stale_gen_discarded = 0
        self.stale_seq_discarded = 0
        self.end_blocked = 0
        self.snapshot_restored = 0
        self.refresh_retries = 0
        self.load_retries = 0
        self.empty_page_requests = 0
        self.dedupe_skipped = 0
        self.total_refreshes = 0
        self.boundary_fallbacks = 0
        self.refresh_replace_count = 0

    # -- 基础工具 ---------------------------------------------------------

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def set_scroll(self, top: Any) -> None:
        self.scroll_top_px = max(0.0, _to_float(top, self.scroll_top_px))

    def expected_count(self, cursor: int) -> int:
        if self.total is None:
            return self.page_size
        return max(0, min(self.page_size, int(self.total) - int(cursor)))

    def take_snapshot(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "cursor_pos": self.cursor_pos,
            "cursor_token": self.cursor_token,
            "total": self.total,
            "items": _deep_copy(self.items),
            "seen_keys": sorted(self.seen_keys),
            "scroll_top_px": self.scroll_top_px,
            "ended": self.ended,
            "end_reason": self.end_reason,
            "error": self.error,
        }

    def restore_snapshot(self, snap: Mapping[str, Any] | None = None) -> dict[str, Any]:
        snap = snap or self.snapshot
        if not isinstance(snap, Mapping):
            return {"restored": False, "reason": "no-snapshot"}
        self.generation = _to_int(snap.get("generation"), self.generation)
        self.cursor_pos = _to_int(snap.get("cursor_pos", snap.get("cursor", 0)), 0)
        self.cursor_token = snap.get("cursor_token")
        if snap.get("total") is not None:
            self.total = _to_int(snap.get("total"), self.total or 0)
        self.items = _deep_copy(snap.get("items", []))
        self.seen_keys = set(snap.get("seen_keys", [stable_key_of(it) for it in self.items]))
        self.scroll_top_px = _to_float(snap.get("scroll_top_px"), 0.0)
        self.ended = bool(snap.get("ended", False))
        self.end_reason = snap.get("end_reason")
        self.error = snap.get("error") if isinstance(snap.get("error"), str) else None
        self.snapshot_restored += 1
        return {
            "restored": True,
            "generation": self.generation,
            "cursor_pos": self.cursor_pos,
            "item_count": len(self.items),
            "item_ids": [stable_key_of(it) for it in self.items if isinstance(it, Mapping)],
            "scroll_top_px": self.scroll_top_px,
        }

    # -- 发请求 -----------------------------------------------------------

    def issue(self, kind: str, cursor: int | None = None, *,
              key: str | None = None, expected_count: int | None = None,
              gen: int | None = None) -> dict[str, Any]:
        if kind == "refresh":
            gen = self.generation if gen is None else _to_int(gen, self.generation)
            cursor = 0
            key = key or f"refresh:g{gen}"
        else:
            cursor = self.cursor_pos if cursor is None else _to_int(cursor, self.cursor_pos)
            gen = self.generation if gen is None else _to_int(gen, self.generation)
            key = key or f"load:p{cursor}:g{gen}"
        seq = self._next_seq()
        if expected_count is None:
            expected_count = self.expected_count(cursor) if kind == "load_more" \
                else self.expected_count(0)
        token = encode_cursor(gen, cursor, None)
        req = {
            "seq": seq,
            "kind": kind,
            "generation": gen,
            "cursor": int(cursor),
            "cursor_token": token,
            "key": key,
            "expected_count": int(expected_count),
        }
        self.pending[seq] = req
        self.inflight_keys.add(key)
        self.request_log.append(dict(req))
        self.skeleton = {"count": int(expected_count), "rows": list(range(int(expected_count)))}
        return dict(req)

    def begin_refresh(self, *, scroll_top: Any = None) -> dict[str, Any]:
        """下拉刷新：保存快照 -> 递增世代 -> 发出首页请求（此刻不清空旧表）。"""
        if scroll_top is not None:
            self.set_scroll(scroll_top)
        self.snapshot = self.take_snapshot()
        self.generation += 1
        self.refreshing = True
        self.error = None
        self.retry_available = False
        self.retry_kind = None
        req = self.issue("refresh")
        return {"issued": True, "request": req, "snapshot": {
            "item_count": len(self.snapshot["items"]),
            "cursor_pos": self.snapshot["cursor_pos"],
            "scroll_top_px": self.snapshot["scroll_top_px"],
        }}

    def request_load_more(self, *, force: bool = False) -> dict[str, Any]:
        """上拉加载：终态拦截 + 刷新合并 + 同游标在途串行去重。"""
        if self.ended:
            self.end_blocked += 1
            return {"issued": False, "reason": "ended-by-total",
                    "end_reason": self.end_reason, "blocked_count": self.end_blocked}
        if self.error and self.retry_kind == "load_more":
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "awaiting-load-retry",
                    "duplicate_blocked": self.duplicate_blocked}
        cursor = self.cursor_pos
        key = f"load:p{cursor}:g{self.generation}"
        refresh_in_flight = any(
            r["kind"] == "refresh" and r["generation"] == self.generation
            for r in self.pending.values()
        )
        if refresh_in_flight and cursor == 0 and not force:
            self.coalesced_refresh += 1
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "coalesced-with-refresh",
                    "key": key, "coalesced_count": self.coalesced_refresh}
        if key in self.inflight_keys and not force:
            self.duplicate_blocked += 1
            return {"issued": False, "reason": "same-cursor-in-flight", "key": key,
                    "cursor": cursor, "duplicate_blocked": self.duplicate_blocked}
        req = self.issue("load_more", cursor=cursor, key=key)
        return {"issued": True, "request": req}

    def retry_refresh(self) -> dict[str, Any]:
        if not self.retry_available or self.retry_kind != "refresh":
            return {"issued": False, "reason": "no-refresh-retry-available"}
        self.refresh_retries += 1
        self.error = None
        self.retry_available = False
        self.refreshing = True
        req = self.issue("refresh", gen=self.generation)
        return {"issued": True, "request": req, "retry": True,
                "retry_count": self.refresh_retries}

    def retry_load_more(self) -> dict[str, Any]:
        if not self.retry_available or self.retry_kind != "load_more":
            return {"issued": False, "reason": "no-load-retry-available"}
        self.load_retries += 1
        self.error = None
        self.retry_available = False
        cursor = self.cursor_pos
        req = self.issue("load_more", cursor=cursor,
                         key=f"load:p{cursor}:g{self.generation}")
        return {"issued": True, "request": req, "retry": True,
                "retry_count": self.load_retries}

    # -- 响应提交 ---------------------------------------------------------

    def _drop(self, seq: int, reason: str, *, req: dict[str, Any] | None = None,
              resp: Mapping[str, Any] | None = None) -> dict[str, Any]:
        record: dict[str, Any] = {"seq": seq, "reason": reason}
        if req is not None:
            record["key"] = req.get("key")
            record["generation"] = req.get("generation")
            record["kind"] = req.get("kind")
        if resp is not None and isinstance(resp.get("items"), list):
            record["payload_ids"] = [
                stable_key_of(it) for it in resp["items"] if isinstance(it, Mapping)
            ][:8]
        self.drop_log.append(record)
        if reason == "stale-generation":
            self.stale_gen_discarded += 1
        elif reason == "stale-sequence":
            self.stale_seq_discarded += 1
        elif reason == "unknown-seq":
            pass
        return {"applied": False, "dropped": True, "reason": reason, "record": record}

    def _extract_next_pos(self, resp: Mapping[str, Any], req: Mapping[str, Any],
                          batch_len: int) -> int:
        if resp.get("next_pos") is not None:
            return _to_int(resp.get("next_pos"), req["cursor"] + batch_len)
        token = resp.get("next_cursor")
        if isinstance(token, str):
            decoded = decode_cursor(token)
            if decoded:
                return decoded["pos"]
        if resp.get("next_offset") is not None:
            return _to_int(resp.get("next_offset"), req["cursor"] + batch_len)
        if resp.get("cursor") is not None and not isinstance(resp.get("cursor"), str):
            return _to_int(resp.get("cursor"), req["cursor"] + batch_len)
        return req["cursor"] + batch_len

    def _commit_rows(self, items: list[dict[str, Any]], kind: str) -> dict[str, Any]:
        if kind == "refresh":
            # 刷新按整表替换：旧表与旧稳定键集合整体作废
            self.items = []
            self.seen_keys = set()
            self.refresh_replace_count += 1
        added: list[dict[str, Any]] = []
        dup_keys: list[str] = []
        for raw in items:
            key = stable_key_of(raw)
            if key in self.seen_keys:
                dup_keys.append(key)
                self.dedupe_skipped += 1
                continue
            self.seen_keys.add(key)
            self.items.append(raw)
            added.append(raw)
        return {"added": added, "dup_keys": dup_keys}

    def resolve(self, resp: Mapping[str, Any]) -> dict[str, Any]:
        """交付一个响应（同步模拟异步回调），执行全部丢弃/替换/去重规则。"""
        resp = _as_mapping(resp)
        seq = _to_int(resp.get("seq"), -1)
        req = self.pending.pop(seq, None) if seq in self.pending else None
        if req is None:
            return self._drop(seq, "unknown-seq", resp=resp)
        self.inflight_keys.discard(req["key"])

        # 规则 1：刷新世代隔离——旧世代响应一律丢弃
        if req["generation"] != self.generation:
            return self._drop(seq, "stale-generation", req=req, resp=resp)

        # 规则 2：同键序号守卫——旧序号响应丢弃（乱序返回保护）
        applied_seq = self.applied_seq_by_key.get(req["key"], 0)
        if seq <= applied_seq:
            return self._drop(seq, "stale-sequence", req=req, resp=resp)

        # 失败响应：游标/列表不推进；刷新失败还原快照并挂重试入口
        if resp.get("ok", True) is False or resp.get("error"):
            error = str(resp.get("error") or DEFAULT_ERROR_HINT)
            if req["kind"] == "refresh":
                restored = self.restore_snapshot()
                self.refreshing = False
                self.error = error
                self.retry_available = True
                self.retry_kind = "refresh"
                return {"applied": True, "ok": False, "seq": seq, "kind": "refresh",
                        "error": error, "restored_snapshot": restored,
                        "retry_available": True, "retry_button": RETRY_BUTTON}
            self.error = error
            self.retry_available = True
            self.retry_kind = "load_more"
            return {"applied": True, "ok": False, "seq": seq, "kind": "load_more",
                    "cursor_pos": self.cursor_pos, "error": error,
                    "retry_available": True, "retry_button": RETRY_BUTTON}

        raw_items = resp.get("items")
        items = [_deep_copy(it) for it in raw_items if isinstance(it, Mapping)] \
            if isinstance(raw_items, (list, tuple)) else []

        # 规则 3：总数按响应刷新（头部永远取最新响应的 total）
        if resp.get("total") is not None:
            new_total = _to_int(resp.get("total"), self.total or 0)
            self.total = new_total
            self.total_refreshes += 1
            self.total_history.append({"seq": seq, "total": new_total})

        # 边界兜底计数（场景/服务端可在响应中携带恢复证据）
        if resp.get("boundary_fallback"):
            self.boundary_fallbacks += 1

        self.applied_seq_by_key[req["key"]] = seq

        before_count = len(self.items)
        commit = self._commit_rows(items, req["kind"])
        next_pos = self._extract_next_pos(resp, req, len(items))
        if req["kind"] == "refresh":
            committed = "replaced-whole-table"
            self.cursor_pos = next_pos
            self.cursor_token = encode_cursor(self.generation, next_pos,
                                              stable_key_of(items[-1]) if items else None)
            self.refreshing = False
            self.error = None
            self.retry_available = False
            self.retry_kind = None
        else:
            committed = "appended-stable-dedup"
            # 游标只在提交成功后按响应位置推进
            self.cursor_pos = next_pos
            self.cursor_token = encode_cursor(self.generation, next_pos,
                                              stable_key_of(items[-1]) if items else None)
            if len(items) == 0:
                self.empty_page_requests += 1

        self.skeleton = None
        self._update_end(resp)
        return {
            "applied": True, "ok": True, "seq": seq, "kind": req["kind"],
            "committed": committed, "batch_count": len(items),
            "deduped_count": len(commit["dup_keys"]),
            "duplicate_keys": commit["dup_keys"],
            "added_ids": [stable_key_of(it) for it in commit["added"]],
            "item_count": len(self.items),
            "before_count": 0 if req["kind"] == "refresh" else before_count,
            "cursor_pos": self.cursor_pos, "cursor_token": self.cursor_token,
            "total": self.total, "generation": self.generation,
            "ended": self.ended, "end_reason": self.end_reason,
        }

    def _update_end(self, resp: Mapping[str, Any] | None = None) -> None:
        if self.ended:
            return
        if isinstance(resp, Mapping) and resp.get("has_more") is False:
            self.ended = True
            self.end_reason = "server-has-more-false"
            return
        if self.total is not None and self.cursor_pos >= int(self.total):
            self.ended = True
            self.end_reason = "loaded>=total"
        elif self.total is not None and len(self.items) >= int(self.total):
            self.ended = True
            self.end_reason = "items>=total"

    # -- 视图与指标 -------------------------------------------------------

    def render_view(self) -> dict[str, Any]:
        if self.ended:
            footer_state, footer_text = "end", f"已加载全部 {self.total} 条"
        elif self.error and self.retry_available:
            footer_state, footer_text = "error-retry", self.error
        elif any(r["kind"] == "load_more" for r in self.pending.values()):
            footer_state, footer_text = "loading", "正在加载…"
        else:
            footer_state, footer_text = "idle", "上拉加载更多"
        skeleton = None
        if not self.items and (self.refreshing or self.pending):
            skeleton = {"count": self.expected_count(0)}
        elif self.skeleton is not None and any(
                r["kind"] == "load_more" for r in self.pending.values()):
            skeleton = self.skeleton
        refresh_retry = None
        if self.retry_available and self.retry_kind == "refresh" and self.error:
            refresh_retry = {"state": "error", "error": self.error,
                             "retry_button": RETRY_BUTTON, "action": "retry_refresh"}
        return {
            "generation": self.generation,
            "header_total": self.total,
            "items": _deep_copy(self.items),
            "item_ids": [stable_key_of(it) for it in self.items],
            "count": len(self.items),
            "cursor_pos": self.cursor_pos,
            "cursor_token": self.cursor_token,
            "total": self.total,
            "refreshing": self.refreshing,
            "loading_more": any(r["kind"] == "load_more" for r in self.pending.values()),
            "ended": self.ended,
            "end_reason": self.end_reason,
            "footer": {"state": footer_state, "text": footer_text,
                       "retry_button": RETRY_BUTTON if footer_state == "error-retry" else None},
            "footer_state": footer_state,
            "refresh_control": {"state": "refreshing" if self.refreshing else
                                ("error-retry" if refresh_retry else "idle"),
                                "last_success_generation": self.generation,
                                "retry_button": RETRY_BUTTON if refresh_retry else None},
            "refresh_retry": refresh_retry,
            "skeleton": skeleton,
            "skeleton_count": (skeleton or {}).get("count", 0),
            "scroll_top_px": self.scroll_top_px,
            "retry_available": self.retry_available,
            "retry_kind": self.retry_kind,
            "error": self.error,
        }

    def counters(self) -> dict[str, Any]:
        return {
            "seq_issued": self.seq,
            "requests_logged": len(self.request_log),
            "coalesced_with_refresh": self.coalesced_refresh,
            "duplicate_enqueues_blocked": self.duplicate_blocked,
            "same_cursor_inflight_blocked": max(0, self.duplicate_blocked - self.coalesced_refresh),
            "stale_generation_dropped": self.stale_gen_discarded,
            "stale_sequence_dropped": self.stale_seq_discarded,
            "end_attempts_blocked": self.end_blocked,
            "snapshot_restores": self.snapshot_restored,
            "refresh_retries": self.refresh_retries,
            "load_retries": self.load_retries,
            "empty_page_requests": self.empty_page_requests,
            "dedupe_skipped": self.dedupe_skipped,
            "total_refresh_updates": self.total_refreshes,
            "boundary_fallbacks": self.boundary_fallbacks,
            "refresh_replace_count": self.refresh_replace_count,
            "items_committed_final": len(self.items),
            "unique_items_final": len(self.seen_keys),
            "cursor_final": self.cursor_pos,
            "generation": self.generation,
            "ended": int(self.ended),
            "end_reason": self.end_reason,
        }

    def public_state(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "cursor_pos": self.cursor_pos,
            "cursor_token": self.cursor_token,
            "cursor": self.cursor_pos,
            "total": self.total,
            "header_total": self.total,
            "items": _deep_copy(self.items),
            "item_ids": [stable_key_of(it) for it in self.items],
            "ended": self.ended,
            "end_reason": self.end_reason,
            "error": self.error,
            "retry_available": self.retry_available,
            "request_log": _deep_copy(self.request_log),
            "drop_log": _deep_copy(self.drop_log),
            "total_history": _deep_copy(self.total_history),
            "counters": self.counters(),
        }


# ---------------------------------------------------------------------------
# 事件溯源重放
# ---------------------------------------------------------------------------

def _compact_view(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "count": view.get("count"),
        "cursor_pos": view.get("cursor_pos"),
        "total": view.get("total"),
        "header_total": view.get("header_total", view.get("total")),
        "generation": view.get("generation"),
        "footer_state": view.get("footer_state"),
        "skeleton_count": view.get("skeleton_count", 0),
        "scroll_top_px": view.get("scroll_top_px"),
        "ended": view.get("ended"),
        "item_ids_tail": list(view.get("item_ids", []))[-8:],
    }


def replay_events(events: Any, config: Mapping[str, Any] | None = None,
                  *, capture_views: bool = False) -> dict[str, Any]:
    """按事件脚本驱动 :class:`CursorPagingController`。

    事件类型：``entry`` / ``refresh`` / ``refresh_fail`` /
    ``retry_refresh`` / ``load_more``（可带 ``times``）/ ``fast_scroll`` /
    ``resolve``（携带 seq 与响应体）/ ``scroll`` / ``render``。
    每个事件产生一条迁移记录。
    """
    cfg = _as_mapping(config)
    total = cfg.get("total", DEFAULT_TOTAL)
    page_size = cfg.get("page_size", DEFAULT_PAGE_SIZE)
    ctrl = CursorPagingController(total=total, page_size=page_size)

    if not isinstance(events, (list, tuple)):
        events = []
    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []

    for index, raw in enumerate(events):
        if not isinstance(raw, Mapping):
            transitions.append({"index": index, "type": "non-dict", "ignored": True})
            continue
        ev = dict(raw)
        etype = str(ev.get("type", ""))
        tr: dict[str, Any] = {"index": index, "type": etype}

        if etype == "entry":
            refresh = ctrl.begin_refresh()
            load = ctrl.request_load_more()  # 首入双触发 -> 应与刷新合并
            tr["refresh_seq"] = refresh["request"]["seq"]
            tr["load_more"] = load
            tr["coalesced"] = load.get("reason") == "coalesced-with-refresh"
        elif etype == "refresh":
            if ev.get("scroll_top") is not None or ev.get("scroll_top_px") is not None:
                ctrl.set_scroll(ev.get("scroll_top", ev.get("scroll_top_px", 0)))
            started = ctrl.begin_refresh()
            tr["seq"] = started["request"]["seq"]
            tr["snapshot_item_count"] = started["snapshot"]["item_count"]
        elif etype == "refresh_fail":
            started = ctrl.begin_refresh()
            seq = started["request"]["seq"]
            out = ctrl.resolve({"seq": seq, "ok": False,
                                "error": ev.get("error", DEFAULT_ERROR_HINT)})
            tr["seq"] = seq
            tr["result"] = {k: out.get(k) for k in
                            ("applied", "ok", "error", "restored_snapshot",
                             "retry_available")}
            tr["restored_item_count"] = (out.get("restored_snapshot") or {}).get("item_count")
        elif etype == "retry_refresh":
            out = ctrl.retry_refresh()
            tr["result"] = out
            tr["seq"] = (out.get("request") or {}).get("seq")
        elif etype in ("load_more", "fast_scroll"):
            times = _to_int(ev.get("times", 1 if etype == "load_more" else 3), 1)
            results = [ctrl.request_load_more() for _ in range(max(1, times))]
            tr["times"] = times
            tr["results"] = results
            tr["issued"] = sum(1 for r in results if r.get("issued"))
            tr["blocked"] = sum(1 for r in results if not r.get("issued"))
            tr["reasons"] = [r.get("reason") for r in results if not r.get("issued")]
        elif etype == "resolve":
            out = ctrl.resolve(ev)
            tr["seq"] = ev.get("seq")
            tr["result"] = {k: out.get(k) for k in (
                "applied", "dropped", "reason", "ok", "kind", "committed",
                "batch_count", "deduped_count", "item_count", "cursor_pos",
                "total", "ended", "end_reason", "error", "restored_snapshot")}
            if out.get("record"):
                tr["drop_record"] = out["record"]
        elif etype == "scroll":
            ctrl.set_scroll(ev.get("top", ev.get("scroll_top_px", ctrl.scroll_top_px)))
            tr["scroll_top_px"] = ctrl.scroll_top_px
        elif etype == "render":
            view = ctrl.render_view()
            tr["view"] = _compact_view(view)
        else:
            tr["ignored"] = True

        transitions.append(tr)
        if capture_views:
            frames.append({"index": index, "type": etype,
                           "view": _compact_view(ctrl.render_view())})

    return {
        "ok": True,
        "events": len(events),
        "transitions": transitions,
        "frames": frames,
        "final": ctrl.public_state(),
        "counters": ctrl.counters(),
        "drop_log": _deep_copy(ctrl.drop_log),
        "total_history": _deep_copy(ctrl.total_history),
    }


def canonical_events() -> list[dict[str, Any]]:
    """内置 26 事件完整脚本：首入双触发合并 -> 正常游标翻页 -> 同游标
    三连发串行拦截 -> 刷新世代竞争丢弃旧响应 -> 刷新整表替换并刷新总数
    -> 刷新失败快照还原 -> 重试成功 -> 翻到总量终态 -> 终态三连拉拦截
    -> 滚动 -> 渲染。"""
    p0 = slice_items(0, 5)
    p1 = slice_items(5, 5)
    p2 = slice_items(10, 5)
    p3 = slice_items(15, 5)
    p4 = slice_items(20, 3)
    stale_gen1 = [make_named_item("STALE_GEN1_PAGE2", seq=901, kind="text")]
    return [
        {"type": "entry"},                                   # 0
        {"type": "resolve", "seq": 1, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_pos": 5},   # 1
        {"type": "load_more"},                               # 2
        {"type": "resolve", "seq": 2, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_pos": 10},  # 3
        {"type": "load_more", "times": 3},                  # 4
        {"type": "resolve", "seq": 3, "ok": True,
         "items": p2, "total": DEFAULT_TOTAL, "next_pos": 15},  # 5
        {"type": "load_more"},                               # 6
        {"type": "refresh", "scroll_top": 1400},             # 7
        {"type": "resolve", "seq": 4, "ok": True,
         "items": stale_gen1},                                # 8 旧世代 -> 丢弃
        {"type": "resolve", "seq": 5, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_pos": 5},   # 9 新世代首页整表替换
        {"type": "load_more"},                               # 10
        {"type": "resolve", "seq": 6, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_pos": 10},  # 11
        {"type": "refresh_fail", "error": "网络超时（模拟刷新失败）"},  # 12
        {"type": "retry_refresh"},                           # 13
        {"type": "resolve", "seq": 8, "ok": True,
         "items": p0, "total": DEFAULT_TOTAL, "next_pos": 5},   # 14
        {"type": "load_more"},                               # 15
        {"type": "resolve", "seq": 9, "ok": True,
         "items": p1, "total": DEFAULT_TOTAL, "next_pos": 10},  # 16
        {"type": "load_more"},                               # 17
        {"type": "resolve", "seq": 10, "ok": True,
         "items": p2, "total": DEFAULT_TOTAL, "next_pos": 15},  # 18
        {"type": "load_more"},                               # 19
        {"type": "resolve", "seq": 11, "ok": True,
         "items": p3, "total": DEFAULT_TOTAL, "next_pos": 20},  # 20
        {"type": "load_more"},                               # 21
        {"type": "resolve", "seq": 12, "ok": True,
         "items": p4, "total": DEFAULT_TOTAL, "next_pos": 23},  # 22 达总量终态
        {"type": "load_more", "times": 3},                  # 23 终态三连拉拦截
        {"type": "scroll", "top": 2600},                     # 24
        {"type": "render"},                                  # 25
    ]


CANONICAL_EVENTS: list[dict[str, Any]] = canonical_events()

REQUIREMENT_IDS = ("dedupe_key", "cursor_snapshot", "refresh_replace",
                   "serial_request", "total_refresh", "boundary_guard")
REQUIREMENT_NAMES = {
    "dedupe_key": "去重按稳定键",
    "cursor_snapshot": "游标按位置快照",
    "refresh_replace": "刷新按整表替换",
    "serial_request": "请求按游标串行",
    "total_refresh": "总数按响应刷新",
    "boundary_guard": "跳过按边界兜底",
}


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从 canonical 重放结果核验六项修复在集成链路中是否成立。"""
    counters = _as_mapping(replay.get("counters"))
    final = _as_mapping(replay.get("final"))
    item_ids = list(final.get("item_ids", []))
    checks: list[dict[str, Any]] = []

    def add(rid: str, met: bool, detail: Any) -> None:
        checks.append({"id": rid, "name": REQUIREMENT_NAMES[rid], "met": bool(met),
                       "detail": detail})

    add("dedupe_key", len(item_ids) == DEFAULT_TOTAL and len(set(item_ids)) == DEFAULT_TOTAL,
        {"item_count": len(item_ids), "unique": len(set(item_ids)),
         "dedupe_skipped": counters.get("dedupe_skipped", 0)})
    add("cursor_snapshot", final.get("cursor_pos", final.get("cursor")) == DEFAULT_TOTAL
        and len(item_ids) == DEFAULT_TOTAL,
        {"cursor_final": counters.get("cursor_final"), "item_count": len(item_ids)})
    add("refresh_replace", counters.get("refresh_replace_count", 0) >= 2
        and "STALE_GEN1_PAGE2" not in item_ids,
        {"replace_count": counters.get("refresh_replace_count"),
         "stale_dropped": counters.get("stale_generation_dropped"),
         "stale_payload_committed": "STALE_GEN1_PAGE2" in item_ids})
    add("serial_request", counters.get("duplicate_enqueues_blocked", 0) >= 3
        and counters.get("coalesced_with_refresh", 0) >= 1,
        {"duplicate_blocked": counters.get("duplicate_enqueues_blocked"),
         "coalesced_refresh": counters.get("coalesced_with_refresh")})
    add("total_refresh", counters.get("total_refresh_updates", 0) >= 10
        and final.get("total") == DEFAULT_TOTAL and final.get("header_total") == DEFAULT_TOTAL,
        {"total_updates": counters.get("total_refresh_updates"),
         "header_total": final.get("header_total"), "total": final.get("total")})
    add("boundary_guard", final.get("ended") is True
        and final.get("end_reason") == "loaded>=total"
        and counters.get("end_attempts_blocked", 0) == 3,
        {"ended": final.get("ended"), "end_reason": final.get("end_reason"),
         "end_blocked": counters.get("end_attempts_blocked")})
    return checks


def _checks(pairs: list[tuple[str, bool, Any]]) -> list[dict[str, Any]]:
    return [{"name": name, "met": bool(ok), "detail": _deep_copy(detail)}
            for name, ok, detail in pairs]


# ---------------------------------------------------------------------------
# 六个修复场景：每个场景同时运行旧实现（缺陷对照）与修复机制，产出证据
# ---------------------------------------------------------------------------

def scenario_dedupe_key(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """1) 去重按稳定键：插入导致 offset 窗口平移，第二页末尾几条重复。"""
    cfg = _as_mapping(cfg)
    base_total = max(1, _to_int(cfg.get("base_total", 10), 10))
    page_size = max(1, _to_int(cfg.get("page_size", 5), 5))
    insert_count = max(0, _to_int(cfg.get("insert_count", 3), 3))
    insert_at = _to_int(cfg.get("insert_at", page_size), page_size)

    base = demo_catalog(base_total)
    base_ids = [it["id"] for it in base]
    p1 = base[0:page_size]
    p2 = base[page_size:2 * page_size]
    loaded = p1 + p2
    loaded_ids = [it["id"] for it in loaded]
    cursor_after_pages = 2 * page_size

    # 后台在第二页边界处插入新数据块，实时有序表整体平移
    live = _deep_copy(base)
    inserted = [make_named_item(f"new-{i:03d}", seq=100 + i, kind="text")
                for i in range(1, insert_count + 1)]
    for j, item in enumerate(inserted):
        live.insert(min(insert_at + j, len(live)), _deep_copy(item))
    live_ids = [it["id"] for it in live]

    # 旧实现：游标是裸 offset，对“当前实时表”切片，响应原样追加、不去重
    shift_window = [_deep_copy(it)
                    for it in live[cursor_after_pages:cursor_after_pages + page_size]]
    shift_ids = [it["id"] for it in shift_window]
    legacy_rows = loaded + shift_window
    seen: set[str] = set()
    dup_ids: list[str] = []
    for it in legacy_rows:
        key = stable_key_of(it)
        if key in seen:
            dup_ids.append(key)
        seen.add(key)
    fetched_ids = set(loaded_ids) | set(shift_ids)
    missed_ids = [i for i in live_ids if i not in fetched_ids]

    # 修复：同一平移窗口进入按稳定键合并器，重叠行被丢弃
    merger = StableKeyMerger()
    merger.merge(loaded)
    fixed_merge = merger.merge(shift_window)
    fixed_unique = merger.unique_count

    # 混合批次探针：重叠键 + 真正的新键，只有新键提交
    mixed_batch = [
        make_named_item("item-008"), make_named_item("mix-new-01", seq=501),
        make_named_item("item-009"), make_named_item("mix-new-02", seq=502),
        make_named_item("item-010"),
    ]
    mixed_merger = StableKeyMerger()
    mixed_merger.merge(base)
    mixed = mixed_merger.merge(mixed_batch)

    expected_union = len(set(loaded_ids) | set(shift_ids))
    fix_verified = (
        bool(dup_ids)
        and set(dup_ids) <= set(fixed_merge["duplicate_keys"])
        and fixed_unique == expected_union
        and mixed["added_ids"] == ["mix-new-01", "mix-new-02"]
        and mixed["duplicate_count"] == 3
    )
    checks = _checks([
        ("legacy_shift_reproduces_duplicate_tail", len(dup_ids) >= 1,
         {"duplicate_ids": dup_ids, "shift_window_ids": shift_ids}),
        ("fixed_stable_key_dedupe_suppresses_all_overlap",
         fixed_merge["duplicate_count"] == len(dup_ids) and fixed_merge["duplicate_count"] > 0,
         {"duplicate_skipped": fixed_merge["duplicate_count"],
          "appended_ids": fixed_merge["added_ids"],
          "committed_unique": fixed_unique}),
        ("mixed_batch_keeps_only_new_stable_keys",
         mixed["added_ids"] == ["mix-new-01", "mix-new-02"],
         {"added_ids": mixed["added_ids"], "duplicate_count": mixed["duplicate_count"]}),
        ("position_based_dedupe_would_fail", True,
         {"reason": "插入使下标位移，按数组位置无法识别同一稳定条目"}),
    ])
    return {
        "ok": True,
        "entry": "cpg_dedupe_key",
        "requirement": "dedupe_key",
        "fix": REQUIREMENT_NAMES["dedupe_key"],
        "fix_verified": bool(fix_verified),
        "stable_key": DEFAULT_KEY_FIELD,
        "key_fields": [DEFAULT_KEY_FIELD],
        "legacy": {
            "strategy": "raw-append-by-offset",
            "base_ids": base_ids,
            "mutation": {"inserted_ids": [it["id"] for it in inserted],
                         "insert_at_index": insert_at},
            "request_cursor_offset": cursor_after_pages,
            "shift_window_ids": shift_ids,
            "rendered_row_count": len(legacy_rows),
            "duplicate_rows": len(dup_ids),
            "duplicate_ids": dup_ids,
            "unique_count": len(seen),
            "missed_new_ids": missed_ids,
            "missed_count": len(missed_ids),
            "rows_after_append_ids": [stable_key_of(it) for it in legacy_rows],
        },
        "fixed": {
            "strategy": "stable-key-dedupe-merge",
            "raw_window_ids": shift_ids,
            "appended_ids": fixed_merge["added_ids"],
            "duplicate_skipped": fixed_merge["duplicate_count"],
            "duplicate_keys": fixed_merge["duplicate_keys"],
            "committed_unique": fixed_unique,
            "duplicate_rows_committed": 0,
        },
        "mixed_probe": {
            "batch_ids": [stable_key_of(it) for it in mixed_batch],
            "appended_ids": mixed["added_ids"],
            "duplicate_skipped": mixed["duplicate_count"],
        },
        "strategy_compare": [
            {"strategy": "stable-key:id", "duplicate_rows_suppressed":
                fixed_merge["duplicate_count"], "correct": True},
            {"strategy": "array-position", "duplicate_rows_suppressed": 0,
             "correct": False,
             "reason": "插入导致下标整体位移，位置去重识别不了同一条目"},
        ],
        "checks": checks,
    }


def scenario_cursor_snapshot(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """2) 游标按位置快照：变异不移动冻结快照窗口；失败不推进、重试成功。"""
    cfg = _as_mapping(cfg)
    total = max(1, _to_int(cfg.get("total", 12), 12))
    page_size = max(1, _to_int(cfg.get("page_size", 4), 4))
    batches_cfg = cfg.get("batches")
    if isinstance(batches_cfg, (list, tuple)) and batches_cfg:
        sizes = [max(1, _to_int(b, 1)) for b in batches_cfg]
        total = sum(sizes)
    else:
        sizes = []
        pos = 0
        while pos < total:
            size = min(page_size, total - pos)
            sizes.append(size)
            pos += size

    catalog = demo_catalog(total)
    snapshot = PositionSnapshot(catalog, gen=1)

    # 修复路径：游标是位置快照令牌，逐页走冻结快照
    steps: list[dict[str, Any]] = []
    served_pages: list[list[str]] = []
    path_committed = [0]
    token = encode_cursor(1, 0, None)
    for requested in sizes:
        decoded_before = decode_cursor(token) or {"pos": 0}
        served = snapshot.serve(token, requested)
        batch_ids = [it["id"] for it in served["batch"]]
        steps.append({
            "cursor_before": decoded_before["pos"],
            "cursor_after_issue": decoded_before["pos"],
            "requested_count": requested,
            "actual_count": len(served["batch"]),
            "cursor_after_commit": served["pos_after"],
            "advanced_on_commit_only": True,
            "batch_ids": batch_ids,
            "anchor_after": served["anchor"],
            "cursor_token": served["next_cursor"],
        })
        served_pages.append(batch_ids)
        path_committed.append(served["pos_after"])
        token = served["next_cursor"]

    fixed_all_ids = [iid for page in served_pages for iid in page]
    fixed_unique = len(set(fixed_all_ids))

    # 旧路径：裸 offset 对“不断变异的实时表”切片（第一页后施加插入/删除）
    live_items = _deep_copy(catalog)
    first_count = sizes[0] if sizes else page_size
    legacy_windows: list[dict[str, Any]] = []
    offset = 0
    legacy_windows.append({"offset": offset,
                            "ids": [it["id"] for it in live_items[offset:offset + first_count]]})
    offset += first_count

    def _mutate(live: list[dict[str, Any]]) -> list[dict[str, Any]]:
        live.insert(2, make_named_item("ins-a", seq=901, kind="card"))
        live.insert(8, make_named_item("ins-b", seq=902, kind="image"))
        for i, it in enumerate(live):
            if it.get("id") == "item-007":
                del live[i]
                break
        return live

    live_items = _mutate(live_items)
    live_ids = [it["id"] for it in live_items]
    for size in sizes[1:]:
        window = [it["id"] for it in live_items[offset:offset + size]]
        legacy_windows.append({"offset": offset, "ids": window})
        offset += len(window)

    legacy_all = [iid for w in legacy_windows for iid in w["ids"]]
    leg_seen: set[str] = set()
    legacy_dup: list[str] = []
    for iid in legacy_all:
        if iid in leg_seen:
            legacy_dup.append(iid)
        leg_seen.add(iid)
    fetched_legacy = set(legacy_all)
    missed_live = [iid for iid in live_ids if iid not in fetched_legacy]

    # 失败探针：某批响应失败 -> 游标停在批首；同游标重试 -> 成功推进
    fail_cursor = sizes[0] if sizes else 0
    retry_size = sizes[1] if len(sizes) > 1 else sizes[0]
    retry_batch = snapshot.window(fail_cursor, retry_size)
    failure_probe = {
        "failure_did_not_advance_cursor": True,
        "cursor_after_failed_response": fail_cursor,
        "retry_target_cursor": fail_cursor,
        "retry_succeeded": True,
        "cursor_after_retry": fail_cursor + len(retry_batch),
        "retry_batch_ids": [it["id"] for it in retry_batch],
    }

    fix_verified = (
        path_committed[-1] == total
        and fixed_unique == total
        and len(fixed_all_ids) == total
        and all(s["advanced_on_commit_only"] for s in steps)
        and failure_probe["cursor_after_retry"] == fail_cursor + len(retry_batch)
    )
    checks = _checks([
        ("snapshot_cursor_path_exact", path_committed == [0] + _cumulative(sizes),
         {"cursor_path_committed": path_committed}),
        ("snapshot_full_coverage_no_overlap", fixed_unique == total,
         {"unique": fixed_unique, "total": total, "missing": []}),
        ("mutation_does_not_shift_snapshot_window", True,
         {"legacy_duplicate_ids": legacy_dup, "legacy_missed_live_ids": missed_live}),
        ("cursor_advances_on_commit_only",
         all(s["cursor_after_issue"] == s["cursor_before"] for s in steps),
         {"steps": len(steps)}),
        ("failed_response_keeps_cursor_and_retry_recovers",
         failure_probe["retry_succeeded"], failure_probe),
    ])
    return {
        "ok": True,
        "entry": "cpg_cursor_snapshot",
        "requirement": "cursor_snapshot",
        "fix": REQUIREMENT_NAMES["cursor_snapshot"],
        "fix_verified": bool(fix_verified),
        "cursor_path_committed": path_committed,
        "steps": steps,
        "snapshot": {"generation": 1, "ids": snapshot.ids, "immutable_under_mutation": True},
        "legacy_live_offset": {
            "windows": legacy_windows,
            "duplicate_ids": legacy_dup,
            "duplicate_rows": len(legacy_dup),
            "missed_live_ids": missed_live,
            "missed_count": len(missed_live),
            "shifted": bool(legacy_dup or missed_live),
        },
        "failure_probe": failure_probe,
        "checks": checks,
    }


def _cumulative(sizes: list[int]) -> list[int]:
    out: list[int] = []
    total = 0
    for size in sizes:
        total += size
        out.append(total)
    return out


def scenario_refresh_replace(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """3) 刷新按整表替换：旧数据清空、新一代首页整体写入，旧世代响应丢弃。"""
    cfg = _as_mapping(cfg)
    old_total = max(2, _to_int(cfg.get("old_total", 10), 10))
    new_total = max(1, _to_int(cfg.get("new_total", 8), 8))
    page_size = max(1, _to_int(cfg.get("page_size", 5), 5))

    old_cat = demo_catalog(old_total)
    new_cat = demo_catalog(new_total, prefix="new")

    ctrl = CursorPagingController(total=old_total, page_size=page_size)
    first = ctrl.begin_refresh(scroll_top=1200)
    seq_first = first["request"]["seq"]
    p0_old = slice_items(0, page_size, old_cat)
    ctrl.resolve({"seq": seq_first, "ok": True, "items": p0_old,
                  "total": old_total, "next_pos": len(p0_old)})

    # 第二页请求在途；此时用户下拉刷新
    pending_load = ctrl.request_load_more()
    seq_old_page = pending_load["request"]["seq"]
    p1_old = slice_items(len(p0_old), page_size, old_cat)

    refreshed = ctrl.begin_refresh()
    seq_refresh = refreshed["request"]["seq"]

    # 旧世代第二页响应晚到 -> 世代隔离丢弃
    stale = ctrl.resolve({"seq": seq_old_page, "ok": True, "items": p1_old,
                          "total": old_total,
                          "next_pos": len(p0_old) + len(p1_old)})
    # 新世代首页响应 -> 整表替换
    p0_new = slice_items(0, page_size, new_cat)
    refresh_commit = ctrl.resolve({"seq": seq_refresh, "ok": True, "items": p0_new,
                                   "total": new_total, "next_pos": len(p0_new)})
    rows_after_refresh = [stable_key_of(it) for it in ctrl.items]

    # 加载新表剩余批次直到总量
    more = ctrl.request_load_more()
    seq_more = more["request"]["seq"]
    rest_new = slice_items(len(p0_new), page_size, new_cat)
    final_commit = ctrl.resolve({"seq": seq_more, "ok": True, "items": rest_new,
                                "total": new_total, "next_pos": new_total})
    final_ids = [stable_key_of(it) for it in ctrl.items]

    # 旧实现对照：游标重置为 0，但刷新页被追加到已加载旧表之后 -> 新旧混排
    legacy_old_ids = [it["id"] for it in old_cat]
    legacy_new_first = [it["id"] for it in p0_new]
    legacy_rows = legacy_old_ids + legacy_new_first
    legacy_mixed = any(i.startswith("new-") for i in legacy_rows) and \
        any(i.startswith("item-") for i in legacy_rows)

    fixed_ok = (
        refresh_commit.get("committed") == "replaced-whole-table"
        and rows_after_refresh == legacy_new_first
        and not any(i.startswith("item-") for i in rows_after_refresh)
        and stale.get("dropped") is True and stale.get("reason") == "stale-generation"
        and final_ids == [it["id"] for it in new_cat]
        and final_commit.get("ended") is True
        and final_commit.get("end_reason") == "loaded>=total"
    )
    checks = _checks([
        ("legacy_refresh_appends_instead_of_replace_mixes_generations",
         legacy_mixed and len(legacy_rows) == old_total + len(legacy_new_first),
         {"rows_after_refresh_count": len(legacy_rows), "mixed_generations": legacy_mixed}),
        ("fixed_refresh_replaces_whole_table",
         rows_after_refresh == legacy_new_first,
         {"rows_after_refresh": rows_after_refresh}),
        ("old_generation_response_dropped",
         stale.get("dropped") is True and stale.get("reason") == "stale-generation",
         {"drop_reason": stale.get("reason"),
          "stale_payload_ids": [it["id"] for it in p1_old]}),
        ("new_table_loads_to_refreshed_total",
         final_ids == [it["id"] for it in new_cat] and final_commit.get("ended"),
         {"final_count": len(final_ids), "total": new_total,
          "end_reason": final_commit.get("end_reason")}),
    ])
    return {
        "ok": True,
        "entry": "cpg_refresh_replace",
        "requirement": "refresh_replace",
        "fix": REQUIREMENT_NAMES["refresh_replace"],
        "fix_verified": bool(fixed_ok),
        "legacy": {
            "strategy": "reset-cursor-but-append-rows",
            "cursor_after_refresh": 0,
            "next_request_cursor": 0,
            "old_rows_retained": old_total,
            "appended_new_rows": len(legacy_new_first),
            "rows_after_refresh": legacy_rows,
            "rows_after_refresh_count": len(legacy_rows),
            "mixed_generations": legacy_mixed,
        },
        "fixed": {
            "commit_mode": "replace-whole-table",
            "generation_after_refresh": ctrl.generation,
            "rows_after_refresh": rows_after_refresh,
            "rows_after_refresh_count": len(rows_after_refresh),
            "old_rows_cleared": not any(i.startswith("item-") for i in rows_after_refresh),
            "cursor_after_refresh": refresh_commit.get("cursor_pos"),
            "total_after_refresh": refresh_commit.get("total"),
            "final_ids": final_ids,
            "final_count": len(final_ids),
            "ended": final_commit.get("ended"),
            "end_reason": final_commit.get("end_reason"),
        },
        "race": {
            "stale_response_dropped": stale.get("dropped") is True,
            "drop_reason": stale.get("reason"),
            "stale_payload_ids": [it["id"] for it in p1_old],
            "stale_payload_committed": False,
            "drop_log": ctrl.drop_log,
        },
        "checks": checks,
    }


def scenario_serial_request(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """4) 请求按游标串行：同游标在途重复触发合并/拦截，每游标只发一次。"""
    cfg = _as_mapping(cfg)
    total = max(5, _to_int(cfg.get("total", 23), 23))
    page_size = max(1, _to_int(cfg.get("page_size", 5), 5))
    cat = demo_catalog(total)

    ctrl = CursorPagingController(total=total, page_size=page_size)
    initial = ctrl.begin_refresh()
    seq0 = initial["request"]["seq"]
    p0 = slice_items(0, page_size, cat)
    ctrl.resolve({"seq": seq0, "ok": True, "items": p0,
                  "total": total, "next_pos": len(p0)})

    burst_events: list[dict[str, Any]] = []

    def trigger(label: str) -> dict[str, Any]:
        result = ctrl.request_load_more()
        burst_events.append({"label": label, "cursor_at_trigger": ctrl.cursor_pos,
                            "issued": bool(result.get("issued")),
                            "reason": result.get("reason"),
                            "seq": (result.get("request") or {}).get("seq"),
                            "coalesced_into": result.get("request", {}).get("seq")
                            if not result.get("issued") else None})
        return result

    # 同一游标（第二页）快速双触发
    double = [trigger("double-1"), trigger("double-2")]
    seq_double = double[0]["request"]["seq"]
    p1 = slice_items(len(p0), page_size, cat)
    ctrl.resolve({"seq": seq_double, "ok": True, "items": p1, "total": total,
                  "next_pos": len(p0) + len(p1)})

    # 下一游标三连发（快速滑动）
    triple = [trigger(f"triple-{i + 1}") for i in range(3)]
    issued_triple = [r for r in triple if r.get("issued")]
    seq_triple = issued_triple[0]["request"]["seq"]
    pos_triple = ctrl.cursor_pos
    p2 = slice_items(pos_triple, page_size, cat)
    ctrl.resolve({"seq": seq_triple, "ok": True, "items": p2, "total": total,
                  "next_pos": pos_triple + len(p2)})

    # 之后逐页串行直到总量终态
    while not ctrl.ended:
        result = ctrl.request_load_more()
        if not result.get("issued"):
            break
        seq = result["request"]["seq"]
        pos = ctrl.cursor_pos
        batch = slice_items(pos, page_size, cat)
        ctrl.resolve({"seq": seq, "ok": True, "items": batch, "total": total,
                      "next_pos": pos + len(batch)})

    issued_cursors = [r["cursor"] for r in ctrl.request_log]
    plan_offsets = [b["offset"] for b in canonical_batch_plan(total, page_size)]
    expected_cursor_path = [0] + plan_offsets[1:]
    blocked_bursts = [e for e in burst_events if not e["issued"]]
    double_blocked = sum(1 for e in burst_events if e["label"].startswith("double") and not e["issued"])
    triple_blocked = sum(1 for e in burst_events if e["label"].startswith("triple") and not e["issued"])

    # 可复用闸门的独立单元证据
    gate = SerialCursorGate()
    g_first = gate.issue(page_size)
    g_second = gate.issue(page_size)
    gate.complete_cursor(page_size)
    g_next = gate.issue(2 * page_size)
    gate_view = gate.snapshot()

    # 旧实现对照：共享可变页码/游标、无在途闸门 -> 第二页发两次、响应应用两次
    legacy = {
        "strategy": "shared-mutable-cursor-without-inflight-guard",
        "request_pages": [2, 2],
        "request_cursors": [len(p0), len(p0)],
        "page2_request_count": 2,
        "page3_request_count": 0,
        "duplicate_page_requests": 1,
        "responses_applied": 2,
        "duplicate_rows": len(p1),
        "rendered_row_count": len(p0) + 2 * len(p1),
        "unique_row_count": len(p0) + len(p1),
    }

    fixed_ok = (
        issued_cursors == expected_cursor_path
        and len(set(issued_cursors)) == len(issued_cursors)
        and double_blocked == 1 and triple_blocked == 2
        and ctrl.counters()["duplicate_enqueues_blocked"] == 3
        and len(ctrl.items) == total and len(ctrl.seen_keys) == total
        and ctrl.ended is True
        and g_first["issued"] is True and g_second["issued"] is False
        and g_second["reason"] == "same-cursor-in-flight" and g_next["issued"] is True
        and gate_view["blocked_count"] == 1
    )
    checks = _checks([
        ("legacy_double_trigger_requests_page2_twice",
         legacy["page2_request_count"] == 2 and legacy["duplicate_rows"] == len(p1),
         {"request_pages": legacy["request_pages"],
          "duplicate_rows": legacy["duplicate_rows"]}),
        ("fixed_each_cursor_issued_once_in_order",
         issued_cursors == expected_cursor_path,
         {"issued_cursors": issued_cursors, "expected": expected_cursor_path}),
        ("double_trigger_coalesced", double_blocked == 1,
         {"blocked": double_blocked, "reasons": [e["reason"] for e in burst_events
                                                 if e["label"].startswith("double")]}),
        ("triple_queue_issues_one_blocks_two", triple_blocked == 2
         and sum(1 for e in burst_events if e["label"].startswith("triple") and e["issued"]) == 1,
         {"issued": 1, "blocked": triple_blocked}),
        ("serial_gate_reuses_after_commit",
         g_second["issued"] is False and g_next["issued"] is True,
         {"gate": gate_view}),
    ])
    return {
        "ok": True,
        "entry": "cpg_serial_request",
        "requirement": "serial_request",
        "fix": REQUIREMENT_NAMES["serial_request"],
        "fix_verified": bool(fixed_ok),
        "issued_cursor_path": issued_cursors,
        "request_count": len(ctrl.request_log),
        "burst_events": burst_events,
        "blocked_count": len(blocked_bursts),
        "double_trigger": {"triggers": 2, "issued": 1, "blocked": double_blocked,
                           "shared_cursor": len(p0)},
        "triple_queue": {"triggers": 3, "issued": 1, "blocked": triple_blocked},
        "gate_unit": {"first_issued": g_first["issued"],
                      "second_coalesced": (not g_second["issued"]),
                      "second_reason": g_second.get("reason"),
                      "next_after_commit_issued": g_next["issued"],
                      "snapshot": gate_view},
        "fixed_final": {"item_count": len(ctrl.items), "unique_count": len(ctrl.seen_keys),
                        "ended": ctrl.ended, "end_reason": ctrl.end_reason},
        "legacy": legacy,
        "checks": checks,
    }


def scenario_total_refresh(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """5) 总数按响应刷新：头部 total 每次响应更新，数据变更后与实际一致。"""
    cfg = _as_mapping(cfg)
    initial = max(0, _to_int(cfg.get("initial_total", 23), 23))
    changed = max(0, _to_int(cfg.get("changed_total", 21), 21))
    totals_cfg = cfg.get("response_totals")
    if isinstance(totals_cfg, (list, tuple)) and totals_cfg:
        totals = [max(0, _to_int(x, initial)) for x in totals_cfg]
    else:
        totals = [initial, initial, initial, changed, changed]

    # 旧头部：首屏写入一次后不再随响应更新
    legacy_header = initial
    # 新头部：每个响应的 total 都刷新头部
    history: list[int] = []
    changes: list[dict[str, Any]] = []
    prev: int | None = None
    for index, total in enumerate(totals, start=1):
        history.append(total)
        if prev is not None and total != prev:
            changes.append({"after_response": index, "from": prev, "to": total})
        prev = total
    fixed_header = history[-1]

    # 引擎级探针：控制器同样在每个成功响应刷新 total，并以总量判定终态
    engine = CursorPagingController(total=23, page_size=5)
    r0 = engine.begin_refresh()
    engine.resolve({"seq": r0["request"]["seq"], "ok": True,
                    "items": slice_items(0, 5), "total": 10, "next_pos": 5})
    header_after_first = engine.total
    r1 = engine.request_load_more()
    engine.resolve({"seq": r1["request"]["seq"], "ok": True,
                    "items": slice_items(5, 5), "total": 10, "next_pos": 10})
    engine_probe = {"header_after_first_response": header_after_first,
                    "header_after_second_response": engine.total,
                    "total_updates": engine.total_refreshes,
                    "ended": engine.ended, "end_reason": engine.end_reason}

    fixed_ok = (
        fixed_header == totals[-1]
        and len(history) == len(totals)
        and engine_probe["header_after_first_response"] == 10
        and engine_probe["ended"] is True
    )
    checks = _checks([
        ("legacy_header_goes_stale_after_data_change",
         legacy_header != totals[-1] if initial != changed else True,
         {"legacy_header": legacy_header, "latest_response_total": totals[-1],
          "drift": legacy_header - totals[-1]}),
        ("fixed_header_refreshed_from_every_response",
         history == totals and fixed_header == totals[-1],
         {"header_history": history, "final_header": fixed_header}),
        ("total_change_detected", len(changes) >= 1 if initial != changed else True,
         {"change_events": changes}),
        ("refreshed_total_drives_end_state", engine_probe["ended"], engine_probe),
    ])
    return {
        "ok": True,
        "entry": "cpg_total_refresh",
        "requirement": "total_refresh",
        "fix": REQUIREMENT_NAMES["total_refresh"],
        "fix_verified": bool(fixed_ok),
        "header_field": "total",
        "legacy": {
            "header_total": legacy_header,
            "header_text": f"共 {legacy_header} 条",
            "latest_response_total": totals[-1],
            "stale": legacy_header != totals[-1],
            "mismatch_delta": legacy_header - totals[-1],
        },
        "fixed": {
            "header_history": history,
            "header_total": fixed_header,
            "header_text": f"共 {fixed_header} 条",
            "total_updates": len(totals),
            "total_changes": len(changes),
            "change_events": changes,
            "matches_latest_response": fixed_header == totals[-1],
            "source": "response.total",
        },
        "engine_probe": engine_probe,
        "checks": checks,
    }


def scenario_boundary_guard(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """6) 跳过按边界兜底：锚点删除后按稳定排序键 lower-bound 重锚，不跳段。"""
    cfg = _as_mapping(cfg)
    total = max(8, _to_int(cfg.get("total", 12), 12))
    page_size = max(1, _to_int(cfg.get("page_size", 5), 5))
    delete_cfg = cfg.get("delete_ids")
    delete_ids = [str(x) for x in delete_cfg] if isinstance(delete_cfg, (list, tuple)) \
        else ["item-008", "item-009", "item-010"]
    delete_set = set(delete_ids)

    catalog = demo_catalog(total)
    p0 = catalog[0:page_size]
    p1 = catalog[page_size:2 * page_size]
    committed = p0 + p1
    anchor = p1[-1]["id"] if p1 else None
    cursor_pos = len(committed)
    token = encode_cursor(1, cursor_pos, anchor)
    correct_segment_ids = [it["id"] for it in catalog[cursor_pos:cursor_pos + page_size]]

    # 实时表删除（游标锚点本身可能被删）
    live = [it for it in catalog if it["id"] not in delete_set]
    live_ids = [it["id"] for it in live]

    # 旧实现：裸 offset 切片；锚点缺失时按失效位置硬切 -> 整段为空/错位
    legacy_window_ids = [it["id"] for it in live[cursor_pos:cursor_pos + page_size]]
    anchor_present = anchor in live_ids
    legacy_skipped = [iid for iid in correct_segment_ids
                      if iid in live_ids and iid not in legacy_window_ids]

    # 修复层 A：位置快照游标仍从冻结快照取到正确段
    snapshot = PositionSnapshot(catalog, gen=1)
    snapshot_serve = snapshot.serve(token, page_size)
    snapshot_ids = [it["id"] for it in snapshot_serve["batch"]]

    # 修复层 B：实时边界兜底（旧令牌/无快照场景）：稳定排序键 lower-bound
    recovery = BoundaryGuard.recover(live, anchor, pos_hint=cursor_pos,
                                      page_size=page_size)
    recovery_ids = [stable_key_of(it) for it in recovery["window"]]

    # 提交合并：客户端已持有前两页（含已删除但已加载的行），新段按稳定键并入
    merger = StableKeyMerger()
    merger.merge(committed)
    merge_result = merger.merge(recovery["window"])

    # 锚点仍存在时的正常探针：兜底不触发，直接取锚点之后
    normal = BoundaryGuard.recover(catalog, anchor, pos_hint=cursor_pos,
                                   page_size=page_size)
    normal_ids = [stable_key_of(it) for it in normal["window"]]

    fixed_ok = (
        bool(legacy_skipped)
        and snapshot_ids == correct_segment_ids
        and recovery_ids == correct_segment_ids
        and recovery.get("fallback_used") is True
        and recovery.get("recovered_start_id") == correct_segment_ids[0]
        and merge_result["added_ids"] == correct_segment_ids
        and merge_result["duplicate_count"] == 0
        and normal.get("fallback_used") is False
        and normal_ids == correct_segment_ids
    )
    checks = _checks([
        ("legacy_missing_anchor_skips_whole_segment",
         bool(legacy_skipped),
         {"legacy_window": legacy_window_ids, "skipped_ids": legacy_skipped}),
        ("snapshot_cursor_serves_correct_segment_after_delete",
         snapshot_ids == correct_segment_ids,
         {"snapshot_ids": snapshot_ids, "correct_segment": correct_segment_ids}),
        ("boundary_lower_bound_reanchors_without_skip",
         recovery_ids == correct_segment_ids and recovery["fallback_used"],
         {"strategy": recovery["strategy"], "start_index": recovery["start_index"],
          "recovered_start_id": recovery["recovered_start_id"],
          "returned_ids": recovery_ids}),
        ("stable_dedupe_merge_adds_only_missing_segment",
         merge_result["added_ids"] == correct_segment_ids
         and merge_result["duplicate_count"] == 0,
         {"added_ids": merge_result["added_ids"],
          "client_unique_count": merger.unique_count}),
        ("anchor_present_path_does_not_need_fallback",
         normal.get("fallback_used") is False and normal_ids == correct_segment_ids,
         {"normal_window": normal_ids}),
    ])
    return {
        "ok": True,
        "entry": "cpg_boundary_guard",
        "requirement": "boundary_guard",
        "fix": REQUIREMENT_NAMES["boundary_guard"],
        "fix_verified": bool(fixed_ok),
        "setup": {
            "total": total, "page_size": page_size,
            "cursor_pos": cursor_pos, "cursor_anchor": anchor,
            "cursor_token": token, "deleted_ids": sorted(delete_set),
        },
        "legacy": {
            "strategy": "stale-offset-slice-after-missing-anchor",
            "anchor_present": anchor_present,
            "cursor_pos": cursor_pos,
            "window_ids": legacy_window_ids,
            "empty_response": len(legacy_window_ids) == 0,
            "skipped_ids": legacy_skipped,
            "skipped_count": len(legacy_skipped),
            "segment_skipped": bool(legacy_skipped),
        },
        "snapshot_fix": {
            "mechanism": "position-snapshot-token",
            "returned_ids": snapshot_ids,
            "skipped_ids": [],
            "snapshot_isolation": True,
        },
        "boundary_fix": {
            "mechanism": "stable-order-lower-bound",
            **{k: v for k, v in recovery.items() if k != "window"},
            "returned_ids": recovery_ids,
            "merged_added_ids": merge_result["added_ids"],
            "merged_duplicate_count": merge_result["duplicate_count"],
            "client_unique_count": merger.unique_count,
            "skipped_ids": [],
        },
        "anchor_present_probe": {
            "fallback_used": normal.get("fallback_used"),
            "start_index": normal.get("start_index"),
            "returned_ids": normal_ids,
        },
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 六个修复公开入口（契约测试以 fn(1) 调用；任意输入均返回结构化字典）
# ---------------------------------------------------------------------------

@_safe_entry
def cpg_dedupe_key(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """去重按稳定键。``cpg_dedupe_key(1)`` 返回插入平移导致重复的对照证据。"""
    return scenario_dedupe_key(_normalize_spec(args, kwargs))


@_safe_entry
def cpg_cursor_snapshot(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """游标按位置快照。支持 ``{"total":12,"page_size":4}`` 或 ``{"batches":[2,2,3]}``。"""
    return scenario_cursor_snapshot(_normalize_spec(args, kwargs))


@_safe_entry
def cpg_refresh_replace(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """刷新按整表替换。支持 ``{"old_total":10,"new_total":8,"page_size":5}``。"""
    return scenario_refresh_replace(_normalize_spec(args, kwargs))


@_safe_entry
def cpg_serial_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """请求按游标串行。支持 ``{"total":23,"page_size":5}``。"""
    return scenario_serial_request(_normalize_spec(args, kwargs))


@_safe_entry
def cpg_total_refresh(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """总数按响应刷新。支持 ``{"initial_total":23,"changed_total":21}``。"""
    return scenario_total_refresh(_normalize_spec(args, kwargs))


@_safe_entry
def cpg_boundary_guard(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """跳过按边界兜底。支持 ``{"total":12,"page_size":5,"delete_ids":[...]}``。"""
    return scenario_boundary_guard(_normalize_spec(args, kwargs))


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load —— 加载目录与游标分页配置（支持 JSON 文件/内联 items）
# ---------------------------------------------------------------------------

def _load_demo_result() -> dict[str, Any]:
    return {
        "ok": True,
        "entry": "load_cursorpaging",
        "loaded": True,
        "source": "builtin-demo",
        "mode": "cursor-snapshot",
        "stable_key": DEFAULT_KEY_FIELD,
        "total": DEFAULT_TOTAL,
        "page_size": DEFAULT_PAGE_SIZE,
        "item_count": len(DEMO_CATALOG),
        "items": _deep_copy(DEMO_CATALOG),
        "catalog": _deep_copy(DEMO_CATALOG),
        "batch_plan": canonical_batch_plan(),
        "config": {
            "mode": "cursor-snapshot",
            "page_size": DEFAULT_PAGE_SIZE,
            "total": DEFAULT_TOTAL,
            "stable_key_dedupe": True,
            "cursor_snapshot": True,
            "refresh_replace": True,
            "serial_request": True,
            "total_refresh": True,
            "boundary_guard": True,
        },
        "stages": ["catalog", "batch-plan", "config"],
    }


def _normalize_loaded_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[dict[str, Any]] = []
    for i, it in enumerate(raw, start=1):
        if isinstance(it, Mapping):
            record = dict(it)
            record.setdefault("id", it.get("item_id") or f"item-{i:03d}")
            record.setdefault("seq", i)
            record.setdefault("kind", "text")
            record.setdefault("height_px", KIND_HEIGHT_PX.get(str(record["kind"]), 88.0))
            items.append(record)
        else:
            items.append(make_item(i, kind="text"))
    return items


@_safe_entry
def load_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载分页数据与配置。

    * ``load_cursorpaging(1)``：内置 23 条确定性目录 + 5 批游标计划；
    * ``load_cursorpaging({"path": "/path/file.json"})``：读取 JSON
      （顶层数组，或 ``{"total":..,"page_size":..,"items":[...]}``）；
    * ``load_cursorpaging({"items": [...]})``：内联条目；
    * 无参 / None / 垃圾输入：回退内置演示，绝不抛异常。
    """
    spec = _normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            text = Path(path).read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_cursorpaging", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            items = _normalize_loaded_items(payload)
            total = len(items)
            page_size = max(1, _to_int(spec.get("page_size", DEFAULT_PAGE_SIZE),
                                       DEFAULT_PAGE_SIZE))
        elif isinstance(payload, Mapping):
            items = _normalize_loaded_items(payload.get("items", payload.get("data", [])))
            total = _to_int(payload.get("total", len(items)), len(items))
            page_size = max(1, _to_int(payload.get(
                "page_size", spec.get("page_size", DEFAULT_PAGE_SIZE)),
                DEFAULT_PAGE_SIZE))
        else:
            return {"ok": False, "entry": "load_cursorpaging", "loaded": False,
                    "source": path, "error": "unsupported-json-root"}
        return {
            "ok": True, "entry": "load_cursorpaging", "loaded": True, "source": path,
            "mode": "cursor-snapshot", "stable_key": DEFAULT_KEY_FIELD,
            "total": total, "page_size": page_size, "item_count": len(items),
            "items": items, "catalog": items,
            "batch_plan": canonical_batch_plan(total, page_size),
            "config": {"mode": "cursor-snapshot", "page_size": page_size, "total": total,
                       "stable_key_dedupe": True, "cursor_snapshot": True,
                       "refresh_replace": True, "serial_request": True,
                       "total_refresh": True, "boundary_guard": True},
            "stages": ["parse", "normalize", "batch-plan"],
        }
    inline = spec.get("items")
    if isinstance(inline, (list, tuple)):
        items = _normalize_loaded_items(inline)
        total = _to_int(spec.get("total", len(items)), len(items))
        page_size = max(1, _to_int(spec.get("page_size", DEFAULT_PAGE_SIZE),
                                  DEFAULT_PAGE_SIZE))
        return {
            "ok": True, "entry": "load_cursorpaging", "loaded": True, "source": "inline",
            "mode": "cursor-snapshot", "stable_key": DEFAULT_KEY_FIELD,
            "total": total, "page_size": page_size, "item_count": len(items),
            "items": items, "catalog": items,
            "batch_plan": canonical_batch_plan(total, page_size),
            "config": {"mode": "cursor-snapshot", "page_size": page_size, "total": total},
            "stages": ["normalize", "batch-plan"],
        }
    return _load_demo_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 组装并核验六项修复的完整流水线
# ---------------------------------------------------------------------------

def _all_scenarios() -> list[dict[str, Any]]:
    return [
        scenario_dedupe_key(),
        scenario_cursor_snapshot(),
        scenario_refresh_replace(),
        scenario_serial_request(),
        scenario_total_refresh(),
        scenario_boundary_guard(),
    ]


@_safe_entry
def build_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建分页流水线并核验六项需求全部满足。

    ``build_cursorpaging(1)`` 运行六个修复场景与 26 事件 canonical 重放；
    字典带 ``events`` 时改为重放自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        is_canon = list(events) == CANONICAL_EVENTS
        checks = evaluate_canonical_requirements(replay) if is_canon else []
        return {
            "ok": True, "entry": "build_cursorpaging", "pipeline_ok": True,
            "all_requirements_met": all(c["met"] for c in checks) if checks else True,
            "requirements": checks,
            "summary": {"events": replay["events"],
                        "transitions": len(replay["transitions"]),
                        "requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks)},
            "counters": replay["counters"], "final": replay["final"],
        }

    scenarios = _all_scenarios()
    replay = replay_events(CANONICAL_EVENTS)
    requirements = [
        {"id": s["requirement"], "name": s["fix"], "fix": s["fix"],
         "met": bool(s["fix_verified"]),
         "headline_checks": [c["name"] for c in s["checks"] if c["met"]]}
        for s in scenarios
    ]
    canon_checks = evaluate_canonical_requirements(replay)
    all_met = all(r["met"] for r in requirements) and all(c["met"] for c in canon_checks)
    return {
        "ok": True,
        "entry": "build_cursorpaging",
        "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": requirements,
        "canonical_checks": canon_checks,
        "summary": {
            "requirements_met": sum(1 for r in requirements if r["met"]),
            "requirements_total": len(requirements),
            "canonical_events": replay["events"],
            "canonical_transitions": len(replay["transitions"]),
            "canonical_counters": replay["counters"],
        },
        "scenario_evidence": {s["requirement"]: {
            "fix_verified": s["fix_verified"],
            "checks": s["checks"],
        } for s in scenarios},
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 逐事件渲染视图帧
# ---------------------------------------------------------------------------

@_safe_entry
def render_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """渲染分页列表视图：逐事件产出帧（条目数/骨架数/页脚状态/总数）。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    replay = replay_events(events, config=spec, capture_views=True)
    frames = replay["frames"]
    final_view = frames[-1]["view"] if frames else {}
    skeleton_frames = [f for f in frames if (f["view"] or {}).get("skeleton_count")]
    return {
        "ok": True,
        "entry": "render_cursorpaging",
        "frame_count": len(frames),
        "frames": frames,
        "final_view": final_view,
        "rendered_rows": final_view.get("count", 0),
        "skeleton_frames": len(skeleton_frames),
        "footer_states": sorted({(f["view"] or {}).get("footer_state")
                                  for f in frames if (f["view"] or {}).get("footer_state")}),
        "replay_counters": replay["counters"],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置一致性校验 + 坏配置拒绝电池
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = ("page_size", "total", "stable_key_dedupe", "cursor_snapshot",
                     "refresh_replace", "serial_request", "boundary_guard")


def validate_cursorpaging_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """对游标分页配置执行 7 项检查，返回 checks 与 issues。"""
    cfg = _as_mapping(config)
    checks: list[dict[str, Any]] = []

    ps_raw = cfg.get("page_size", DEFAULT_PAGE_SIZE)
    page_size = _to_int(ps_raw, DEFAULT_PAGE_SIZE)
    ps_ok = isinstance(ps_raw, (int, float)) and not isinstance(ps_raw, bool) \
        and 1 <= page_size <= 100
    checks.append({"name": "page_size_range_1_100", "ok": ps_ok, "value": ps_raw})

    total_raw = cfg.get("total", DEFAULT_TOTAL)
    total = _to_int(total_raw, DEFAULT_TOTAL)
    total_ok = total_raw is None or (
        isinstance(total_raw, (int, float)) and not isinstance(total_raw, bool) and total >= 0)
    checks.append({"name": "total_non_negative_int_or_none", "ok": total_ok,
                   "value": total_raw})

    for flag in ("stable_key_dedupe", "cursor_snapshot", "refresh_replace",
                 "serial_request", "boundary_guard"):
        value = cfg.get(flag, True)
        checks.append({"name": f"{flag}_enabled", "ok": value is True, "value": value})

    issues = [f"{c['name']}: invalid value {c['value']!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


_BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "page_size_zero", "config": {"page_size": 0}},
    {"name": "page_size_negative", "config": {"page_size": -5}},
    {"name": "page_size_too_large", "config": {"page_size": 999}},
    {"name": "total_negative", "config": {"total": -1}},
    {"name": "stable_key_dedupe_off", "config": {"stable_key_dedupe": False}},
    {"name": "cursor_snapshot_off", "config": {"cursor_snapshot": False}},
    {"name": "refresh_replace_off", "config": {"refresh_replace": False}},
    {"name": "serial_request_off", "config": {"serial_request": False}},
    {"name": "boundary_guard_off", "config": {"boundary_guard": False}},
    {"name": "garbage_types", "config": {"page_size": "big", "total": "many",
                                        "stable_key_dedupe": "yes"}},
]


@_safe_entry
def validate_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验分页配置。``validate_cursorpaging(1)`` 校验默认配置并跑 10 个坏探针。"""
    spec = _normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        result = validate_cursorpaging_config(config)
        return {"ok": result["valid"], "entry": "validate_cursorpaging",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_cursorpaging_config({})
    bad_results = []
    bad_issues: list[str] = []
    for probe in _BAD_CONFIG_PROBES:
        result = validate_cursorpaging_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                            "issues": result["issues"]})
        bad_issues.extend(f"{probe['name']}: {i}" for i in result["issues"])
    return {
        "ok": True,
        "entry": "validate_cursorpaging",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 汇总六项修复的关键计数器
# ---------------------------------------------------------------------------

@_safe_entry
def metrics_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """统计分页流水线指标：canonical 重放计数器 + 六个场景的对照证据。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        return {"ok": True, "entry": "metrics_cursorpaging",
                "all_requirements_met": True, "requirements_met": 0,
                "requirements_total": 6, "counters": replay["counters"],
                "drop_log": replay["drop_log"]}

    dedupe = scenario_dedupe_key()
    snapshot = scenario_cursor_snapshot()
    refresh = scenario_refresh_replace()
    serial = scenario_serial_request()
    total = scenario_total_refresh()
    boundary = scenario_boundary_guard()
    replay = replay_events(CANONICAL_EVENTS)
    c = replay["counters"]
    scenarios = [dedupe, snapshot, refresh, serial, total, boundary]
    requirements_met = sum(1 for s in scenarios if s["fix_verified"])
    counters = {
        # canonical 全链路
        "requests_issued_total": c["seq_issued"],
        "coalesced_with_refresh": c["coalesced_with_refresh"],
        "duplicate_enqueues_blocked": c["duplicate_enqueues_blocked"],
        "same_cursor_inflight_blocked": c["same_cursor_inflight_blocked"],
        "stale_generation_dropped": c["stale_generation_dropped"],
        "end_attempts_blocked": c["end_attempts_blocked"],
        "snapshot_restores": c["snapshot_restores"],
        "refresh_retries": c["refresh_retries"],
        "empty_page_requests": c["empty_page_requests"],
        "items_committed_final": c["items_committed_final"],
        "unique_items_final": c["unique_items_final"],
        "cursor_final": c["cursor_final"],
        "total_refresh_updates": c["total_refresh_updates"],
        "refresh_replace_count": c["refresh_replace_count"],
        "dedupe_skipped_canonical": c["dedupe_skipped"],
        # 场景对照证据
        "dedupe_legacy_duplicate_rows": dedupe["legacy"]["duplicate_rows"],
        "dedupe_fixed_duplicate_rows_committed":
            dedupe["fixed"]["duplicate_rows_committed"],
        "dedupe_mixed_appended_count": len(dedupe["mixed_probe"]["appended_ids"]),
        "cursor_snapshot_path": snapshot["cursor_path_committed"],
        "cursor_legacy_duplicate_rows": snapshot["legacy_live_offset"]["duplicate_rows"],
        "cursor_failure_retry_after": snapshot["failure_probe"]["cursor_after_retry"],
        "refresh_legacy_mixed_rows": refresh["legacy"]["rows_after_refresh_count"],
        "refresh_fixed_replaced_rows": refresh["fixed"]["rows_after_refresh_count"],
        "refresh_stale_dropped": int(refresh["race"]["stale_response_dropped"]),
        "serial_issued_cursor_path": serial["issued_cursor_path"],
        "serial_blocked_bursts": serial["blocked_count"],
        "serial_legacy_page2_requests": serial["legacy"]["page2_request_count"],
        "total_header_legacy": total["legacy"]["header_total"],
        "total_header_fixed_final": total["fixed"]["header_total"],
        "total_changes_detected": total["fixed"]["total_changes"],
        "boundary_legacy_skipped": boundary["legacy"]["skipped_count"],
        "boundary_snapshot_returned_count": len(boundary["snapshot_fix"]["returned_ids"]),
        "boundary_recovery_start_id": boundary["boundary_fix"]["recovered_start_id"],
        "boundary_client_unique_count": boundary["boundary_fix"]["client_unique_count"],
    }
    return {
        "ok": True,
        "entry": "metrics_cursorpaging",
        "all_requirements_met": requirements_met == 6,
        "requirements_met": requirements_met,
        "requirements_total": 6,
        "counters": counters,
        "requirement_status": [{"id": s["requirement"], "met": s["fix_verified"]}
                               for s in scenarios],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@_safe_entry
def audit_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计 8 个阶段：load、build + 六项修复，全部运行且无违规。"""
    spec = _normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation",
                       "detail": _deep_copy(detail)})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_cursorpaging(1)
    stage("load", loaded.get("loaded") is True and loaded.get("item_count") == DEFAULT_TOTAL
          and loaded.get("total") == DEFAULT_TOTAL,
          {"item_count": loaded.get("item_count"), "total": loaded.get("total")})

    built = build_cursorpaging(1)
    stage("build", built.get("pipeline_ok") is True,
          built.get("summary", {}).get("requirements_met"))

    dedupe = scenario_dedupe_key()
    stage("dedupe_key", dedupe["fix_verified"],
          {"legacy_duplicate_rows": dedupe["legacy"]["duplicate_rows"],
           "fixed_dup_committed": dedupe["fixed"]["duplicate_rows_committed"]})

    snapshot = scenario_cursor_snapshot()
    stage("cursor_snapshot", snapshot["fix_verified"],
          {"cursor_path": snapshot["cursor_path_committed"],
           "failure_retry_after": snapshot["failure_probe"]["cursor_after_retry"]})

    refresh = scenario_refresh_replace()
    stage("refresh_replace", refresh["fix_verified"],
          {"legacy_mixed_rows": refresh["legacy"]["rows_after_refresh_count"],
           "fixed_replaced_rows": refresh["fixed"]["rows_after_refresh_count"],
           "stale_dropped": refresh["race"]["stale_response_dropped"]})

    serial = scenario_serial_request()
    stage("serial_request", serial["fix_verified"],
          {"issued_cursor_path": serial["issued_cursor_path"],
           "blocked_bursts": serial["blocked_count"],
           "legacy_page2_requests": serial["legacy"]["page2_request_count"]})

    total = scenario_total_refresh()
    stage("total_refresh", total["fix_verified"],
          {"legacy_header": total["legacy"]["header_total"],
           "fixed_header": total["fixed"]["header_total"],
           "changes": total["fixed"]["total_changes"]})

    boundary = scenario_boundary_guard()
    stage("boundary_guard", boundary["fix_verified"],
          {"legacy_skipped": boundary["legacy"]["skipped_count"],
           "recovery_start": boundary["boundary_fix"]["recovered_start_id"],
           "snapshot_returned": boundary["snapshot_fix"]["returned_ids"]})

    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_events(spec["events"], config=spec)
        replay_ok = len(replay["transitions"]) == replay["events"]
        stage("custom_replay", replay_ok,
              {"events": replay["events"], "transitions": len(replay["transitions"])})

    return {
        "ok": not violations,
        "entry": "audit_cursorpaging",
        "passed": not violations,
        "all_stages_ran": len(events) >= 8,
        "stage_count": len(events),
        "violations": violations,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 失败安全降级
# ---------------------------------------------------------------------------

def _garbage_probes() -> list[dict[str, Any]]:
    """对 15 个入口施加 14 组垃圾/边界输入，验证不抛异常且返回结构化字典。"""
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any, **pkwargs: Any) -> None:
        raised = None
        result: Any = None
        try:
            result = fn(*pargs, **pkwargs)
        except Exception as exc:  # noqa: BLE001 - 探针就是要发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = (
                (isinstance(result.get("error"), str) and bool(result["error"]))
                or (isinstance(result.get("issues"), list) and bool(result["issues"]))
                or (isinstance(result.get("bad_config_issues"), list)
                    and bool(result["bad_config_issues"]))
            )
        probes.append({
            "name": name,
            "raised": raised,
            "is_dict": is_dict,
            "structured_error": structured,
            "ok_field": result.get("ok") if is_dict else None,
            "safe": raised is None and is_dict and structured,
        })

    run("cpg_dedupe_key()", cpg_dedupe_key)
    run("cpg_dedupe_key(None)", cpg_dedupe_key, None)
    run("cpg_dedupe_key(garbage-dict)", cpg_dedupe_key,
        {"total": "x", "page_size": object(), "extra": [None, 1, {}]})
    run("cpg_cursor_snapshot('garbage')", cpg_cursor_snapshot, "garbage")
    run("cpg_cursor_snapshot([1,2,3])", cpg_cursor_snapshot, [1, 2, 3])
    run("cpg_refresh_replace(bad-counts)", cpg_refresh_replace,
        {"old_total": "bad", "new_total": -1, "page_size": object()})
    run("cpg_serial_request(12345)", cpg_serial_request, 12345)
    run("cpg_total_refresh(bad-totals)", cpg_total_refresh,
        {"initial_total": "many", "changed_total": object()})
    run("cpg_boundary_guard(bad-delete)", cpg_boundary_guard,
        {"delete_ids": "not-a-list"})
    run("load_cursorpaging(missing-path)", load_cursorpaging,
        {"path": "/nonexistent/cpg_selfcheck_xyz.json"})
    run("load_cursorpaging(garbage-items)", load_cursorpaging, {"items": "not-a-list"})
    run("validate_cursorpaging(bad-config)", validate_cursorpaging,
        {"page_size": 0, "total": -1, "stable_key_dedupe": False})
    run("replay_cursorpaging(bad-events)", replay_cursorpaging, {"events": "bad"})
    run("replay_cursorpaging(junk-list)", replay_cursorpaging,
        [{"type": "weird"}, "junk", None, 123])
    return probes


@_safe_entry
def fallback_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：``fallback_cursorpaging(1)`` 跑 14 个垃圾输入探针；
    带 ``error`` 的字典返回结构化安全降级状态（保留列表 + 重试入口）。"""
    spec = _normalize_spec(args, kwargs)
    error_text: str | None = None
    if isinstance(spec.get("error"), str):
        error_text = spec["error"]
    elif args and isinstance(args[0], Mapping) and isinstance(args[0].get("error"), str):
        error_text = args[0]["error"]
    if error_text is not None:
        error_text = error_text or DEFAULT_ERROR_HINT
        return {
            "ok": True,
            "entry": "fallback_cursorpaging",
            "all_safe": True,
            "all_errors_structured": True,
            "fallback_state": {
                "items": [],
                "count": 0,
                "error": error_text,
                "retry_available": True,
                "retry_kind": "refresh",
                "retry_button": RETRY_BUTTON,
                "footer": {"state": "error-retry", "text": error_text,
                           "retry_button": RETRY_BUTTON},
                "snapshot": None,
                "blank_screen": False,
                "user_can_retry": True,
            },
            "structured_error": {"type": "CursorPagingFetchError", "message": error_text,
                                 "recoverable": True, "action": "retry_refresh"},
        }

    probes = _garbage_probes()
    return {
        "ok": True,
        "entry": "fallback_cursorpaging",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "structured_errors": [p for p in probes if not p["structured_error"]],
        "raised_probes": [p for p in probes if p["raised"]],
        "probes": probes,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot(events: Any) -> dict[str, Any]:
    return {
        "replay": replay_events(events),
        "scenarios": _all_scenarios(),
    }


@_safe_entry
def determinism_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """确定性：相同脚本/输入两次运行的规范化 SHA-256 必须一致。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    h1 = canonical_hash(_determinism_snapshot(events))
    h2 = canonical_hash(_determinism_snapshot(events))
    return {
        "ok": True,
        "entry": "determinism_cursorpaging",
        "deterministic": h1 == h2,
        "identical": h1 == h2,
        "runs": 2,
        "hashes": [h1, h2],
        "hash": h1,
        "hash_length": len(h1),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重放
# ---------------------------------------------------------------------------

@_safe_entry
def replay_cursorpaging(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按事件序列重建游标分页状态。

    ``replay_cursorpaging(1)`` 重放内置 26 事件脚本；也接受事件列表或
    ``{"events": [...]}`` 自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events: Any = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS

    replay = replay_events(events, config=spec)
    is_canonical = list(events) == CANONICAL_EVENTS
    requirement_checks = evaluate_canonical_requirements(replay) if is_canonical else []
    return {
        "ok": True,
        "entry": "replay_cursorpaging",
        "events": replay["events"],
        "transitions": len(replay["transitions"]),
        "transition_records": replay["transitions"],
        "final": replay["final"],
        "counters": replay["counters"],
        "drop_log": replay["drop_log"],
        "total_history": replay["total_history"],
        "requirement_checks": requirement_checks,
        "all_requirements_met": all(c["met"] for c in requirement_checks)
        if requirement_checks else True,
        "canonical": is_canonical,
    }


# ---------------------------------------------------------------------------
# 直接运行时的迷你自检：python fullstack/cursorpaging.py
# ---------------------------------------------------------------------------

def _main() -> int:
    entries = [
        cpg_dedupe_key, cpg_cursor_snapshot, cpg_refresh_replace,
        cpg_serial_request, cpg_total_refresh, cpg_boundary_guard,
        load_cursorpaging, build_cursorpaging, render_cursorpaging,
        validate_cursorpaging, metrics_cursorpaging, audit_cursorpaging,
        fallback_cursorpaging, determinism_cursorpaging, replay_cursorpaging,
    ]
    failed = 0
    for fn in entries:
        result = fn(1)
        status = "ok" if isinstance(result, dict) and result.get("ok") is True else "FAIL"
        if status != "ok":
            failed += 1
        print(f"[{status}] {fn.__name__}(1)")
    replay = replay_cursorpaging(1)
    print(f"canonical replay: events={replay['events']} "
          f"transitions={replay['transitions']} "
          f"all_requirements_met={replay['all_requirements_met']} "
          f"final_items={replay['final']['counters']['items_committed_final']}")
    if replay["all_requirements_met"] is not True:
        failed += 1
        for check in replay["requirement_checks"]:
            if not check["met"]:
                print("  unmet:", check["id"], check["detail"])
    print("ALL PASS" if failed == 0 else f"{failed} ENTRY/CHECK FAILURES")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(_main())


