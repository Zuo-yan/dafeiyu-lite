import time
import unittest

from dafeiyu_lite.context_policy import WindowTiming, recall_budget
from dafeiyu_lite.backends.agy_acp import AgyAcpBackend
from dafeiyu_lite.backends.window import SessionMeta
from dafeiyu_lite.config import AppConfig


def example(text, **options):
    settings = dict(items=8, chars=480, adaptive=True, trivial=False, rich_input=False, pressure=False)
    return recall_budget(text, **{**settings, **options})


class AdaptiveContext(unittest.TestCase):
    def test_budget(self):
        self.assertEqual(example("在吗", trivial=True).items, 0)
        self.assertEqual(example("奶茶喝不喝").items, 3)
        self.assertEqual(example("今天打算去海边捡贝壳").chars, 360)
        self.assertEqual(example("今天打算去海边捡贝壳", pressure=True).chars, 240)
        for text in ("之前的原话呢", "这次换成燕麦", "我花生过敏", "记住我喜欢花"):
            self.assertEqual(example(text, pressure=True).chars, 480)
        self.assertEqual(example("图", rich_input=True).mode, "detail")
        self.assertEqual(example("奶茶", adaptive=False).items, 8)
        self.assertEqual(example("继续", items=1).sonnets, 1)

    def test_timing_filters_outliers_expiry_and_model_changes(self):
        timing = WindowTiming()
        base = dict(stage="draft", mode="delta", ok=True, chars=120)
        for ms in (175, 183, 146, 4000, 200, 160):
            timing.observe("m", dict(base, first_text_ms=ms), now=1)
        before = list(timing.recent)
        for extra in (dict(images=1), dict(chars=1000), dict(stage="rewrite"), dict(ok=False),
                      dict(mode="full"), dict(first_text_ms=None)):
            timing.observe("m", {**base, "first_text_ms": 3000, **extra}, now=2)
        self.assertEqual(timing.recent, before)
        self.assertFalse(timing.slowing("m", now=3))
        for ms in (1400, 1800):
            timing.observe("m", dict(base, first_text_ms=ms), now=4)
        self.assertTrue(timing.slowing("m", now=5))
        self.assertFalse(timing.slowing("other", now=5))
        self.assertFalse(timing.slowing("m", now=1805))
        timing.observe("other", dict(base, first_text_ms=100), now=5)
        self.assertEqual(timing.baseline, [100])

    def test_require_window_pressure_and_preserve_images(self):
        backend = AgyAcpBackend(AppConfig())
        meta = SessionMeta("local", "model", turns_in_window=8)
        backend._session_meta["test"] = meta
        for ms in (130, 150, 140, 1700, 2400, 2000):
            backend.observe_draft("test", "model", dict(stage="draft", mode="delta", ok=True,
                                                      chars=120, first_text_ms=ms))
        def due():
            return backend.should_rotate_early("test", "model", max_turns=25, max_tokens=30000)
        self.assertFalse(due())
        meta.tokens = 16000
        self.assertTrue(due())
        meta.last_image_at = time.time()
        self.assertFalse(due())
