# pairwise-timeline-thumbframe

## 领域

应用开发

## 主题

时间轴缩略帧与拖动预览

## 说明

抽帧按场景切点、缩放按密度重抽、解码按队列限流。

## 目录

- `desktop/__init__.py`
- `desktop/thumbframe.py`：15 个函数的完整实现（纯标准库，无第三方依赖）
- `tests/test_thumbframe.py`：15 个参数化契约用例
- `tests/test_behavior.py`：六个修复点与生命周期的行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 六个修复点与函数映射

| 问题 | 修复函数 | 核心做法 |
| --- | --- | --- |
| 播放头预览帧与实际位置偏差 2~3 秒 | `tmf_time_map` | 秒 ↔ 像素双向线性映射，播放头由像素反解时间，往返误差为 0，不依赖帧序号累计 |
| 固定间隔抽帧，切点全是模糊过渡帧 | `tmf_scene_cut` | 融合显式切点与帧间差分分数，每个场景在切点后 `key_offset` 处取关键帧 |
| 放大时间轴缩略图被拉伸 | `tmf_density_redraw` | 按像素/秒密度重抽，切点锚定 + 均匀网格；旧网格在 `min_gap` 内的帧标记 `reused` 复用缓存，格子像素宽恒定 |
| 拖动每帧发一次解码请求导致卡死 | `tmf_request_merge` / `RequestMerger` | trailing-edge 滚动窗口，窗口内只保留最新 seek，丢弃计数可观测 |
| 删除片段后缩略帧时间戳不平移、跳转错位 | `tmf_clip_shift` | ripple 平移：点项移除/平移，范围项裁剪，时长同步收缩 |
| 解码队列堆积 | `tmf_decode_queue` / `DecodeQueue` | 有界并发 + 有界挂起，同 key 挂起请求替换，溢出支持 `drop_oldest`/`reject` |

其余 9 个 `*_thumbframe` 函数提供加载、构建、渲染、校验、指标、审计、
降级、确定性、事件重放的完整生命周期。所有函数传入 `1` 即使用内置演示
数据，返回 JSON 可序列化的纯数据（可调用对象除外）。

## 运行

```bash
python -m pytest -q
```

契约测试 15 个 + 行为测试 19 个，全部通过。
