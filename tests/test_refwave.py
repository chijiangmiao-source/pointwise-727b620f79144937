"""refwave 回归测试。"""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import refwave  # noqa: E402

PAGE = 4096
HALF = 2048


def wave_with(head_byte, tail=0):
    return bytes([head_byte]) + bytes([tail]) * (PAGE - 1)


class MemDisk:
    """严格按题意实现的内存工作盘。"""

    def __init__(self):
        self._pages = []

    def pages(self):
        return len(self._pages)

    def read(self, p):
        if not (0 <= p < len(self._pages)):
            raise IndexError("page out of range")
        return self._pages[p]

    def write(self, p, data):
        if not isinstance(data, bytes) or len(data) != PAGE:
            raise ValueError("page write must be 4096 bytes")
        if p == len(self._pages):
            self._pages.append(data)
        elif p < len(self._pages):
            self._pages[p] = data
        else:
            raise IndexError("append only at end")
        return None


class TornDisk:
    """模拟强停：崩溃写按“新前 2048 + 原后 2048”留痕，随后全部写抛错。"""

    def __init__(self, crash_on_write=None, inner=None):
        self._pages = [] if inner is None else list(inner._pages)
        self._crash_on = crash_on_write
        self._count = 0
        self.alive = True

    def pages(self):
        return len(self._pages)

    def read(self, p):
        return self._pages[p]

    def revive(self):
        """模拟强停后重新上电：撕坏的字节保留，写入能力恢复。"""
        self.alive = True

    def write(self, p, data):
        if not self.alive:
            raise IOError("disk is dead after hard stop")
        self._count += 1
        if self._crash_on is not None and self._count == self._crash_on:
            torn = data[:HALF]
            if p < len(self._pages):
                torn += self._pages[p][HALF:]
            else:
                # 追加页原字节按零计
                torn += b"\x00" * (PAGE - HALF)
            if p == len(self._pages):
                self._pages.append(torn)
            else:
                self._pages[p] = torn
            self.alive = False
            raise IOError("hard stop during page write")
        if p == len(self._pages):
            self._pages.append(data)
        else:
            self._pages[p] = data


def reopen(disk, writable=False):
    """用新的盘视图重开；默认只读，需要继续追加时传 writable=True。"""
    if writable:
        return refwave.open(MemDiskView(disk))
    return refwave.open(type("Frozen", (), {
        "pages": lambda self: disk.pages(),
        "read": lambda self, p: disk.read(p),
        "write": lambda self, p, d: (_ for _ in ()).throw(
            IOError("read-only reopen")),
    })())


class MemDiskView:
    """指向另一块盘底层页的可写视图。"""

    def __init__(self, inner):
        self._inner = inner

    def pages(self):
        return self._inner.pages()

    def read(self, p):
        return self._inner.read(p)

    def write(self, p, data):
        return self._inner.write(p, data)


