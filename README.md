# pairwise-cursor-pagination-shift

## 领域

应用开发

## 主题

游标分页与数据变更

## 说明

去重按稳定键、游标按位置快照、请求按游标串行。

## 目录

- `fullstack/__init__.py`
- `fullstack/cursorpaging.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_cursorpaging.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
