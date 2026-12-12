"""refwave —— 探伤站波形定标与交班卡库。

典型用法::

    import refwave

    station = refwave.open(work_disk)        # 零页新盘自动初始化
    station.derive("甲", "R")                 # 派生新程序，跟随母程序
    station.tune("乙", 17, wave_7)            # 单独定标一道
    wave, amplitude = station.read("甲", 17)  # 读回完整波形与幅值
    station.drop("乙")                        # 撤下程序，子程序固化独立
    station.pack(blank_card)                  # 交付交班卡
    next_shift = refwave.open(blank_card)     # 拔卡后开站继续作业

所有成功的派生、定标、撤下与交卡均返回 None；非法操作抛 ValueError。
"""

from ._station import Station, open

__all__ = ["Station", "open"]
__version__ = "1.0.0"
