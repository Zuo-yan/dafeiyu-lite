"""控制台离线检查的资源回收顺序，无需启动浏览器。"""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
import unittest

if __package__:
    from .console_browser import run_console_check
else:
    from console_browser import run_console_check


class ConsoleFixtureTests(unittest.TestCase):
    def test_pending_reader_finishes_before_database_cleanup(self):
        observed = []

        async def check(tmp):
            db = Path(tmp) / "fixture.db"
            loop = asyncio.get_running_loop()
            opened = asyncio.Event()
            cancelled = threading.Event()

            def read():
                with closing(sqlite3.connect(db)) as conn:
                    loop.call_soon_threadsafe(opened.set)
                    if cancelled.wait(timeout=5) and db.is_file():
                        observed.append((db, conn.execute("SELECT 1").fetchone()))

            async def request():
                try:
                    await asyncio.to_thread(read)
                finally:
                    cancelled.set()

            # 模拟关页时仍有一个请求在读数据库，直到事件循环关闭才取消请求。
            pending = asyncio.create_task(request())
            await asyncio.wait_for(opened.wait(), timeout=5)
            self.assertFalse(pending.done())

        run_console_check(check)
        self.assertEqual(len(observed), 1)
        db, row = observed[0]
        self.assertEqual(row, (1,))
        self.assertFalse(db.parent.exists())

    def test_failed_check_propagates_and_cleans_up(self):
        async def check(tmp):
            self.root = Path(tmp)
            (self.root / "fixture.db").touch()
            raise RuntimeError("console check failed")

        with self.assertRaisesRegex(RuntimeError, "console check failed"):
            run_console_check(check)
        self.assertFalse(self.root.exists())