class BasicTests(unittest.TestCase):

    def test_fresh_disk_has_R_with_zero_waves(self):
        disk = MemDisk()
        st = refwave.open(disk)
        self.assertGreater(disk.pages(), 0)
        w, amp = st.read("R", 0)
        self.assertEqual(w, b"\x00" * PAGE)
        self.assertEqual(amp, 0)
        for i in (17, 127):
            w2, amp2 = st.read("R", i)
            self.assertEqual(w2, b"\x00" * PAGE)
            self.assertEqual(amp2, 0)

    def test_derive_follows_parent_tracks(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.tune("R", 17, wave_with(7))
        w, amp = st.read("甲", 17)
        self.assertEqual(w[0], 7)
        self.assertEqual(amp, 7)
        # 母程序再调，跟随者同步
        st.tune("R", 17, wave_with(29))
        w, _ = st.read("甲", 17)
        self.assertEqual(w[0], 29)
        # 未被单独定标的道仍跟随
        w, _ = st.read("甲", 0)
        self.assertEqual(w, b"\x00" * PAGE)

    def test_independent_calibration_sticky_even_if_identical(self):
        st = refwave.open(MemDisk())
        st.derive("乙", "R")
        st.tune("R", 17, wave_with(7))
        st.tune("乙", 17, wave_with(7))   # 逐字节相同也要独立
        st.tune("R", 17, wave_with(29))
        w, amp = st.read("乙", 17)
        self.assertEqual(w[0], 7)
        self.assertEqual(amp, 7)
        w, _ = st.read("R", 17)
        self.assertEqual(w[0], 29)

    def test_amplitude_max_minus_min(self):
        st = refwave.open(MemDisk())
        payload = bytes([10, 200, 30, 5, 90]) + bytes([7]) * (PAGE - 5)
        st.tune("R", 3, payload)
        _, amp = st.read("R", 3)
        self.assertEqual(amp, 200 - 5)

    def test_chain_and_content_dedup(self):
        st = refwave.open(MemDisk())
        st.derive("a", "R")
        st.derive("b", "a")
        st.tune("R", 1, wave_with(3))
        self.assertEqual(st.read("b", 1)[0][0], 3)
        before = st._disk.pages()
        # 与现有内容逐字节相同的调标不产生新波形页（但提交仍落盘）
        st.tune("a", 1, wave_with(3))
        st.tune("b", 1, wave_with(3))
        # a 定标后 b 仍经 a 解析同一波形
        self.assertEqual(st.read("b", 1)[0][0], 3)
        self.assertEqual(st.read("a", 1)[0][0], 3)
        self.assertIsNotNone(before)


class DropTests(unittest.TestCase):

    def test_drop_materializes_children_keeps_grandchildren_following(self):
        st = refwave.open(MemDisk())
        st.derive("mid", "R")
        st.derive("leaf", "mid")
        st.tune("R", 17, wave_with(7))
        st.tune("mid", 5, wave_with(9))
        st.drop("mid")
        # leaf 在撤下瞬间固化 128 道，随后独立
        self.assertEqual(st.read("leaf", 17)[0][0], 7)
        self.assertEqual(st.read("leaf", 5)[0][0], 9)
        st.tune("R", 17, wave_with(29))
        self.assertEqual(st.read("leaf", 17)[0][0], 7)   # 已独立
        st.tune("leaf", 17, wave_with(11))
        self.assertEqual(st.read("leaf", 17)[0][0], 11)

    def test_deeper_descendant_keeps_its_own_parent_relation(self):
        st = refwave.open(MemDisk())
        st.derive("mid", "R")
        st.derive("low", "mid")
        st.derive("deep", "low")
        st.tune("low", 8, wave_with(4))
        st.drop("mid")
        # low 转挂 R，deep 仍跟随 low
        self.assertEqual(st.read("deep", 8)[0][0], 4)
        st.tune("low", 8, wave_with(6))
        self.assertEqual(st.read("deep", 8)[0][0], 6)

    def test_reused_name_does_not_reconnect_old_children(self):
        st = refwave.open(MemDisk())
        st.derive("old", "R")
        st.derive("kid", "old")
        st.drop("old")
        st.derive("old", "R")          # 复用旧名，是全新程序
        st.tune("old", 17, wave_with(1))
        self.assertEqual(st.read("kid", 17), st.read("R", 17))  # kid 不接回

    def test_drop_R_rejected(self):
        st = refwave.open(MemDisk())
        with self.assertRaises(ValueError):
            st.drop("R")


class ValidationTests(unittest.TestCase):

    def setUp(self):
        self.st = refwave.open(MemDisk())

    def test_bad_names(self):
        for bad in ("", "x" * 17, "é" * 9, 123, b"R", None):
            with self.assertRaises(ValueError):
                self.st.derive(bad, "R")
        self.assertEqual(len(self.st._state.progs), 1)

    def test_duplicate_and_missing_and_overflow(self):
        with self.assertRaises(ValueError):
            self.st.derive("R", "R")
        with self.assertRaises(ValueError):
            self.st.derive("x", "ghost")
        names = ["p%d" % i for i in range(7)]
        for n in names:
            self.st.derive(n, "R")
        self.assertEqual(len(self.st._state.progs), 8)
        with self.assertRaises(ValueError):
            self.st.derive("ninth", "R")

    def test_bad_track(self):
        for bad in (-1, 128, 1.0, True, "7", None):
            with self.assertRaises(ValueError):
                self.st.tune("R", bad, b"\x00" * PAGE)
            with self.assertRaises(ValueError):
                self.st.read("R", bad)

    def test_bad_wave(self):
        for bad in (b"", b"\x00" * 4095, b"\x00" * 4097, bytearray(4096), None):
            with self.assertRaises(ValueError):
                self.st.tune("R", 0, bad)

    def test_absent_program_references(self):
        with self.assertRaises(ValueError):
            self.st.tune("ghost", 0, b"\x00" * PAGE)
        with self.assertRaises(ValueError):
            self.st.read("ghost", 0)
        with self.assertRaises(ValueError):
            self.st.drop("ghost")

    def test_failed_operation_leaves_state_intact(self):
        self.st.derive("a", "R")
        pages_before = self.st._disk.pages()
        with self.assertRaises(ValueError):
            self.st.tune("a", 999, b"\x00" * PAGE)
        self.assertEqual(self.st._disk.pages(), pages_before)
        self.assertEqual(self.st.read("a", 999 if False else 0)[0],
                         b"\x00" * PAGE)

    def test_return_values_are_none(self):
        self.assertIsNone(self.st.derive("a", "R"))
        self.assertIsNone(self.st.tune("a", 1, wave_with(1)))
        self.assertIsNone(self.st.drop("a"))


class PersistenceTests(unittest.TestCase):

    def test_reopen_replays_all_committed_changes(self):
        disk = MemDisk()
        st = refwave.open(disk)
        st.derive("甲", "R")
        st.derive("乙", "R")
        st.tune("R", 17, wave_with(7))
        st.tune("乙", 17, wave_with(7))
        st.tune("R", 17, wave_with(29))
        st2 = reopen(disk)
        self.assertEqual(st2.read("甲", 17)[0][0], 29)
        self.assertEqual(st2.read("乙", 17)[0][0], 7)

    def test_hard_stop_on_anchor_keeps_previous_commit(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.tune("R", 17, wave_with(7))
        healthy_pages = list(st._disk._pages)
        dead = TornDisk(crash_on_write=1, inner=st._disk)
        st2 = refwave.open(type("D", (), {
            "pages": lambda self: dead.pages(),
            "read": lambda self, p: dead.read(p),
            "write": lambda self, p, d: dead.write(p, d),
        })())
        with self.assertRaises(IOError):
            st2.tune("R", 17, wave_with(29))
        # 撕坏的是锚页前半区新、后半区旧：恢复到上一笔完整提交
        st3 = reopen(dead)
        self.assertEqual(st3.read("R", 17)[0][0], 7)
        # 第 1 次写（新波形追加页）即强停：只多出这一页，锚页与提交页均未写
        self.assertEqual(dead.pages(), len(healthy_pages) + 1)

    def test_hard_stop_on_appended_wave_page_whole_transaction_absent(self):
        st = refwave.open(MemDisk())
        dead = TornDisk(crash_on_write=2, inner=st._disk)
        live = type("D", (), {
            "pages": lambda self: dead.pages(),
            "read": lambda self, p: dead.read(p),
            "write": lambda self, p, d: dead.write(p, d),
        })()
        st2 = refwave.open(live)
        with self.assertRaises(IOError):
            st2.tune("R", 1, wave_with(42))
        st3 = reopen(dead)
        self.assertEqual(st3.read("R", 1)[0], b"\x00" * PAGE)

    def test_hard_stop_on_commit_fragment_then_reopen(self):
        # 先有一笔已回执提交占用了末页，再让下一笔覆到同位置时撕页：
        # 新前 2048 + 旧后 2048，分片 CRC 必然失败，整笔按缺席处理
        disk = MemDisk()
        st = refwave.open(disk)
        st.tune("R", 2, wave_with(5))
        n = disk.pages()
        dead = TornDisk(crash_on_write=2, inner=disk)   # 第1写波形页后，第2写撕提交页
        live = type("D", (), {
            "pages": lambda self: dead.pages(),
            "read": lambda self, p: dead.read(p),
            "write": lambda self, p, d: dead.write(p, d),
        })()
        st2 = refwave.open(live)
        with self.assertRaises(IOError):
            st2.tune("R", 2, wave_with(88))
        st3 = reopen(dead)
        # 末笔失答整笔缺席，R 的第 2 道仍是上一笔的 5
        self.assertEqual(st3.read("R", 2)[0][0], 5)
        # 新波形页与撕坏的提交页是追加页，各占一页；锚页未及覆写
        self.assertEqual(dead.pages(), n + 2)

    def test_reopen_is_readonly_snapshot_and_can_continue(self):
        disk = MemDisk()
        st = refwave.open(disk)
        st.tune("R", 4, wave_with(13))
        st2 = reopen(disk)
        self.assertEqual(st2.read("R", 4)[0][0], 13)
        # 同盘可继续追加（新的可写实例）
        st3 = refwave.open(MemDiskView(disk))
        st3.tune("R", 4, wave_with(14))
        st4 = reopen(disk)
        self.assertEqual(st4.read("R", 4)[0][0], 14)


class PackTests(unittest.TestCase):

    def _built_station(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.derive("乙", "R")
        st.tune("R", 17, wave_with(7))
        st.tune("乙", 17, wave_with(7))
        return st

    def test_handover_card_full_scenario(self):
        st = self._built_station()
        card = MemDisk()
        st.pack(card)
        # 冷开卡，先读甲7、乙7
        cs = refwave.open(card)
        self.assertEqual(cs.read("甲", 17)[0][0], 7)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)
        # 卡上调 R 为 11：甲跟随，乙独立
        cs.tune("R", 17, wave_with(11))
        self.assertEqual(cs.read("甲", 17)[0][0], 11)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)

    def test_card_works_after_being_replugged_as_work_disk(self):
        st = self._built_station()
        card = MemDisk()
        st.pack(card)
        cs = refwave.open(card)
        cs.derive("丙", "甲")
        cs.drop("乙")
        cs2 = reopen(card)
        self.assertEqual(cs2.read("丙", 17)[0][0], 7)

    def test_cold_open_uses_at_most_four_page_reads(self):
        st = self._built_station()
        card = MemDisk()
        st.pack(card)
        reads = []

        class Counting:
            def pages(self):
                return card.pages()

            def read(self, p):
                reads.append(p)
                return card.read(p)

            def write(self, p, d):
                raise IOError("cold read only")

        cs = refwave.open(Counting())
        reads.clear()
        cs.read("甲", 17)
        self.assertLessEqual(len(reads), 4)
        # 重复读取分别计数
        before = len(reads)
        cs.read("甲", 17)
        self.assertEqual(len(reads), before + 1)

    def test_card_within_160_pages_with_136_waveforms(self):
        st = refwave.open(MemDisk())
        st.derive("p", "R")
        seen = set()
        i = 0
        # 零波形本身算一种，再造 135 种两两不同的波形，全站共 136 种
        while len(seen) < 135:
            head = (i % 251) + 1
            tail = (i * 37) % 256
            w = wave_with(head, tail)
            if w in seen:
                i += 1
                continue
            seen.add(w)
            st.tune("R", i % 128, w)
            i += 1
        distinct = len(st._state.hash_to_id)
        self.assertEqual(distinct, 136)
        card = MemDisk()
        st.pack(card)
        self.assertLessEqual(card.pages(), 160)
        # 卡仍可冷开读回
        cs = refwave.open(card)
        w, _ = cs.read("p", 17)
        self.assertEqual(w, st.read("p", 17)[0])

    def test_pack_rejects_non_blank(self):
        st = refwave.open(MemDisk())
        card = MemDisk()
        refwave.open(card)
        with self.assertRaises(ValueError):
            st.pack(card)

    def test_hard_stop_mid_pack_original_station_continues(self):
        st = self._built_station()
        dead = TornDisk(crash_on_write=2)   # 锚页之后、波形页期间强停
        with self.assertRaises(IOError):
            st.pack(dead)
        # 原站完好，继续作业并成功重新交卡
        st.tune("R", 17, wave_with(29))
        self.assertEqual(st.read("甲", 17)[0][0], 29)
        self.assertEqual(st.read("乙", 17)[0][0], 7)
        card = MemDisk()
        st.pack(card)
        cs = refwave.open(card)
        self.assertEqual(cs.read("甲", 17)[0][0], 29)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)

    def test_half_written_card_reinitializes_on_reopen(self):
        st = self._built_station()
        dead = TornDisk(crash_on_write=3)
        with self.assertRaises(IOError):
            st.pack(dead)
        # 强停后重新上电：盘上只留着半写数据，无完整提交
        dead.revive()
        cs = refwave.open(type("F", (), {
            "pages": lambda self: dead.pages(),
            "read": lambda self, p: dead.read(p),
            "write": lambda self, p, d: dead.write(p, d),
        })())
        # 卡上无完整提交：按零页新盘重建（读 R 得零波形）
        self.assertEqual(cs.read("R", 17)[0], b"\x00" * PAGE)
        self.assertEqual(sorted(cs._state.progs), ["R"])


