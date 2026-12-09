# -*- coding: utf-8 -*-
"""
按键诊断脚本（在 Thonny 里运行）
================================================================
解决现象：「没按按键，程序却说是已按下」

原理速查：
  一个按键只有两种合法接线
    A. 按键一端接 GND，用内部/外部【上拉】 → 松开读 1，按下读 0
    B. 按键一端接 3V3，用内部/外部【下拉】 → 松开读 0，按下读 1
  如果【没有任何上拉/下拉】，引脚就是"浮空"的，读数随机乱跳，
  经常表现为恒为 0 或恒为 1 —— 这就是"没按却说按了"的典型原因。

本脚本会：
  1. 分别用 上拉 / 下拉 / 无电阻 读同一个引脚，对比结果 → 判断是否浮空
  2. 扫描各个 GPIO，找出真正接了按键的那个脚 → 判断是否接错脚
  3. 给出明确的修改结论

运行后请按提示配合操作（松开 / 按住）。
"""

import time

from machine import Pin

# 你现在代码里用的引脚
BUTTON_PIN = 7

# 扫描候选引脚（避开 ESP32-C3 的危险脚）
#   18/19 = USB D-/D+，11~17 = 内部 SPI Flash，接了必崩，绝对不能扫
CANDIDATES = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 20, 21]


def read_pin(pin_no, mode, samples=40, interval_ms=5):
    """按指定模式读引脚，返回 (0的次数, 1的次数)"""
    try:
        if mode == 'up':
            p = Pin(pin_no, Pin.IN, Pin.PULL_UP)
        elif mode == 'down':
            p = Pin(pin_no, Pin.IN, Pin.PULL_DOWN)
        else:
            p = Pin(pin_no, Pin.IN)
    except Exception as e:
        return None, "配置失败: %s" % e

    c0 = c1 = 0
    for _ in range(samples):
        v = p.value()
        if v == 0:
            c0 += 1
        else:
            c1 += 1
        time.sleep_ms(interval_ms)
    return (c0, c1), None


def verdict(c0, c1):
    """把 (0的次数,1的次数) 翻译成人话"""
    total = c0 + c1
    if c0 == total:
        return "恒为 0（低）"
    if c1 == total:
        return "恒为 1（高）"
    return "在跳动 %d/%d（不稳定）" % (c0, c1)


def step1_float_check():
    print("\n" + "=" * 56)
    print(" 第 1 步：判断 GPIO%d 是否浮空" % BUTTON_PIN)
    print("=" * 56)

    results = {}
    for mode, label in (('up', '内部上拉'), ('down', '内部下拉'), ('none', '不用电阻(浮空)')):
        print("\n>>> 请【松开】按键，然后回车继续（模式：%s）" % label)
        input()
        r, err = read_pin(BUTTON_PIN, mode)
        if err:
            print("    %s" % err)
            continue
        results[mode] = r
        print("    松开时读数：%s" % verdict(*r))

        print(">>> 请【按住】按键不放，然后回车继续")
        input()
        r2, err = read_pin(BUTTON_PIN, mode)
        if err:
            print("    %s" % err)
            continue
        print("    按住时读数：%s" % verdict(*r2))
        results[mode + '_press'] = r2

    # ---- 结论 ----
    print("\n" + "-" * 56)
    print(" 第 1 步结论")
    print("-" * 56)

    up_rel = results.get('up')
    up_prs = results.get('up_press')

    if up_rel is None:
        print(" 无法完成判断（引脚配置失败），请检查引脚号是否存在")
        return

    up_rel_low = up_rel[0] > up_rel[1]
    up_prs_low = (up_prs[0] > up_prs[1]) if up_prs else None

    if up_rel_low and up_prs_low:
        print(" ✗ 上拉模式下，松开和按住都是低电平")
        print("   → 说明引脚【被硬接地】或【接的不是按键，而是 GND】")
        print("   → 也可能是按键接线错误（常闭端）或引脚号填错")
        print("   → 请先做第 2 步扫描，确认按键到底接在哪个脚")
    elif not up_rel_low and up_prs_low:
        print(" ✓ 上拉模式：松开=高，按下=低 → 这是【正确】的接法")
        print("   → 按键接法正确（一端接 GND + 上拉）")
        print("   → 如果程序仍报已按下，请检查是否把引脚号写错、")
        print("     或程序里用了 PULL_DOWN（那就反了）")
    elif up_rel_low and (up_prs_low is False):
        print(" ✓ 但极性相反：松开=低，按下=高")
        print("   → 你的按键是【一端接 3V3】，必须用【下拉】")
        print("   → 主程序要改成：")
        print("        button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_DOWN)")
        print("        pressed = (button.value() == 1)")
    else:
        print(" ！读数不一致，可能是浮空。请看下面三种模式的对比：")
        for k in ('up', 'up_press', 'down', 'down_press', 'none', 'none_press'):
            if k in results:
                tag = "按住" if k.endswith('_press') else "松开"
                print("     %-6s %-6s → %s" % (k.replace('_press', ''), tag, verdict(*results[k])))

    # 浮空特征：不用电阻时读数在跳
    nf = results.get('none')
    if nf and nf[0] > 0 and nf[1] > 0:
        print("\n ⚠ 检测到【浮空特征】：不加电阻时读数在跳动")
        print("   说明引脚悬空，必须启用内部上拉或下拉（或加外部电阻）")
        print("   按键另一端必须真的接到 GND 或 3V3")


