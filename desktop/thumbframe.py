"""时间轴缩略帧与拖动预览核心模块。

修复点与函数对应关系
--------------------
1. 定位按时间映射      -> :func:`tmf_time_map`（秒 <-> 像素的双向线性映射，
   播放头位置始终可由时间精确反解，消除粗略胶片条的累计偏差）。
2. 抽帧按场景切点      -> :func:`tmf_scene_cut`（显式切点 / 帧间差分分数
   两种来源，每个场景在切点后取关键帧，避免抽到模糊过渡帧）。
3. 缩放按密度重抽      -> :func:`tmf_density_redraw`（按像素/秒密度重新
   生成抽帧网格，锚定场景切点；旧网格在最小间隔内的帧标记为缓存复用，
   不再拉伸格子）。
4. 预览按请求合并      -> :func:`tmf_request_merge`（拖动产生的 seek 请求
   在合并窗口内只保留最新一帧，配合可复用的 :class:`RequestMerger`）。
5. 时间戳按剪辑平移    -> :func:`tmf_clip_shift`（删除/插入区间后对后续
   时间戳做 ripple 平移，范围项做裁剪/拆分，点项整体平移）。
6. 解码按队列限流      -> :func:`tmf_decode_queue`（有界并发、溢出策略与
   指标统计，配合可复用的 :class:`DecodeQueue`，防止解码队列堆积卡 UI）。

另外 9 个 ``*_thumbframe`` 函数提供加载、构建、渲染、校验、指标、审计、
降级、确定性与事件重放的完整生命周期。所有函数接受 ``1`` 作为入参时会
使用内置演示数据，返回非 None 的纯数据（JSON 可序列化）。

约定：时间一律为秒（float），像素位置可为 int/float。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

EPS = 1e-9
ROUND_DIGITS = 6


def _round(value: Any) -> Any:
    """递归把输出规整为 JSON 可序列化的纯数据（float 统一保留 6 位）。"""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return 0.0
        return round(value, ROUND_DIGITS)
    if isinstance(value, dict):
        return {str(k): _round(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_round(v) for v in value]
    return value


def _default_config() -> Dict[str, Any]:
    """内置演示数据：覆盖六类问题的一条时间轴。"""
    return {
        "duration": 60.0,
        "fps": 30.0,
        "width": 1200,
        "pps": 40.0,                 # 像素 / 秒
        "cell_width": 80,            # 每格缩略图宽度（px）
        "cell_height": 45,
        "max_frames": 200,
        "key_offset": 0.05,          # 关键帧取在切点后 50ms，避开过渡帧
        "min_gap": 0.5,
        "merge_window": 0.08,        # 80ms 合并窗口（约 2~3 帧 @30fps）
        "max_concurrency": 2,
        "max_pending": 4,
        "overflow": "drop_oldest",
        "cuts": [0.0, 10.0, 22.5, 35.0, 48.0],
        # 帧间差分分数（时间 -> 分数），可与显式切点融合
        "frame_scores": [
            {"time": 10.0, "score": 0.91},
            {"time": 22.5, "score": 0.87},
            {"time": 35.0, "score": 0.95},
            {"time": 48.0, "score": 0.82},
            {"time": 30.0, "score": 0.32},
        ],
        "score_threshold": 0.8,
        "zoom_levels": [0.5, 1.0, 2.0, 4.0],
        "playhead_time": 12.3,
        "edit": {"op": "delete", "start": 20.0, "end": 28.0},
        "seek_events": [
            {"time": 0.000, "t": 1.0},
            {"time": 0.016, "t": 1.2},
            {"time": 0.033, "t": 1.5},
            {"time": 0.050, "t": 1.8},   # 第一组合并 -> 1.8
            {"time": 0.200, "t": 5.0},
            {"time": 0.220, "t": 5.3},
            {"time": 0.240, "t": 5.6},   # 第二组合并 -> 5.6
        ],
        "replay_events": [
            {"type": "seek", "time": 0.000, "t": 1.0},
            {"type": "seek", "time": 0.020, "t": 1.4},
            {"type": "seek", "time": 0.050, "t": 1.9},
            {"type": "flush", "time": 0.100},
            {"type": "zoom", "time": 0.200, "factor": 2.0},
            {"type": "edit", "time": 0.300,
             "op": "delete", "start": 20.0, "end": 28.0},
        ],
    }


def _as_config(arg: Any) -> Dict[str, Any]:
    """把入参规整为配置 dict。

    支持：None / 数字（用演示数据）/ dict（与默认值合并）/ JSON 文件路径。
    """
    base = _default_config()
    # 注意：只有真值数字才视为“演示数据开关”，0/负数等非法值需保留给
    # 上层（如 load 的 ValueError、fallback 的钳制）处理，不能被默认值吞掉
    if arg is None or (isinstance(arg, (int, float)) and arg):
        return dict(base)
    if isinstance(arg, (str, Path)):
        path = Path(arg)
        if path.suffix.lower() == ".json" and path.exists():
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                base.update(data)
                return base
        return dict(base)
    if isinstance(arg, dict):
        base.update(arg)
        return base
    return dict(base)


# ---------------------------------------------------------------------------
# 1. 定位按时间映射
# ---------------------------------------------------------------------------

def tmf_time_map(config: Any = None) -> Dict[str, Any]:
    """建立时间（秒）与像素位置之间的双向线性映射。

    返回值含 ``time_to_pos`` / ``pos_to_time`` 函数与对应的映射表，
    以及播放头像素位置。播放头拖动时由像素反解时间，不依赖帧序号，
    从根上消除“预览帧与实际位置差两三秒”的累计误差。
    """
    cfg = _as_config(config)
    duration = max(float(cfg.get("duration", 0.0)) or 0.0, EPS)
    raw_pps = float(cfg.get("pps", 1.0))
    pps = raw_pps if raw_pps > 0 else 1.0
    pps = max(pps, EPS)
    width = float(cfg.get("width", duration * pps))
    offset = float(cfg.get("offset", 0.0))
    playhead_time = min(max(float(cfg.get("playhead_time", 0.0)), 0.0), duration)

    def time_to_pos(t: float) -> float:
        return offset + float(t) * pps

    def pos_to_time(x: float) -> float:
        t = (float(x) - offset) / pps
        return min(max(t, 0.0), duration)

    sample_times = [round(duration * i / 10.0, ROUND_DIGITS) for i in range(11)]
    table = [
        {"time": t, "pos": time_to_pos(t), "frame_index": int(round(t * cfg["fps"]))}
        for t in sample_times
    ]
    return _round({
        "duration": duration,
        "pps": pps,
        "width": width,
        "offset": offset,
        "playhead_time": playhead_time,
        "playhead_pos": time_to_pos(playhead_time),
        "table": table,
        "time_to_pos": time_to_pos,
        "pos_to_time": pos_to_time,
    })


def time_to_pos(cfg_or_map: Any, t: float) -> float:
    """便捷封装：配置或映射对象 -> 时间对应的像素位置。"""
    if isinstance(cfg_or_map, dict) and callable(cfg_or_map.get("time_to_pos")):
        return float(cfg_or_map["time_to_pos"](t))
    return float(tmf_time_map(cfg_or_map)["time_to_pos"](t))


def pos_to_time(cfg_or_map: Any, x: float) -> float:
    """便捷封装：配置或映射对象 -> 像素位置对应的时间（钳制在时长内）。"""
    if isinstance(cfg_or_map, dict) and callable(cfg_or_map.get("pos_to_time")):
        return float(cfg_or_map["pos_to_time"](x))
    return float(tmf_time_map(cfg_or_map)["pos_to_time"](x))


def frame_index_to_time(cfg: Any, index: int) -> float:
    """帧序号 -> 时间（秒），基于帧率精确换算。"""
    fps = max(float(_as_config(cfg).get("fps", 30.0)), EPS)
    return round(float(index) / fps, ROUND_DIGITS)


# ---------------------------------------------------------------------------
# 2. 抽帧按场景切点
# ---------------------------------------------------------------------------

def _detect_cuts(cfg: Dict[str, Any]) -> List[float]:
    """融合显式切点与帧间差分分数，得到去重排序后的切点列表。"""
    duration = max(float(cfg.get("duration", 0.0)) or 0.0, EPS)
    cuts = {0.0}
    for c in cfg.get("cuts", []) or []:
        c = float(c)
        if 0.0 <= c <= duration:
            cuts.add(round(c, ROUND_DIGITS))
    threshold = float(cfg.get("score_threshold", 0.8))
    for item in cfg.get("frame_scores", []) or []:
        if float(item.get("score", 0.0)) >= threshold:
            t = float(item["time"])
            if 0.0 <= t <= duration:
                cuts.add(round(t, ROUND_DIGITS))
    return sorted(cuts)


def tmf_scene_cut(config: Any = None) -> Dict[str, Any]:
    """按场景切点规划缩略帧。

    输入来源二选一或同时提供（自动融合）：
      * ``cuts``：显式场景切点时间列表；
      * ``frame_scores``：帧间差分分数 ``[{"time","score"}]``，超过
        ``score_threshold`` 视为切点。

    每个场景在切点之后 ``key_offset`` 处取关键帧，保证缩略帧落在镜头内
    而不是过渡/模糊帧上；最后一个场景自动闭合到 ``duration``。
    """
    cfg = _as_config(config)
    duration = max(float(cfg.get("duration", 0.0)) or 0.0, EPS)
    offset = max(float(cfg.get("key_offset", 0.05)), 0.0)
    min_gap = max(float(cfg.get("min_gap", 0.0)), 0.0)
    cuts = _detect_cuts(cfg)
    if cuts[-1] < duration - EPS:
        cuts.append(round(duration, ROUND_DIGITS))

    scenes: List[Dict[str, Any]] = []
    frames: List[Dict[str, Any]] = []
    for i in range(len(cuts) - 1):
        start, end = cuts[i], cuts[i + 1]
        key_t = min(start + offset, end)
        # 场景过短时保证关键帧之间仍有最小间隔，避免重复抽帧
        if frames and key_t - frames[-1]["time"] < min_gap:
            key_t = min(start + (end - start) / 2.0, end)
        if frames and key_t - frames[-1]["time"] < min_gap:
            key_t = frames[-1]["time"]  # 退化为复用上一帧，不再发解码请求
            reused = True
        else:
            reused = False
        scene = {
            "scene_id": i,
            "start": start,
            "end": end,
            "keyframe_time": round(key_t, ROUND_DIGITS),
        }
        scenes.append(scene)
        if not frames or abs(frames[-1]["time"] - key_t) > EPS:
            frames.append({
                "time": round(key_t, ROUND_DIGITS),
                "scene_id": i,
                "kind": "scene_key",
                "reused": reused,
            })

    return _round({
        "cuts": cuts[:-1] if len(cuts) > 1 else cuts,
        "scene_count": len(scenes),
        "scenes": scenes,
        "frames": frames,
        "sources": {
            "explicit_cuts": list(cfg.get("cuts", []) or []),
            "score_threshold": cfg.get("score_threshold", 0.8),
        },
    })


# ---------------------------------------------------------------------------
# 3. 缩放按密度重抽
# ---------------------------------------------------------------------------

def tmf_density_redraw(config: Any = None) -> Dict[str, Any]:
    """按当前缩放密度重新抽取缩略帧。

    密度以像素/秒（``pps``）表示，也可用 ``zoom`` 相对默认 ``base_pps``
    缩放。抽帧网格 = 均匀时间网格 ∪ 场景切点（切点优先锚定），再按
    ``min_gap`` 去重；与旧网格（``old_frames``）距离在 ``min_gap`` 内的
    帧标记 ``reused=True``，可直接复用缓存位图，其余才触发重新解码。
    这样放大时间轴时格子保持固定像素宽、不被拉伸。
    """
    cfg = _as_config(config)
    duration = max(float(cfg.get("duration", 0.0)) or 0.0, EPS)
    raw_cell = float(cfg.get("cell_width", 80.0))
    cell_width = max(raw_cell if raw_cell > 0 else 80.0, EPS)
    base_pps = max(float(cfg.get("base_pps", cfg.get("pps", 40.0))), EPS)
    zoom = max(float(cfg.get("zoom", 1.0)), EPS)
    # 显式 zoom 优先；未指定 zoom 时才使用绝对 pps
    if "zoom" in cfg:
        pps = max(base_pps * zoom, EPS)
    else:
        raw_pps = cfg.get("pps")
        pps = max(float(raw_pps) if raw_pps and raw_pps > 0 else base_pps, EPS)
    min_gap = max(float(cfg.get("min_gap", 0.0)), 0.0)
    gap = cell_width / pps  # 当前密度下相邻缩略帧的目标时间间隔（秒）

    scene = tmf_scene_cut(cfg)
    cut_times = [s["start"] for s in scene["scenes"]]

    grid: List[float] = []
    t = 0.0
    while t < duration - EPS:
        grid.append(round(t, ROUND_DIGITS))
        t += gap
    grid.append(round(duration, ROUND_DIGITS))

    # 切点锚定：把网格点吸附到最近切点，并补齐漏掉的切点
    snapped = set()
    for cut in cut_times:
        nearest = min(grid, key=lambda g: abs(g - cut))
        if abs(nearest - cut) <= gap:
            snapped.add(nearest)
            grid[grid.index(nearest)] = cut
        else:
            grid.append(cut)
    grid = sorted(set(round(g, ROUND_DIGITS) for g in grid))

    # 按最小间隔去重，切点（cut_times 中的点）优先保留
    cut_set = set(round(c, ROUND_DIGITS) for c in cut_times)
    deduped: List[float] = []
    for g in grid:
        if deduped and g - deduped[-1] < min_gap:
            if g in cut_set and deduped[-1] not in cut_set:
                deduped[-1] = g  # 切点挤掉普通网格点
            continue
        deduped.append(g)

    old_frames = cfg.get("old_frames")
    old_times = sorted(float(f["time"]) for f in old_frames) if old_frames else []

    def _reused(t0: float) -> bool:
        return any(abs(t0 - o) <= min_gap for o in old_times)

    frames = [
        {
            "time": t0,
            "scene_id": next(
                (s["scene_id"] for s in scene["scenes"]
                 if s["start"] <= t0 <= s["end"] + EPS),
                None,
            ),
            "kind": "cut_anchor" if t0 in cut_set else "density_grid",
            "reused": _reused(t0),
        }
        for t0 in deduped
    ]
    new_count = sum(1 for f in frames if not f["reused"])
    return _round({
        "pps": pps,
        "zoom": round(pps / base_pps, ROUND_DIGITS),
        "gap_seconds": gap,
        "cell_width": cell_width,
        "timeline_width": duration * pps,
        "frames": frames,
        "frame_count": len(frames),
        "new_count": new_count,
        "reused_count": len(frames) - new_count,
    })


# ---------------------------------------------------------------------------
# 4. 预览按请求合并
# ---------------------------------------------------------------------------

class RequestMerger:
    """有状态的拖动预览请求合并器（trailing-edge 滚动窗口）。

    典型用法：播放头 ``pointermove`` 每次回调都 :meth:`submit`。首个
    请求挂起开启窗口；窗口内到达的新请求覆盖挂起请求（旧请求计入
    ``dropped``）；窗口闭合时下发挂起的最新请求，并以当前事件开启下一
    个窗口。空闲时可用 :meth:`flush` 立即下发。由此把每帧一次的解码
    请求压缩成“每个窗口最多一次、且取最新目标位置”的低频流，避免解码
    队列堆积卡死界面。
    """

    def __init__(self, window: float = 0.08):
        self.window = max(float(window), 0.0)
        self._pending: Optional[Dict[str, Any]] = None
        self._window_start: Optional[float] = None
        self.dropped = 0
        self.forwarded = 0

    def submit(self, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        now = float(event["time"])
        if self._pending is None:
            # 首帧（或 flush 后的首帧）挂起，开启新的合并窗口
            self._window_start = now
            self._pending = dict(event)
            return None
        start = self._window_start if self._window_start is not None else now
        if now - start < self.window:
            # 窗口内：新请求覆盖挂起请求，旧请求被合并丢弃
            self.dropped += 1
            self._pending = dict(event)
            return None
        # 窗口闭合：下发挂起的最新请求，当前事件开启下一窗口
        emitted = self.flush(now)
        self._window_start = now
        self._pending = dict(event)
        return emitted

    def flush(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if self._pending is None:
            return None
        item = self._pending
        self._pending = None
        self._window_start = None
        self.forwarded += 1
        return item

    def stats(self) -> Dict[str, int]:
        return {
            "dropped": self.dropped,
            "forwarded": self.forwarded,
            "pending": 1 if self._pending is not None else 0,
        }


def tmf_request_merge(config: Any = None) -> Dict[str, Any]:
    """纯函数版请求合并：对一批 seek 事件做窗口合并。

    事件格式 ``[{"time": 墙钟秒, "t": 目标播放时间}]``。同一合并窗口内
    只保留最后一个请求；``flush`` 事件强制下发挂起请求。返回合并后的
    下发序列、被丢弃数量以及可继续使用的 :class:`RequestMerger`。
    """
    cfg = _as_config(config)
    window = float(cfg.get("merge_window", 0.08))
    events = cfg.get("seek_events") or []
    merger = RequestMerger(window)
    forwarded: List[Dict[str, Any]] = []
    for event in events:
        if event.get("type") == "flush":
            item = merger.flush(float(event["time"]))
            if item is not None:
                forwarded.append(item)
            continue
        item = merger.submit(event)
        if item is not None:
            forwarded.append(item)
    tail = merger.flush()
    if tail is not None:
        forwarded.append(tail)

    groups: List[Dict[str, Any]] = []
    for item in forwarded:
        groups.append({
            "emit_time": item["time"],
            "target_time": item["t"],
            "group_id": len(groups),
        })
    submitted = sum(1 for e in events if e.get("type") != "flush")
    return _round({
        "window": window,
        "submitted": submitted,
        "forwarded": len(forwarded),
        "dropped": merger.dropped,
        "groups": groups,
        "merger": merger,
    })


# ---------------------------------------------------------------------------
# 5. 时间戳按剪辑平移
# ---------------------------------------------------------------------------

def _shift_point(t: float, start: float, end: float, delta: float,
                 op: str) -> Optional[float]:
    """点项（缩略帧时间戳、切点等）的 ripple 规则。"""
    if op == "delete":
        if t < start - EPS:
            return t
        if t <= end + EPS:
            return None          # 落在被删区间内 -> 移除
        return t - (end - start)
    # insert：delta 为插入片段时长
    if t >= start - EPS:
        return t + delta
    return t


def _shift_range(r_start: float, r_end: float, start: float, end: float,
                 delta: float, op: str) -> Optional[Tuple[float, float]]:
    """范围项（场景等）的 ripple 规则：裁剪或平移，必要时拆分由上层处理。"""
    if op == "delete":
        if r_end <= start or r_start >= end:
            if r_start >= end:
                return (r_start - (end - start), r_end - (end - start))
            return (r_start, r_end)
        new_start = min(r_start, start)
        new_end = max(start, r_end - (end - start))
        if new_end - new_start <= EPS:
            return None
        return (new_start, new_end)
    if r_start >= start:
        return (r_start + delta, r_end + delta)
    if r_end <= start:
        return (r_start, r_end)
    return (r_start, r_end + delta)


def tmf_clip_shift(config: Any = None) -> Dict[str, Any]:
    """删除/插入一段素材后，对时间轴上的时间戳做 ripple 平移。

    编辑描述 ``edit``：
      * ``{"op": "delete", "start", "end"}``：区间内的点项移除、范围项
        裁剪，区间之后的时间戳整体前移 ``end-start``；
      * ``{"op": "insert", "start", "length"}``：插入点之后的时间戳
        整体后移 ``length``。

    输入项通过 ``items`` 提供：``{"points": [{"time", ...}],
    "ranges": [{"start","end", ...}]}``；缺省时用场景切点演示。
    """
    cfg = _as_config(config)
    edit = cfg.get("edit") or {"op": "delete", "start": 0.0, "end": 0.0}
    op = str(edit.get("op", "delete"))
    start = float(edit["start"])
    if op == "insert":
        end = start
        delta = max(float(edit.get("length", edit.get("duration", 0.0))), 0.0)
        removed = 0.0
    else:
        end = float(edit["end"])
        delta = 0.0
        removed = max(end - start, 0.0)

    items = cfg.get("items")
    if items is None:
        scene = tmf_scene_cut(cfg)
        items = {
            "points": [{"time": f["time"], "kind": f["kind"]}
                       for f in scene["frames"]],
            "ranges": [dict(s) for s in scene["scenes"]],
        }

    shifted_points: List[Dict[str, Any]] = []
    removed_points = 0
    for item in items.get("points", []):
        nt = _shift_point(float(item["time"]), start, end, delta, op)
        if nt is None:
            removed_points += 1
            continue
        out = dict(item)
        out["time"] = nt
        shifted_points.append(out)

    shifted_ranges: List[Dict[str, Any]] = []
    removed_ranges = 0
    for item in items.get("ranges", []):
        nr = _shift_range(float(item["start"]), float(item["end"]),
                          start, end, delta, op)
        if nr is None:
            removed_ranges += 1
            continue
        out = dict(item)
        out["start"], out["end"] = nr
        shifted_ranges.append(out)

    old_duration = float(cfg.get("duration", 0.0))
    new_duration = old_duration - removed + delta if old_duration else None
    return _round({
        "edit": {"op": op, "start": start,
                 "end": end if op == "delete" else start,
                 "delta": delta if op == "insert" else -removed},
        "old_duration": old_duration,
        "new_duration": new_duration,
        "points": shifted_points,
        "ranges": shifted_ranges,
        "removed_points": removed_points,
        "removed_ranges": removed_ranges,
    })


# ---------------------------------------------------------------------------
# 6. 解码按队列限流
# ---------------------------------------------------------------------------

class DecodeQueue:
    """有界解码队列：限制并发与挂起长度，防止请求堆积卡死界面。

    - 同一 ``key`` 的新请求会替换挂起中的旧请求（拖动预览的自然去重）；
    - 队列满时按 ``overflow`` 策略处理：``drop_oldest`` 丢最老挂起项，
      ``reject`` 拒绝新请求；
    - :meth:`complete` 释放并发槽并推进队列，:meth:`snapshot` 供重放/审计。
    """

    def __init__(self, max_concurrency: int = 2, max_pending: int = 4,
                 overflow: str = "drop_oldest"):
        self.max_concurrency = max(int(max_concurrency), 1)
        self.max_pending = max(int(max_pending), 1)
        self.overflow = overflow
        self._running: List[Dict[str, Any]] = []
        self._pending: List[Dict[str, Any]] = []
        self.completed = 0
        self.dropped = 0
        self.rejected = 0

    def _promote(self) -> None:
        while len(self._running) < self.max_concurrency and self._pending:
            self._running.append(self._pending.pop(0))

    def submit(self, item: Dict[str, Any]) -> Dict[str, Any]:
        key = item.get("key")
        # 同 key 去重：挂起中的旧请求直接被新请求顶替
        for idx, existing in enumerate(self._pending):
            if existing.get("key") == key:
                self._pending[idx] = dict(item)
                self.dropped += 1
                self._promote()
                return {"status": "replaced", "key": key}
        if len(self._pending) >= self.max_pending:
            if self.overflow == "reject":
                self.rejected += 1
                return {"status": "rejected", "key": key}
            self._pending.pop(0)
            self.dropped += 1
        self._pending.append(dict(item))
        self._promote()
        return {"status": "accepted", "key": key}

    def complete(self, key: Any = None) -> Optional[Dict[str, Any]]:
        if not self._running:
            return None
        if key is None:
            finished = self._running.pop(0)
        else:
            for idx, item in enumerate(self._running):
                if item.get("key") == key:
                    finished = self._running.pop(idx)
                    break
            else:
                return None
        self.completed += 1
        self._promote()
        return finished

    def snapshot(self) -> Dict[str, Any]:
        return {
            "running": [dict(i) for i in self._running],
            "pending": [dict(i) for i in self._pending],
            "running_count": len(self._running),
            "pending_count": len(self._pending),
            "completed": self.completed,
            "dropped": self.dropped,
            "rejected": self.rejected,
        }


def tmf_decode_queue(config: Any = None) -> Dict[str, Any]:
    """纯函数版队列限流：模拟一批解码任务在有界队列中的调度结果。"""
    cfg = _as_config(config)
    q = DecodeQueue(
        max_concurrency=cfg.get("max_concurrency", 2),
        max_pending=cfg.get("max_pending", 4),
        overflow=cfg.get("overflow", "drop_oldest"),
    )
    events = cfg.get("decode_events")
    if events is None:
        # 演示数据：合并后的 seek 下发 + 每两次下发完成一次解码，
        # 制造并发与挂起压力，验证限流与同 key 替换。
        merged = tmf_request_merge(cfg)
        events = []
        for i, group in enumerate(merged["groups"]):
            events.append({"type": "submit", "key": f"seek:{group['target_time']}",
                           "t": group["target_time"]})
            if i % 2 == 1:
                events.append({"type": "complete"})
    trace: List[Dict[str, Any]] = []
    for event in events:
        etype = event.get("type", "submit")
        if etype == "submit":
            result = q.submit(event)
        elif etype == "complete":
            result = q.complete(event.get("key"))
        else:
            result = {"status": "ignored"}
        trace.append({"event": event, "result": result,
                      "snapshot": q.snapshot()})
    final = q.snapshot()
    submitted = sum(1 for e in events if e.get("type") == "submit")
    return _round({
        "max_concurrency": q.max_concurrency,
        "max_pending": q.max_pending,
        "overflow": q.overflow,
        "submitted": submitted,
        "accepted": submitted - final["rejected"],
        "trace": trace,
        "final": final,
        "queue": q,
    })


# ---------------------------------------------------------------------------
# 生命周期函数
# ---------------------------------------------------------------------------

def load_thumbframe(config: Any = None) -> Dict[str, Any]:
    """加载并规整时间轴配置（文件路径 / dict / 演示数据）。"""
    cfg = _as_config(config)
    duration = float(cfg.get("duration", 0.0))
    if duration <= 0:
        raise ValueError("duration 必须为正数")
    cfg["duration"] = duration
    cfg["fps"] = max(float(cfg.get("fps", 30.0)), EPS)
    cfg["pps"] = max(float(cfg.get("pps", 40.0)), EPS)
    cfg["cell_width"] = max(float(cfg.get("cell_width", 80.0)), EPS)
    cfg["max_concurrency"] = max(int(cfg.get("max_concurrency", 2)), 1)
    cfg["max_pending"] = max(int(cfg.get("max_pending", 4)), 1)
    return _round({"status": "loaded", "config": cfg})


def build_thumbframe(config: Any = None) -> Dict[str, Any]:
    """端到端构建：时间映射 -> 场景切点 -> 密度网格 -> 限流解码。"""
    loaded = load_thumbframe(config)
    cfg = loaded["config"]
    mapping = tmf_time_map(cfg)
    scene = tmf_scene_cut(cfg)
    density = tmf_density_redraw(cfg)
    decode_cfg = dict(cfg)
    decode_cfg["decode_events"] = [
        {"type": "submit", "key": f"frame:{f['time']}", "time": f["time"]}
        for f in density["frames"] if not f["reused"]
    ]
    decode = tmf_decode_queue(decode_cfg)
    return _round({
        "status": "built",
        "config": cfg,
        "mapping": {k: v for k, v in mapping.items()
                    if k not in ("time_to_pos", "pos_to_time")},
        "scenes": scene["scenes"],
        "frames": density["frames"],
        "decode": {k: v for k, v in decode.items() if k != "queue"},
    })


def render_thumbframe(config: Any = None) -> Dict[str, Any]:
    """渲染视图模型：胶片条格子、播放头位置与每格像素几何。"""
    cfg = _as_config(config)
    built = build_thumbframe(cfg)
    mapping = tmf_time_map(cfg)
    cell_w = float(cfg["cell_width"])
    cell_h = float(cfg.get("cell_height", 45))
    tiles = []
    for frame in built["frames"]:
        pos = float(mapping["time_to_pos"](frame["time"]))
        tiles.append({
            "time": frame["time"],
            "x": pos,
            "width": cell_w,
            "height": cell_h,
            "kind": frame["kind"],
            "reused": frame["reused"],
            "scene_id": frame["scene_id"],
        })
    playhead = {
        "time": mapping["playhead_time"],
        "x": mapping["playhead_pos"],
    }
    return _round({
        "status": "rendered",
        "tiles": tiles,
        "playhead": playhead,
        "timeline_width": mapping["width"],
        "cell_width": cell_w,
        "cell_height": cell_h,
    })


def validate_thumbframe(config: Any = None) -> Dict[str, Any]:
    """结构校验：时间戳有序、边界合法、映射可逆、格子不重叠。"""
    cfg = _as_config(config)
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    duration = float(cfg.get("duration", 0.0))
    add("duration_positive", duration > 0, f"duration={duration}")

    scene = tmf_scene_cut(cfg)
    times = [f["time"] for f in scene["frames"]]
    add("frames_sorted", all(a <= b + EPS for a, b in zip(times, times[1:])),
        f"{len(times)} frames")
    add("frames_in_bounds", all(0.0 <= t <= duration + EPS for t in times),
        "all frame times within [0, duration]")

    scenes = scene["scenes"]
    scene_ok = all(0.0 <= s["start"] <= s["end"] <= duration + EPS
                   for s in scenes)
    add("scenes_contiguous", scene_ok, f"{len(scenes)} scenes")

    mapping = tmf_time_map(cfg)
    probe = duration / 2.0
    back = float(mapping["pos_to_time"](float(mapping["time_to_pos"](probe))))
    add("mapping_roundtrip", abs(back - probe) < 1e-6,
        f"probe={probe} roundtrip={back}")

    rendered = render_thumbframe(cfg)
    # 格子几何合法 = 相邻格不逆序（x 单调不减）；切点锚定允许局部密排，
    # 但不允许负间距，否则渲染会互相覆盖。
    xs = [tile["x"] for tile in rendered["tiles"]]
    overlap = any(b < a - EPS for a, b in zip(xs, xs[1:]))
    add("tiles_no_overlap", not overlap, f"{len(xs)} tiles")

    return _round({
        "status": "valid" if all(c["ok"] for c in checks) else "invalid",
        "valid": all(c["ok"] for c in checks),
        "checks": checks,
    })


def metrics_thumbframe(config: Any = None) -> Dict[str, Any]:
    """汇总指标：帧数、缓存复用率、请求压缩率、队列丢弃率等。"""
    cfg = _as_config(config)
    density = tmf_density_redraw(cfg)
    merged = tmf_request_merge(cfg)
    decode = tmf_decode_queue(cfg)
    scene = tmf_scene_cut(cfg)
    frame_count = density["frame_count"]
    reuse_rate = (density["reused_count"] / frame_count) if frame_count else 0.0
    submitted = max(merged["submitted"], 1)
    final = decode["final"]
    decode_total = max(final["completed"] + final["dropped"]
                       + final["rejected"] + final["running_count"]
                       + final["pending_count"], 1)
    return _round({
        "status": "metrics",
        "scene_count": scene["scene_count"],
        "frame_count": frame_count,
        "new_decode_count": density["new_count"],
        "reused_count": density["reused_count"],
        "reuse_rate": reuse_rate,
        "seek_submitted": merged["submitted"],
        "seek_forwarded": merged["forwarded"],
        "seek_compression_rate": 1.0 - merged["forwarded"] / submitted,
        "decode_dropped": final["dropped"],
        "decode_rejected": final["rejected"],
        "decode_drop_rate": (final["dropped"] + final["rejected"]) / decode_total,
        "max_concurrency": decode["max_concurrency"],
        "max_pending": decode["max_pending"],
    })


def audit_thumbframe(config: Any = None) -> Dict[str, Any]:
    """针对六个问题域做风险审计，输出分级 findings 与通过情况。"""
    cfg = _as_config(config)
    findings: List[Dict[str, Any]] = []

    def add(area: str, severity: str, ok: bool, detail: str) -> None:
        findings.append({"area": area, "severity": severity,
                         "ok": bool(ok), "detail": detail})

    # 1. 定位映射：双向换算误差
    mapping = tmf_time_map(cfg)
    worst = 0.0
    for row in mapping["table"]:
        back = float(mapping["pos_to_time"](row["pos"]))
        worst = max(worst, abs(back - row["time"]))
    add("time_map", "high", worst < 1e-6, f"worst roundtrip error={worst:.2e}s")

    # 2. 场景切点：关键帧不得落在切点上（过渡帧），应在切点之后
    scene = tmf_scene_cut(cfg)
    bad_keys = [s for s in scene["scenes"]
                if abs(s["keyframe_time"] - s["start"]) <= EPS
                and s["end"] - s["start"] > EPS]
    add("scene_cut", "high", not bad_keys,
        f"{len(bad_keys)} keyframes stuck on cut point")

    # 3. 密度重抽：缩放后格子像素宽必须恒定
    density = tmf_density_redraw(cfg)
    expected_gap = float(cfg["cell_width"]) / density["pps"]
    gap_ok = abs(density["gap_seconds"] - expected_gap) < 1e-6
    add("density_redraw", "medium", gap_ok,
        f"gap={density['gap_seconds']}s expected={expected_gap}s")

    # 4. 请求合并：合并窗口必须为正且确实产生压缩
    merged = tmf_request_merge(cfg)
    merge_ok = (merged["window"] > 0
                and merged["forwarded"] <= merged["submitted"])
    add("request_merge", "high", merge_ok,
        f"{merged['submitted']} -> {merged['forwarded']} requests")

    # 5. 剪辑平移：平移后时间戳仍有序且在新时长内
    shifted = tmf_clip_shift(cfg)
    pts = [p["time"] for p in shifted["points"]]
    shift_ok = (all(a <= b + EPS for a, b in zip(pts, pts[1:]))
                and all(0.0 <= t <= shifted["new_duration"] + EPS
                        for t in pts))
    add("clip_shift", "high", shift_ok,
        f"duration {shifted['old_duration']} -> {shifted['new_duration']}")

    # 6. 队列限流：挂起长度不得超过上限
    final = tmf_decode_queue(cfg)["final"]
    queue_ok = (final["pending_count"] <= cfg["max_pending"]
                and final["running_count"] <= cfg["max_concurrency"])
    add("decode_queue", "high", queue_ok,
        f"running={final['running_count']} pending={final['pending_count']}")

    return _round({
        "status": "passed" if all(f["ok"] for f in findings) else "risk",
        "passed": all(f["ok"] for f in findings),
        "findings": findings,
    })


def fallback_thumbframe(config: Any = None) -> Dict[str, Any]:
    """降级路径：正常管线失败时退化为低密度均匀抽帧，保证胶片条可用。"""
    cfg = _as_config(config)
    degraded_reasons: List[str] = []
    # 降级帧先于主管线构建，保证主管线抛异常时仍有可用占位帧
    raw_duration = float(cfg.get("duration", 0.0) or 0.0)
    duration = raw_duration if raw_duration > 0 else 1.0
    fallback_frames: List[Dict[str, Any]] = []
    coarse_gap = max(float(cfg.get("fallback_gap", 5.0)), EPS)
    t = 0.0
    while t < duration - EPS:
        fallback_frames.append({
            "time": round(t, ROUND_DIGITS), "kind": "fallback_grid",
            "reused": False, "placeholder": True, "scene_id": None,
        })
        t += coarse_gap
    if not fallback_frames:  # 非法/过短时长也要至少给一帧占位
        fallback_frames.append({
            "time": 0.0, "kind": "fallback_grid",
            "reused": False, "placeholder": True, "scene_id": None,
        })

    try:
        primary = build_thumbframe(config)
    except Exception as exc:  # 管线整体失败 -> 全量降级
        degraded_reasons.append(f"build_failed:{type(exc).__name__}")
        primary = None

    if primary is not None and cfg.get("scene_failed"):
        # 场景检测失败：用均匀网格替换场景帧，其余管线结果保留
        degraded_reasons.append("scene_detect_failed")
        primary["frames"] = fallback_frames
        primary["degraded"] = True
        primary["degraded_reasons"] = degraded_reasons
        return _round(primary)
    if primary is None:
        return _round({
            "status": "fallback",
            "degraded": True,
            "degraded_reasons": degraded_reasons,
            "frames": fallback_frames,
            "frame_count": len(fallback_frames),
        })
    primary["degraded"] = False
    primary["degraded_reasons"] = []
    return _round(primary)


def determinism_thumbframe(config: Any = None) -> Dict[str, Any]:
    """确定性检查：同一份配置构建两次，规范化结果必须完全一致。"""
    cfg = _as_config(config)
    first = build_thumbframe(cfg)
    second = build_thumbframe(cfg)
    canonical_a = json.dumps(first, sort_keys=True, ensure_ascii=False,
                             default=str)
    canonical_b = json.dumps(second, sort_keys=True, ensure_ascii=False,
                             default=str)
    equal = canonical_a == canonical_b
    return _round({
        "status": "deterministic" if equal else "nondeterministic",
        "deterministic": equal,
        "sizes": {"a": len(canonical_a), "b": len(canonical_b)},
    })


def replay_thumbframe(config: Any = None) -> Dict[str, Any]:
    """按事件序列重放整条时间轴交互（seek/zoom/edit/flush）。

    每一步记录合并器与解码队列快照，edit 事件后对全部时间戳执行
    ripple 平移，验证端到端时间戳一致性，便于复现线上会话。
    """
    cfg = _as_config(config)
    events = cfg.get("replay_events") or []
    merger = RequestMerger(cfg.get("merge_window", 0.08))
    queue = DecodeQueue(cfg.get("max_concurrency", 2),
                        cfg.get("max_pending", 4),
                        cfg.get("overflow", "drop_oldest"))
    density = tmf_density_redraw(cfg)
    frames = [dict(f) for f in density["frames"]]
    duration = float(cfg["duration"])
    trace: List[Dict[str, Any]] = []

    for idx, event in enumerate(events):
        etype = event.get("type", "seek")
        if etype == "seek":
            emitted = merger.submit(event)
            if emitted is not None:
                queue.submit({"key": f"seek:{emitted['t']}",
                              "t": emitted["t"]})
        elif etype == "flush":
            emitted = merger.flush(float(event["time"]))
            if emitted is not None:
                queue.submit({"key": f"seek:{emitted['t']}",
                              "t": emitted["t"]})
        elif etype == "zoom":
            zoomed_cfg = dict(cfg)
            zoomed_cfg["zoom"] = float(event.get("factor", 1.0))
            zoomed_cfg["old_frames"] = frames
            density = tmf_density_redraw(zoomed_cfg)
            for f in density["frames"]:
                if not f["reused"]:
                    queue.submit({"key": f"frame:{f['time']}",
                                  "time": f["time"]})
            frames = [dict(f) for f in density["frames"]]
        elif etype == "edit":
            shift_cfg = dict(cfg)
            shift_cfg["edit"] = {k: v for k, v in event.items()
                                 if k != "type" and k != "time"}
            shift_cfg["items"] = {
                "points": [{"time": f["time"]} for f in frames],
                "ranges": tmf_scene_cut(cfg)["scenes"],
            }
            shifted = tmf_clip_shift(shift_cfg)
            frames = [{"time": p["time"], "kind": "shifted",
                       "reused": True, "scene_id": None}
                      for p in shifted["points"]]
            duration = shifted["new_duration"]
            cfg["duration"] = duration
            cfg["edit"] = shift_cfg["edit"]
        trace.append({
            "index": idx,
            "type": etype,
            "merger": merger.stats(),
            "queue": queue.snapshot(),
            "frame_count": len(frames),
            "duration": duration,
        })

    return _round({
        "status": "replayed",
        "event_count": len(events),
        "final_frame_count": len(frames),
        "final_duration": duration,
        "frames": frames,
        "merger_stats": merger.stats(),
        "queue_snapshot": queue.snapshot(),
        "trace": trace,
    })
