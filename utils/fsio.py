"""文件写入与记录锁。

- atomic_write_text：先写同目录临时文件再 os.replace，进程崩溃或断电时不会留下写了一半的 record.json；
- record_lock：同一条设计记录的“读 → 改 → 写”串行执行。阶段任务（线程池 / 事件循环）和采纳修订、移动项目等接口
  都会改同一份记录，不加锁时后写的会覆盖先写的（例如可执行用例刚写进去，又被并发的采纳修订用旧副本覆盖）。
"""
import os
import tempfile
import threading
from pathlib import Path
from typing import Dict, Union

_locks: Dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def atomic_write_text(path: Union[str, Path], text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def record_lock(key: str) -> threading.RLock:
    """按记录编号取一把可重入锁（同一线程里嵌套的读改写不会自己锁死自己）。"""
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.RLock()
        return lock
