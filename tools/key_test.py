# -*- coding: utf-8 -*-
"""
按键电平检测（最简单的一版，只看按下和松开分别是高还是低）
================================================================
用法：
    1. 在 Thonny 里打开本文件，点运行
    2. 按屏幕提示操作：先松开，再按住
    3. 看最后的结论

不需要改任何别的代码，也不会联网。
"""

import time

from machine import Pin

BUTTON_PIN = 7          # 按键 OUT 接的引脚
SAMPLE_MS = 3000        # 每个阶段观察 3 秒


def show(pin, label):
    """在 label 阶段观察 SAMPLE_MS 毫秒，返回统计结果"""
    print("\n" + "-" * 50)
    print(">>> 请【%s】按键，" % label)
    print("-" * 50)
    input("    准备好后按回车开始...")

    c0 = c1 = 0
    last = None
    changes = 0
    start = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), start) < SAMPLE_MS:
        v = pin.value()
        if v == 0:
            c0 += 1
        else:
            c1 += 1
        if last is not None and v != last:
            changes += 1
        last = v
        time.sleep_ms(20)

    total = c0 + c1
    if c0 == total:
        desc = "一直是低电平（0）"
    elif c1 == total:
        desc = "一直是高电平（1）"
    else:
        desc = "在高低之间跳动（0 有%d次 / 1 有%d次）" % (c0, c1)

    print("    结果：%s" % desc)
    print("    电平变化次数：%d" % changes)
    return {"c0": c0, "c1": c1, "total": total, "changes": changes}


def main():
    print("=" * 50)
    print(" 按键电平检测")
    print("=" * 50)
    print(" 引脚：GPIO%d" % BUTTON_PIN)
    print(" 每次观察 %d 秒" % (SAMPLE_MS // 1000))

    # 用上拉模式：如果接线正常且模块供电，松开应为 1
    pin = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)
    time.sleep_ms(100)

    rel = show(pin, "松开")
    prs = show(pin, "按住不放")

    print("\n" + "=" * 50)
    print(" 结论")
    print("=" * 50)
    print(" 松开时：%s" % ("低" if rel["c1"] == 0 else ("高" if rel["c0"] == 0 else "跳动")))
    print(" 按住时：%s" % ("低" if prs["c1"] == 0 else ("高" if prs["c0"] == 0 else "跳动")))

    r_low = rel["c1"] == 0
    p_low = prs["c1"] == 0
    r_high = rel["c0"] == 0
    p_high = prs["c0"] == 0

    print()
    if r_high and p_low:
        print(" ✅ 正常！松开=高，按下=低（标准接法 A：一端接 GND）")
        print("    → 主程序可直接用，无需修改")
    elif r_low and p_high:
        print(" ✅ 正常！松开=低，按下=高（接法 B：一端接 3V3，模块极性相反）")
        print("    → 主程序已支持自动识别，无需修改")
    elif r_low and p_low:
        print(" ❌ 松开和按住【都是低电平】——按键完全没反应")
        print("    最可能的原因（按可能性排序）：")
        print("    1) 模块【VCC 没接】→ 上拉电阻没电源，OUT 恒被拉低 ★最可能")
        print("       请把模块 VCC 接到 ESP32-C3 的 3.3V")
        print("    2) OUT 接错脚了（实际不是 GPIO%d）" % BUTTON_PIN)
        print("       请跑 button_check.py 选 2 扫描引脚")
        print("    3) 杜邦线断/虚接，或引脚被短接到 GND")
        print("\n    快速验证：把 GPIO%d 用线直接短接到 3.3V 再跑一次" % BUTTON_PIN)
        print("      - 若变成高 → 引脚完好，问题在模块供电/接线")
        print("      - 若仍是低 → 引脚被硬接地或接错脚")
    elif r_high and p_high:
        print(" ❌ 松开和按住【都是高电平】——按键按下时没有把电平拉低")
        print("    可能原因：")
        print("    1) 模块 OUT 没接到 GPIO%d（接错脚）" % BUTTON_PIN)
        print("    2) 杜邦线在 OUT 那一端没插好（只插了 VCC/GND）")
        print("    3) 按键开关损坏（可测：按下时 OUT 与 GND 应导通）")
    else:
        print(" ⚠ 电平在跳动，不稳定")
        print("    说明引脚浮空。请检查 OUT 是否接稳、模块是否供电（VCC→3.3V）")

    # 附加诊断：切换内部电阻，判断引脚是否浮空
    print("\n" + "=" * 50)
    print(" 附加诊断：判断引脚是否浮空")
    print("=" * 50)
    print(" ⚠ 这一段必须在【完全松开、手离开按键】的状态下做，")
    print("   否则模块会把引脚拉低，读数就失去意义。")
    print(" 请确认手已离开按键，然后按回车...")
    input()

    p_up = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)
    time.sleep_ms(50)
    v_up = p_up.value()
    p_dn = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_DOWN)
    time.sleep_ms(50)
    v_dn = p_dn.value()
    p_nn = Pin(BUTTON_PIN, Pin.IN)
    time.sleep_ms(50)
    v_nn = p_nn.value()

    print("\n  内部上拉时读数：%d" % v_up)
    print("  内部下拉时读数：%d" % v_dn)
    print("  不用电阻时读数：%d" % v_nn)
    print()

    if v_up == 1 and v_dn == 0:
        print(" ✅ 引脚能正常跟随内部电阻 → 引脚本身完好，没被短路")
        print("    所以问题一定在【按键模块那一侧】：")
        print("    要么模块没接 VCC（没供电），要么 OUT 没真正接通")
    elif v_up == 0 and v_dn == 0:
        print(" ❌ 上拉也拉不高（上拉=0，下拉=0）")
        print("    → 引脚被【硬接地】：检查是否有杜邦线把 GPIO%d 误插到 GND" % BUTTON_PIN)
    elif v_up == 1 and v_dn == 1:
        print(" ❌ 下拉也拉不低（上拉=1，下拉=1）")
        print("    → 引脚被【硬接 3.3V】：检查接线")
    else:
        print(" ！读数不一致，引脚可能浮空或接触不良")

    print("\n" + "=" * 50)
    print(" 检测结束，请把上面结果发给我")
    print("=" * 50)


main()
