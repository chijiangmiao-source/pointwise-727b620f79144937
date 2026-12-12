"""refwave 交班场景演示：覆盖题面分镜、强停恢复与并发交卡。

运行：python3 demo/handover_demo.py
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import refwave  # noqa: E402

PAGE = 4096
HALF = 2048


def wave(head):
    return bytes([head]) + b"\x00" * (PAGE - 1)


class MemDisk:
    """题面磁盘接口的内存实现：整页读、整页覆盖/追加，返回即持久。"""

    def __init__(self, label):
        self.label = label
        self._pages = []

    def pages(self):
        return len(self._pages)

    def read(self, p):
        return self._pages[p]

    def write(self, p, data):
        assert len(data) == PAGE
        if p == len(self._pages):
            self._pages.append(data)
        elif p < len(self._pages):
            self._pages[p] = data
        else:
            raise IndexError("append only at end")


class CrashDisk:
    """在指定写次数强停：在写页留下新前 2048 + 原后 2048，之后写抛错。"""

    def __init__(self, crash_on):
        self._pages = []
        self._crash_on = crash_on
        self._count = 0
        self.alive = True

    def pages(self):
        return len(self._pages)

    def read(self, p):
        return self._pages[p]

    def write(self, p, data):
        if not self.alive:
            raise IOError("盘已强停")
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
            raise IOError("强停：第 %d 次页写只完成前半页" % self._count)
        if p == len(self._pages):
            self._pages.append(data)
        else:
            self._pages[p] = data

    def revive(self):
        self.alive = True


def headline(text):
    print("\n" + "=" * 64)
    print(text)
    print("=" * 64)


def main():
    headline("分镜一：交班站定标（甲跟随 R，乙单独保留 7）")
    work = MemDisk("工作盘")
    st = refwave.open(work)
    st.derive("甲", "R")
    st.derive("乙", "R")
    st.tune("R", 17, wave(7))
    st.tune("乙", 17, wave(7))       # 与 R 逐字节相同，乙仍独立
    st.tune("R", 17, wave(29))       # 母程序改 29
    print("母程序 R 调到 29 后：")
    print("  甲第17道 =", st.read("甲", 17)[0][0], "（跟随母程序）")
    print("  乙第17道 =", st.read("乙", 17)[0][0], "（独立定标保留）")
    assert st.read("甲", 17)[0][0] == 29
    assert st.read("乙", 17)[0][0] == 7

    headline("分镜二：交卡半写时强停，原盘重开必须甲29 / 乙7")
    crash_card = CrashDisk(crash_on=3)
    try:
        st.pack(crash_card)
    except IOError as exc:
        print("交卡中断：", exc)
    crash_card.revive()
    reopened = refwave.open(crash_card)
    print("半写卡重开（无完整提交，按零页新盘重建），R 第17道 =",
          reopened.read("R", 17)[0][0])
    st_again = refwave.open(MemDiskView(work))
    print("原工作盘重开：甲 =", st_again.read("甲", 17)[0][0],
          " 乙 =", st_again.read("乙", 17)[0][0])
    assert st_again.read("甲", 17)[0][0] == 29
    assert st_again.read("乙", 17)[0][0] == 7

    headline("分镜三：放行交卡，接班员冷开读卡继续作业")
    # 精确复刻题面：交卡时刻 R 第17道仍是 7（甲跟随为 7、乙独立为 7）
    handover = MemDisk("交班卡")
    st.tune("R", 17, wave(7))
    st.pack(handover)
    print("交班卡占用页数：%d（配额 160）" % handover.pages())
    assert handover.pages() <= 160
    # 交卡完成后本站再把 R 调为 29，不影响已拔离的卡
    st.tune("R", 17, wave(29))
    assert st.read("甲", 17)[0][0] == 29
    next_shift = refwave.open(handover)
    print("接班员先读：甲 =", next_shift.read("甲", 17)[0][0],
          " 乙 =", next_shift.read("乙", 17)[0][0])
    assert (next_shift.read("甲", 17)[0][0],
            next_shift.read("乙", 17)[0][0]) == (7, 7)
    next_shift.tune("R", 17, wave(11))
    print("卡上把 R 调为 11 后：甲 =", next_shift.read("甲", 17)[0][0],
          " 乙 =", next_shift.read("乙", 17)[0][0])
    assert next_shift.read("甲", 17)[0][0] == 11
    assert next_shift.read("乙", 17)[0][0] == 7

    headline("分镜四：冷开到首读的整页读次数（限额 4 次）")

    class Counting:
        def __init__(self, inner):
            self.inner = inner
            self.n = 0

        def pages(self):
            return self.inner.pages()

        def read(self, p):
            self.n += 1
            return self.inner.read(p)

        def write(self, p, d):
            self.inner.write(p, d)

    counting = Counting(handover)
    cs = refwave.open(counting)
    at_open = counting.n
    cs.read("甲", 17)
    print("冷开整页读 %d 次 + 首读整页读 %d 次 = 合计 %d 次（<=4）"
          % (at_open, counting.n - at_open, counting.n))
    assert counting.n <= 4

    headline("分镜五：交卡落盘期间，本站并发定标不中断")
    gate = threading.Event()

    class SlowBlank(MemDisk):
        def write(self, p, data):
            if p == 1 and not gate.is_set():
                gate.set()
                threading.Event().wait(0.05)
            return super().write(p, data)

    blank = SlowBlank("慢速卡")
    t = threading.Thread(target=st.pack, args=(blank,))
    t.start()
    gate.wait(1)
    for value in (31, 32, 33):
        st.tune("R", 17, wave(value))
        assert st.read("甲", 17)[0][0] == value
    t.join(2)
    print("落卡期间完成 3 次定标并即时读回；交卡线程已结束：", not t.is_alive())

    headline("分镜六：撤下程序后，直接子程序固化独立、孙程序继续跟随")
    st.derive("mid", "R")
    st.derive("leaf", "mid")
    st.tune("mid", 9, wave(4))
    st.drop("mid")
    st.tune("R", 9, wave(99))
    print("mid 撤下、R 第9道改 99 后，leaf 第9道 =",
          st.read("leaf", 9)[0][0], "（撤下瞬间固化为 4）")
    assert st.read("leaf", 9)[0][0] == 4

    print("\n全部演示断言通过。")


class MemDiskView:
    def __init__(self, inner):
        self._inner = inner

    def pages(self):
        return self._inner.pages()

    def read(self, p):
        return self._inner.read(p)

    def write(self, p, d):
        self._inner.write(p, d)


if __name__ == "__main__":
    main()
