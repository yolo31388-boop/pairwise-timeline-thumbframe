# pairwise-timeline-thumbframe

## 领域

应用开发

## 主题

时间轴缩略帧与拖动预览

## 说明

抽帧按场景切点、缩放按密度重抽、解码按队列限流。

## 目录

- `desktop/__init__.py`
- `desktop/thumbframe.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_thumbframe.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