def step2_scan():
    print("\n" + "=" * 56)
    print(" 第 2 步：扫描 GPIO，找出按键真正接在哪个脚")
    print("=" * 56)
    print(">>> 请【按住】按键不放（保持按住），然后回车开始扫描")
    input()

    print("\n 扫描中（每个脚读 40 次）...\n")
    print("  %-6s %-10s %-10s" % ("引脚", "上拉模式", "下拉模式"))
    print("  " + "-" * 30)

    hits = []
    for pin_no in CANDIDATES:
        r_up, e1 = read_pin(pin_no, 'up', samples=40)
        r_dn, e2 = read_pin(pin_no, 'down', samples=40)
        if e1 or e2:
            print("  GPIO%-3d  跳过（%s）" % (pin_no, e1 or e2))
            continue
        up_txt = verdict(*r_up)
        dn_txt = verdict(*r_dn)
        flag = ""
        # 按住时：上拉应读到 0，下拉应读到 1
        if r_up[0] > r_up[1] and r_dn[1] > r_dn[0]:
            # 下拉模式读数高不代表按键，需看是否比别的脚特别
            flag = " ← 按住时有明确电平"
        if r_up[0] == 40:
            hits.append(pin_no)
        print("  GPIO%-3d  %-10s %-10s%s" % (pin_no, up_txt, dn_txt, flag))

    print("\n" + "-" * 56)
    if hits:
        print(" 按住时在上拉模式下稳定读到【低】的引脚：%s" % hits)
        if BUTTON_PIN not in hits:
            print(" ⚠ 你代码里用的是 GPIO%d，但真正接按键的是 GPIO%d" % (BUTTON_PIN, hits[0]))
            print("   → 把主程序的 BUTTON_PIN 改成 %d" % hits[0])
        else:
            print(" ✓ GPIO%d 是对的" % BUTTON_PIN)
    else:
        print(" ✗ 没有任何引脚在按住时稳定读到低电平")
        print("   → 说明按键【没有】真正接到这些 GPIO 上")
        print("   → 请检查：杜邦线是否插好 / 是否插在 GND 和 GPIO 之间")
        print("   → 万用表量一下：按住时 GPIO 与 GND 之间应导通")


def main():
    print("=" * 56)
    print(" 按键诊断工具")
    print("=" * 56)
    print(" 代码当前设置：GPIO%d，Pin.PULL_UP，按下读 0" % BUTTON_PIN)
    print(" 你说的情况：松开高电平，按下低电平")
    print(" → 与代码设置【一致】，所以程序报'已按下'表示它真的读到了 0")
    print(" → 下面两个步骤用来查清'为什么没按也读到 0'")
    print("\n [1] 浮空/极性判断")
    print(" [2] 扫描引脚找按键")
    choice = input("\n 先做哪个？输入 1 或 2（直接回车=先做 1）: ").strip() or "1"

    if choice == "2":
        step2_scan()
    else:
        step1_float_check()
        print("\n 想继续做第 2 步（扫描引脚）请重新运行本脚本并选 2")

    print("\n" + "=" * 56)
    print(" 诊断结束")
    print("=" * 56)


main()
