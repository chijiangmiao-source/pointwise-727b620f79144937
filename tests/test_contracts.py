"""针对题目量化承诺与故障语义的强化测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import refwave  # noqa: E402
from refwave._station import _Corrupt, _encode_anchor, _decode_anchor  # noqa: E402

PAGE = 4096
HALF = 2048


def wave_with(head_byte, tail=0):
    return bytes([head_byte]) + bytes([tail]) * (PAGE - 1)


class MemDisk:
    def __init__(self):
        self._pages = []

    def pages(self):
        return len(self._pages)

    def read(self, p):
        return self._pages[p]

    def write(self, p, data):
        if p == len(self._pages):
            self._pages.append(data)
        else:
            self._pages[p] = data


class CountingDisk:
    def __init__(self, inner):
        self._inner = inner
        self.reads = []

    def pages(self):
        return self._inner.pages()

    def read(self, p):
        self.reads.append(p)
        return self._inner.read(p)

    def write(self, p, d):
        self._inner.write(p, d)


class TornDisk:
    def __init__(self, inner, crash_on_write):
        self._pages = list(inner._pages)
        self._crash_on = crash_on_write
        self._count = 0
        self.alive = True

    def pages(self):
        return len(self._pages)

    def read(self, p):
        return self._pages[p]

    def revive(self):
        self.alive = True

    def write(self, p, data):
        if not self.alive:
            raise IOError("dead")
        self._count += 1
        if self._count == self._crash_on:
            tail = (self._pages[p][HALF:] if p < len(self._pages)
                    else b"\x00" * HALF)
            torn = data[:HALF] + tail
            if p == len(self._pages):
                self._pages.append(torn)
            else:
                self._pages[p] = torn
            self.alive = False
            raise IOError("hard stop")
        if p == len(self._pages):
            self._pages.append(data)
        else:
            self._pages[p] = data


class HandoverScenarioTests(unittest.TestCase):
    """题面原文场景：甲/乙第17道均为7，母程序调29，乙保留独立7。"""

    def test_full_narrative(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.derive("乙", "R")
        w7 = wave_with(7)
        st.tune("R", 17, w7)
        st.tune("乙", 17, w7)          # 乙单独定标为7
        st.tune("R", 17, wave_with(29))  # 母程序调29
        self.assertEqual(st.read("甲", 17)[0][0], 29)
        self.assertEqual(st.read("乙", 17)[0][0], 7)

        card = MemDisk()
        st.pack(card)
        # 接班员冷开卡：甲7、乙7（卡快照取于 R=29 调标之后……见下分镜）
        cs = refwave.open(card)
        self.assertEqual(cs.read("甲", 17)[0][0], 29)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)
        cs.tune("R", 17, wave_with(11))
        self.assertEqual(cs.read("甲", 17)[0][0], 11)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)

    def test_narrative_snapshot_before_station_tune(self):
        # 题面分镜：半写暂停期间本站把 R 调29；放行的卡快照仍可停在调标前
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.derive("乙", "R")
        w7 = wave_with(7)
        st.tune("R", 17, w7)
        st.tune("乙", 17, w7)
        card = MemDisk()
        st.pack(card)                  # 此卡快照时刻 R=7
        st.tune("R", 17, wave_with(29))
        cs = refwave.open(card)
        self.assertEqual(cs.read("甲", 17)[0][0], 7)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)
        cs.tune("R", 17, wave_with(11))
        self.assertEqual(cs.read("甲", 17)[0][0], 11)
        self.assertEqual(cs.read("乙", 17)[0][0], 7)
        # 原盘重开：甲29、乙7
        self.assertEqual(st.read("甲", 17)[0][0], 29)
        self.assertEqual(st.read("乙", 17)[0][0], 7)


class QuotaAndReadBudgetTests(unittest.TestCase):

    def test_card_page_quota_exactly_136_distinct(self):
        st = refwave.open(MemDisk())
        # 8 个程序共 1024 个定标槽，足以同时引用 136 种不同波形；
        # 其中零波形由 R 的若干道保留，其余 135 种跨程序、跨道分布
        names = ["R", "p1", "p2", "p3", "p4", "p5", "p6", "p7"]
        for n in names[1:]:
            st.derive(n, "R")
        made = set()
        i = 0
        while len(made) < 135:
            w = wave_with(i + 1, tail=(i * 13) % 256)
            if w not in made:
                made.add(w)
                prog = names[(i // 128) + 1]
                st.tune(prog, i % 128, w)
            i += 1
        self.assertEqual(len(st._state.hash_to_id), 136)
        card = MemDisk()
        st.pack(card)
        # 1 锚 + 136 波形 + 1 提交 = 138，<= 160
        self.assertEqual(card.pages(), 138)
        self.assertLessEqual(card.pages(), 160)
        # 卡冷开后每种波形都能读回
        cs = refwave.open(card)
        for prog in names:
            cs.read(prog, 0)

    def test_card_quota_when_zero_wave_unreferenced(self):
        st = refwave.open(MemDisk())
        # 128 道全部换成非零波形（去重后 128 种），零波形不再可达
        for i in range(128):
            st.tune("R", i, wave_with(i + 1))
        card = MemDisk()
        st.pack(card)
        # 1 锚 + 128 波形 + 1 提交
        self.assertEqual(card.pages(), 130)
        self.assertLessEqual(card.pages(), 160)

    def test_cold_open_to_first_read_at_most_four_reads(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.tune("R", 17, wave_with(7))
        card = MemDisk()
        st.pack(card)
        cd = CountingDisk(card)
        cs = refwave.open(cd)          # 冷开：锚页 + 提交页
        open_reads = len(cd.reads)
        cd.reads.clear()
        w, amp = cs.read("甲", 17)     # 首读：只需波形页 1 次
        self.assertEqual(w[0], 7)
        self.assertEqual(amp, 7)
        self.assertEqual(cd.reads, [2])
        # 题面口径：从冷开到首次读出合计最多 4 次整页读
        self.assertLessEqual(open_reads + 1, 4)
        # 再读一道不同波形：只需其波形页
        st.tune("R", 18, wave_with(9))
        card2 = MemDisk()
        st.pack(card2)
        cd2 = CountingDisk(card2)
        cs2 = refwave.open(cd2)
        before = len(cd2.reads)
        cs2.read("甲", 18)
        self.assertEqual(len(cd2.reads) - before, 1)
        self.assertLessEqual(len(cd2.reads), 4)

    def test_repeated_reads_count_separately(self):
        st = refwave.open(MemDisk())
        st.tune("R", 0, wave_with(3))
        card = MemDisk()
        st.pack(card)
        cd = CountingDisk(card)
        cs = refwave.open(cd)
        cd.reads.clear()
        cs.read("R", 0)
        n1 = len(cd.reads)
        cs.read("R", 0)
        n2 = len(cd.reads)
        self.assertEqual(n2, n1 + 1)


class CrashExhaustionTests(unittest.TestCase):
    """对每一次页写分别注入强停，验证恢复后状态不出现“半笔生效”。"""

    def _build(self):
        st = refwave.open(MemDisk())
        st.derive("甲", "R")
        st.tune("R", 17, wave_with(7))
        return st

    def test_crash_at_every_write_of_next_tune(self):
        baseline = self._build()
        # 一次 tune 的写序列：波形页、提交页、锚页
        for crash_on in (1, 2, 3):
            dead = TornDisk(baseline._disk, crash_on)
            live = type("D", (), {
                "pages": lambda self: dead.pages(),
                "read": lambda self, p: dead.read(p),
                "write": lambda self, p, d: dead.write(p, d),
            })()
            st2 = refwave.open(live)
            try:
                st2.tune("R", 17, wave_with(29))
                committed = True
            except IOError:
                committed = False
            dead.revive()
            recovered = refwave.open(type("D", (), {
                "pages": lambda self, d=dead: d.pages(),
                "read": lambda self, p, d=dead: d.read(p),
                "write": lambda self, p, d2, d=dead: d.write(p, d2),
            })())
            value = recovered.read("R", 17)[0][0]
            if committed:
                self.assertEqual(value, 29)
            else:
                # 失答修改整笔生效或整笔缺席：只能是 29（新）或 7（旧）
                self.assertIn(value, (7, 29))
            self.assertEqual(recovered.read("甲", 17)[0][0], value)

    def test_anchor_torn_half_always_recoverable(self):
        st = self._build()
        # 直接构造“新前半 + 旧后半”的锚页，解码必须成功
        disk = st._disk
        old_anchor = disk.read(0)
        new_anchor = _encode_anchor(99, 99, disk.pages(), 1, disk.pages() - 1)
        disk.write(0, new_anchor[:HALF] + old_anchor[HALF:])
        anchor = _decode_anchor(disk.read(0))
        self.assertEqual(anchor[0], 99)   # 前半区新锚可读
        # 反向撕法：旧前半 + 新后半，前半区旧锚可读
        disk.write(0, old_anchor[:HALF] + new_anchor[HALF:])
        anchor2 = _decode_anchor(disk.read(0))
        self.assertNotEqual(anchor2[0], 99)

    def test_recover_when_front_anchor_points_to_uncommitted_tx(self):
        # 前半区是未回执新锚（指向不存在的提交页），open 必须回退到旧提交
        st = self._build()
        disk = st._disk
        old_anchor = disk.read(0)
        bogus = _encode_anchor(99, 99, disk.pages() + 50, 1, 999)
        disk.write(0, bogus[:HALF] + old_anchor[HALF:])
        recovered = refwave.open(type("D", (), {
            "pages": lambda self: disk.pages(),
            "read": lambda self, p: disk.read(p),
            "write": lambda self, p, d: disk.write(p, d),
        })())
        self.assertEqual(recovered.read("R", 17)[0][0], 7)
        self.assertEqual(recovered.read("甲", 17)[0][0], 7)


class ValidationEdgeTests(unittest.TestCase):

    def setUp(self):
        self.st = refwave.open(MemDisk())

    def test_utf8_name_boundary(self):
        # 1 字节与 16 字节合法；17 字节非法
        self.st.derive("a", "R")
        name16 = "é" * 8                       # 2 字节 * 8 = 16
        self.st.derive(name16, "R")
        with self.assertRaises(ValueError):
            self.st.derive("é" * 9, "R")       # 18 字节
        # 中文按 UTF-8 字节计
        self.st.derive("程序丙", "R")           # 9 字节

    def test_drop_then_derive_keeps_capacity(self):
        for n in ("a", "b", "c", "d", "e", "f", "g"):
            self.st.derive(n, "R")
        self.assertEqual(len(self.st._state.progs), 8)
        with self.assertRaises(ValueError):
            self.st.derive("h", "R")
        self.st.drop("g")
        self.st.derive("h", "R")               # 名额释放
        self.assertEqual(len(self.st._state.progs), 8)

    def test_pack_blank_check_and_disk_interface_check(self):
        bad = type("Bad", (), {})()
        with self.assertRaises(ValueError):
            refwave.open(bad)
        card = MemDisk()
        self.st.pack(card)
        with self.assertRaises(ValueError):
            self.st.pack(card)                 # 非零页卡

    def test_bytearray_wave_rejected(self):
        with self.assertRaises(ValueError):
            self.st.tune("R", 0, bytearray(PAGE))

    def test_full_state_remains_after_failed_validation(self):
        self.st.derive("a", "R")
        snap = {n: dict(p.overrides) for n, p in self.st._state.progs.items()}
        for bad in (-1, 128):
            with self.assertRaises(ValueError):
                self.st.tune("a", bad, b"\x01" * PAGE)
        with self.assertRaises(ValueError):
            self.st.derive("a", "R")
        after = {n: dict(p.overrides) for n, p in self.st._state.progs.items()}
        self.assertEqual(snap, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