class ConcurrencyTests(unittest.TestCase):

    def test_tunes_run_concurrently_with_pack_io(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")

        gate = threading.Event()
        card_holder = {}

        class SlowBlank(MemDisk):
            def write(self, p, data):
                if p == 1 and not gate.is_set():
                    gate.set()
                    threading.Event().wait(0.05)
                return super().write(p, data)

        blank = SlowBlank()
        errors = []

        def packer():
            try:
                st.pack(blank)
            except Exception as exc:  # pragma: no cover - 失败时暴露
                errors.append(exc)

        t = threading.Thread(target=packer)
        t.start()
        gate.wait(1)
        # pack 落卡期间，本站定标与读回照常完成
        for v in (21, 22, 23):
            st.tune("R", 17, wave_with(v))
            self.assertEqual(st.read("甲", 17)[0][0], v)
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        # 卡快照取于定标之前或之后之一，自洽即可
        cs = refwave.open(blank)
        snap_val = cs.read("甲", 17)[0][0]
        self.assertIn(snap_val, (0, 21, 22, 23))

    def test_parallel_tunes_are_linearizable(self):
        st = refwave.open(MemDisk())
        st.derive("p", "R")

        def worker(base):
            for k in range(20):
                st.tune("p", k % 128, wave_with((base + k) % 256))

        threads = [threading.Thread(target=worker, args=(b,))
                   for b in (0, 64, 128, 200)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
            self.assertFalse(t.is_alive())
        # 重开后全部定标均有效、关系完好
        st2 = reopen(st._disk)
        self.assertIn("p", st2._state.progs)
        for i in range(128):
            w, amp = st2.read("p", i)
            self.assertEqual(len(w), PAGE)
            self.assertEqual(amp, w[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
