"""六个修复点与生命周期的行为测试。"""

import desktop.thumbframe as mod


# --- 1. 定位按时间映射 -----------------------------------------------------

def test_time_map_roundtrip_and_playhead():
    cfg = {"duration": 60.0, "pps": 40.0, "width": 2400.0,
           "playhead_time": 12.3}
    m = mod.tmf_time_map(cfg)
    # 时间 -> 像素 -> 时间 必须可逆，误差不得累积（原问题：偏差 2~3 秒）
    for t in [0.0, 1.0, 12.3, 30.0, 59.9, 60.0]:
        back = m["pos_to_time"](m["time_to_pos"](t))
        assert abs(back - t) < 1e-9
    assert m["playhead_pos"] == 12.3 * 40.0
    # 反解钳制在时长范围内
    assert m["pos_to_time"](10 ** 9) == 60.0
    assert m["pos_to_time"](-100) == 0.0


def test_frame_index_to_time():
    assert mod.frame_index_to_time({"fps": 30}, 90) == 3.0


# --- 2. 抽帧按场景切点 -----------------------------------------------------

def test_scene_cut_uses_cut_points_and_offset():
    cfg = {"duration": 60.0, "cuts": [0.0, 10.0, 22.5, 35.0, 48.0],
           "key_offset": 0.05}
    out = mod.tmf_scene_cut(cfg)
    assert out["scene_count"] == 5
    # 每个场景的关键帧在切点之后、场景之内，不会落在模糊过渡帧上
    for scene in out["scenes"]:
        assert scene["start"] < scene["keyframe_time"] <= scene["end"]
    assert out["scenes"][0]["keyframe_time"] == 0.05
    assert out["scenes"][1]["keyframe_time"] == 10.05


def test_scene_cut_from_frame_scores():
    cfg = {"duration": 40.0, "cuts": [],
           "frame_scores": [{"time": 10.0, "score": 0.95},
                            {"time": 20.0, "score": 0.2}],
           "score_threshold": 0.8}
    out = mod.tmf_scene_cut(cfg)
    starts = [s["start"] for s in out["scenes"]]
    assert 10.0 in starts and 20.0 not in starts


# --- 3. 缩放按密度重抽 -----------------------------------------------------

def test_density_redraw_zoom_changes_grid_not_cell_size():
    base = {"duration": 60.0, "cell_width": 80.0, "base_pps": 40.0}
    wide = mod.tmf_density_redraw(dict(base, zoom=1.0))
    zoomed = mod.tmf_density_redraw(dict(base, zoom=4.0))
    # 放大后密度变为 4 倍，相邻帧时间间隔缩为 1/4，而格子像素宽恒定
    assert zoomed["pps"] == 160.0
    assert abs(zoomed["gap_seconds"] - wide["gap_seconds"] / 4.0) < 1e-9
    assert zoomed["cell_width"] == wide["cell_width"]
    assert zoomed["frame_count"] > wide["frame_count"]
    # 场景切点必须被锚定在网格中
    cuts = {s["start"] for s in mod.tmf_scene_cut(base)["scenes"]}
    grid_times = {f["time"] for f in zoomed["frames"]}
    assert cuts <= grid_times


def test_density_redraw_reuses_old_frames():
    cfg = {"duration": 10.0, "cell_width": 80.0, "pps": 40.0,
           "min_gap": 0.5}
    first = mod.tmf_density_redraw(cfg)
    second = mod.tmf_density_redraw(dict(cfg, old_frames=first["frames"]))
    assert second["reused_count"] >= 1
    assert second["new_count"] < second["frame_count"]


# --- 4. 预览按请求合并 -----------------------------------------------------

def test_request_merge_coalesces_bursts():
    cfg = {"merge_window": 0.08,
           "seek_events": [
               {"time": 0.000, "t": 1.0},
               {"time": 0.016, "t": 1.2},
               {"time": 0.033, "t": 1.5},
               {"time": 0.050, "t": 1.8},   # 窗口在 0.080 关闭 -> 下发 1.8
               {"time": 0.300, "t": 5.0},
               {"time": 0.320, "t": 5.3},
               {"time": 0.340, "t": 5.6},
           ]}
    out = mod.tmf_request_merge(cfg)
    # 7 次拖动请求只下发 2 次，每次取窗口内最新目标时间
    assert out["submitted"] == 7
    assert out["forwarded"] == 2
    assert [g["target_time"] for g in out["groups"]] == [1.8, 5.6]
    assert out["dropped"] == 5


def test_request_merger_flush():
    merger = mod.RequestMerger(window=0.1)
    # 首帧挂起开启窗口，窗口内请求被连续覆盖（旧请求计入 dropped）
    assert merger.submit({"time": 0.0, "t": 1.0}) is None
    assert merger.submit({"time": 0.01, "t": 2.0}) is None
    assert merger.submit({"time": 0.02, "t": 3.0}) is None
    # 显式 flush 强制下发挂起的最新值
    flushed = merger.flush(0.03)
    assert flushed["t"] == 3.0
    assert merger.stats()["dropped"] == 2
    # flush 后首帧重新挂起开启新窗口
    assert merger.submit({"time": 0.10, "t": 4.0}) is None
    assert merger.flush()["t"] == 4.0
    assert merger.stats()["forwarded"] == 2


