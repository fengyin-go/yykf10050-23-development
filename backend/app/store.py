"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Iterator

from app.seed import SEED_ROWS


def now_ts() -> str:
    """统一时间戳（UTC，ISO 格式），沿革与归档批次共用，测试可注入时钟。"""
    clock = CLOCK.get()
    return clock().isoformat()


CLOCK: ContextVar = ContextVar("workbench_clock", default=lambda: datetime.now(timezone.utc))


class _Txn:
    """可重入写事务：同一线程内嵌套进入时复用连接与模块快照，最外层统一提交。"""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.depth = 0
        # module -> 可写记录列表；单模块事务与跨模块事务共用同一份快照字典。
        self.snapshots: dict[str, list] = {}
        self.owner_modules: list[str] = []

    def ensure(self, modules: list[str]) -> dict[str, list]:
        for module in modules:
            if module not in self.snapshots:
                self.snapshots[module] = Store.read(self.db, module)
                self.owner_modules.append(module)
        return self.snapshots


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 事务上下文：存在即表示当前线程已持有写事务，嵌套进入只加深计数。
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def _transaction(self, modules: list[str]) -> Iterator[dict[str, list]]:
        txn = self.active.get()
        if txn is not None:
            # 嵌套事务：复用外层连接和快照，退出时不提交，由最外层负责。
            txn.depth += 1
            try:
                yield txn.ensure(modules)
            finally:
                txn.depth -= 1
            return

        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            txn = _Txn(db)
            txn.depth = 1
            token = self.active.set(txn)
            try:
                snapshot = txn.ensure(modules)
                yield snapshot
                db.executemany(
                    "UPDATE modules SET records=? WHERE name=?",
                    [
                        (json.dumps(txn.snapshots[module], ensure_ascii=False), module)
                        for module in txn.owner_modules
                    ],
                )
            finally:
                self.active.reset(token)

    @contextmanager
    def edit(self, module):
        with self._transaction([module]) as snapshot:
            yield snapshot[module]

    @contextmanager
    def standalone_edit(self, modules):
        """显式独立事务：即使当前线程已在事务中，也新开连接单独提交。

        用于可恢复归档这类需要「分步骤持久化断点」的流程——每个标签一个
        独立事务，后续步骤故障时前面已提交的标签和批次断点都不会回滚。
        """
        ordered = list(dict.fromkeys(modules))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = {module: self.read(db, module) for module in ordered}
            try:
                yield snapshot
                db.executemany(
                    "UPDATE modules SET records=? WHERE name=?",
                    [
                        (json.dumps(snapshot[module], ensure_ascii=False), module)
                        for module in ordered
                    ],
                )
            except Exception:
                db.rollback()
                raise

    @contextmanager
    def bulk_edit(self, modules):
        """跨模块单事务：多个模块在同一连接、同一快照内提交，要么全部生效要么全部回滚。

        已处于事务中时嵌套调用会并入外层事务，保证服务层任意组合都不会
        产生第二个写连接（SQLite 同库写锁不可重入）。
        """
        ordered = list(dict.fromkeys(modules))
        with self._transaction(ordered) as snapshot:
            yield snapshot

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        txn = self.active.get()
        if txn is not None and module in txn.snapshots:
            return txn.snapshots[module]
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
