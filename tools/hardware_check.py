# -*- coding: utf-8 -*-
"""
硬件自检脚本（烧到板子上单独跑，确认接线没问题再跑主程序）
================================================================
在 Thonny 里直接运行本文件，或保存为 main.py 重启板子。

会依次检查：
  1. MPU6050 是否挂在 I2C 总线上（扫描地址）
  2. 加速度读数是否正常（静止时合加速度应接近 1.0 g）
  3. 按键是否正常（按下应读到 0）
  4. 蜂鸣器是否响

任何一项失败都会给出具体排查方向。
"""

import time

from machine import Pin, I2C

# ---- 和主程序保持一致的接线 ----
I2C_SDA = 4
I2C_SCL = 5
BUZZER_PIN = 10
BUTTON_PIN = 7

print("=" * 50)
print(" 跌倒检测系统 - 硬件自检")
print("=" * 50)

# ---------- 1. I2C 扫描 ----------
print("\n[1/4] 扫描 I2C 总线...")
i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=400000)
devices = i2c.scan()
if devices:
    print("  发现设备地址:", [hex(d) for d in devices])
else:
    print("  ！没有发现任何 I2C 设备")
    print("  排查：SDA→GPIO4, SCL→GPIO5, VCC→3.3V, GND→GND，确认焊点没虚焊")

HAS_MPU = 0x68 in devices
if HAS_MPU:
    print("  MPU6050 (0x68) 已找到 ✓")
else:
    print("  ！未找到 MPU6050 (0x68)")
    print("  注意：有些模块 AD0 拉高时地址是 0x69")

# ---------- 2. 加速度读数 ----------
if HAS_MPU:
    print("\n[2/4] 读取加速度（请把板子静止平放）...")
    # 上电默认 ±2g，这里显式配成 ±8g（和主程序一致）
    try:
        i2c.writeto_mem(0x68, 0x6B, b'\x00')
        time.sleep_ms(50)
        i2c.writeto_mem(0x68, 0x1C, b'\x10')
        time.sleep_ms(50)
    except Exception as e:
        print("  初始化失败:", e)

    def read_word(reg):
        d = i2c.readfrom_mem(0x68, reg, 2)
        v = (d[0] << 8) | d[1]
        return v - 0x10000 if v >= 0x8000 else v

    for i in range(10):
        ax = read_word(0x3B) / 4096.0
        ay = read_word(0x3D) / 4096.0
        az = read_word(0x3F) / 4096.0
        mag = (ax * ax + ay * ay + az * az) ** 0.5
        print("  ax=%+.3f ay=%+.3f az=%+.3f  |a|=%.3f g" % (ax, ay, az, mag))
        time.sleep_ms(300)

    print("  判断标准：静止时 |a| 应接近 1.000 g")
    print("  若恒为 0 → 接线/供电问题；若抖动极大 → 供电不稳或没固定")

# ---------- 3. 按键 ----------
print("\n[3/4] 按键测试")
print("  说明：按键有两种合法接法，读数含义相反")
print("    A. 一端接 GND（配内部上拉）→ 松开读 1，按下读 0")
print("    B. 一端接 3V3（配内部下拉）→ 松开读 0，按下读 1")
print("  此处用【上拉】模式测：若你接的是 3V3，读数会与下面描述相反。")

button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)
time.sleep_ms(100)
v = button.value()
print("\n  当前读数 = %d（%s）" % (v, "高电平" if v else "低电平"))
if v == 0:
    print("  ⚠ 你此刻【没有按】按键，却读到了低电平。两种可能：")
    print("     1) 引脚被硬接地 / 接错脚 / 杜邦线误插在 GND → 请跑 button_check.py 扫描")
    print("     2) 按键实际接 3V3（接法 B），上拉模式读到低属正常")
    print("     → 主程序已支持自动识别极性，无需手改代码")
else:
    print("  ✓ 松开时为高电平，符合接法 A")

print("\n  按下检测（3 秒内请按住按键）...")
pressed_seen = False
start = time.ticks_ms()
while time.ticks_diff(time.ticks_ms(), start) < 3000:
    if button.value() == 0:
        pressed_seen = True
        break
    time.sleep_ms(20)
if pressed_seen:
    print("  ✓ 读到低电平，符合接法 A")
else:
    print("  ！3 秒内没读到低电平。若你确实按了 → 可能是接法 B 或没接好")
    print("     → 请运行 button_check.py 做完整判断")

print("\n  提示：esp32-c3代码.py 会【自动识别】按键极性，两种接法都能直接用。")

# ---------- 4. 蜂鸣器 ----------
print("\n[4/4] 蜂鸣器测试（响 1 秒）...")
buzzer = Pin(BUZZER_PIN, Pin.OUT)
buzzer.value(1)
time.sleep_ms(1000)
buzzer.value(0)
print("  已发出蜂鸣信号。没听到声音请检查：")
print("    - 有源蜂鸣器：直接给电平就响，检查正负极")
print("    - 无源蜂鸣器：需要 PWM 驱动，得改用 machine.PWM")
print("    - 有些模块是低电平触发，把 value(1)/value(0) 对调试试")

print("\n" + "=" * 50)
print(" 自检结束")
print("=" * 50)