# --- 5. 时间戳按剪辑平移 ---------------------------------------------------

def test_clip_shift_delete_ripple():
    cfg = {"duration": 60.0,
           "edit": {"op": "delete", "start": 20.0, "end": 28.0},
           "items": {
               "points": [{"time": 5.0}, {"time": 25.0}, {"time": 40.0}],
               "ranges": [{"start": 0.0, "end": 10.0},
                          {"start": 30.0, "end": 40.0}],
           }}
    out = mod.tmf_clip_shift(cfg)
    times = [p["time"] for p in out["points"]]
    assert times == [5.0, 32.0]            # 区间内移除，其后整体前移 8s
    assert out["removed_points"] == 1
    assert out["ranges"][1] == {"start": 22.0, "end": 32.0}
    assert out["new_duration"] == 52.0


def test_clip_shift_insert_ripple():
    cfg = {"duration": 60.0,
           "edit": {"op": "insert", "start": 20.0, "length": 8.0},
           "items": {"points": [{"time": 5.0}, {"time": 40.0}],
                     "ranges": []}}
    out = mod.tmf_clip_shift(cfg)
    assert [p["time"] for p in out["points"]] == [5.0, 48.0]
    assert out["new_duration"] == 68.0


# --- 6. 解码按队列限流 -----------------------------------------------------

def test_decode_queue_bounds_and_dedup():
    q = mod.DecodeQueue(max_concurrency=2, max_pending=2,
                        overflow="drop_oldest")
    for i in range(6):
        q.submit({"key": f"k{i}"})
    snap = q.snapshot()
    assert snap["running_count"] == 2
    assert snap["pending_count"] == 2       # 超出部分被丢弃，队列不堆积
    q.complete()
    q.complete()
    snap2 = q.snapshot()
    assert snap2["running_count"] == 2      # 挂起项补位
    assert snap2["completed"] == 2


def test_decode_queue_same_key_replaces_pending():
    q = mod.DecodeQueue(max_concurrency=1, max_pending=3)
    assert q.submit({"key": "seek", "t": 1.0})["status"] == "accepted"  # 运行中
    r1 = q.submit({"key": "seek", "t": 2.0})  # 进入挂起
    r2 = q.submit({"key": "seek", "t": 3.0})  # 同 key 替换挂起项
    assert r1["status"] == "accepted"
    assert r2["status"] == "replaced"
    assert q.snapshot()["pending_count"] == 1
    assert q.snapshot()["dropped"] == 1


def test_decode_queue_reject_policy():
    q = mod.DecodeQueue(max_concurrency=1, max_pending=1,
                        overflow="reject")
    assert q.submit({"key": "a"})["status"] == "accepted"
    assert q.submit({"key": "b"})["status"] == "accepted"
    assert q.submit({"key": "c"})["status"] == "rejected"
    assert q.snapshot()["rejected"] == 1


def test_decode_queue_pure_simulation():
    out = mod.tmf_decode_queue()
    assert out["final"]["pending_count"] <= out["max_pending"]
    assert out["final"]["running_count"] <= out["max_concurrency"]


# --- 生命周期函数 ----------------------------------------------------------

def test_lifecycle_pipeline_end_to_end():
    loaded = mod.load_thumbframe(1)
    assert loaded["status"] == "loaded"

    built = mod.build_thumbframe(1)
    assert built["frames"], "构建结果必须包含缩略帧"

    rendered = mod.render_thumbframe(1)
    assert rendered["playhead"]["x"] >= 0
    assert all(tile["width"] == rendered["cell_width"]
               for tile in rendered["tiles"])

    validation = mod.validate_thumbframe(1)
    assert validation["valid"], validation["checks"]

    audit = mod.audit_thumbframe(1)
    assert audit["passed"], audit["findings"]

    metrics = mod.metrics_thumbframe(1)
    assert 0.0 <= metrics["reuse_rate"] <= 1.0
    assert 0.0 <= metrics["seek_compression_rate"] <= 1.0


def test_fallback_on_broken_pipeline():
    # duration 非法导致主管线失败时，降级路径仍返回占位帧
    out = mod.fallback_thumbframe({"duration": -1, "fallback_gap": 5.0})
    assert out["degraded"] is True
    assert out["frame_count"] >= 1


def test_fallback_scene_failure_mode():
    out = mod.fallback_thumbframe({"scene_failed": True})
    assert out["degraded"] is True
    assert all(f["placeholder"] for f in out["frames"])


def test_determinism():
    out = mod.determinism_thumbframe(1)
    assert out["deterministic"] is True


def test_replay_applies_edit_and_keeps_queue_bounded():
    out = mod.replay_thumbframe(1)
    assert out["event_count"] == 6
    # 删除 8s 后总时长缩短
    assert out["final_duration"] == 52.0
    for step in out["trace"]:
        assert step["queue"]["pending_count"] <= 4
        assert step["queue"]["running_count"] <= 2
    # 重放后的时间戳保持有序
    times = [f["time"] for f in out["frames"]]
    assert times == sorted(times)
