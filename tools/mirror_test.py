# -*- coding: utf-8 -*-
"""
镜像测试：逐项复刻固件主循环，定位是哪一步搞坏了 MQTT
================================================================
思路：
   broker_stress.py 只做「连接 + 每秒发」→ 30/30 成功
   固件失败
   差异在于固件主循环里还有：读I2C、读按键、状态机、gc.collect、
   wlan.isconnected()、mqtt_tick()、以及【每秒发两条】(EMQX + OneNET)

   这里逐级叠加这些操作，看加到哪一步开始 ECONNRESET。

阶段：
   A  基线：只连接 + 每秒发1条                    （预期：成功）
   B  A + 每20ms 读一次按键                        （看按键读取是否有影响）
   C  B + 每20ms 读一次 I2C/MPU6050                （看 I2C 是否有影响）
   D  C + 每20ms 调 wlan.isconnected()             （看 WiFi 查询是否有影响）
   E  D + 每秒额外尝试 OneNET 连接                  （看第二个MQTTClient是否有影响）
   F  E + 每60秒 gc.collect()                      （看内存回收是否有影响）

哪一阶段开始失败，问题就在那一步。
"""

import gc
import math
import time

import network
from machine import I2C, Pin

try:
    import ujson as json
except ImportError:
    import json

from umqtt.simple import MQTTClient

# ---- 与 config.py 一致 ----
WIFI_SSID = "YOUR_WIFI_SSID"
WIFI_PASS = "YOUR_WIFI_PASSWORD"
HOST = "broker.emqx.io"
PORT = 1883
TOPIC = "demo/fall/esp32c3-fall-01/data"
PAYLOAD = ('{"device":"esp32c3-fall-01","time":"uptime+1ms",'
           '"ax":0.012,"ay":-0.031,"az":1.004,"mag":1.005,"state":"正常"}')

I2C_SDA, I2C_SCL, BUTTON_PIN = 4, 5, 7
# ---------------------------

wlan = network.WLAN(network.STA_IF)
if not wlan.isconnected():
    wlan.active(True)
    wlan.connect(WIFI_SSID, WIFI_PASS)
    for _ in range(30):
        if wlan.isconnected():
            break
        time.sleep(0.5)
if not wlan.isconnected():
    print("WiFi 失败")
    raise SystemExit
print("WiFi OK:", wlan.ifconfig()[0])
try:
    wlan.config(pm=0)
    print("省电已关")
except Exception as e:
    print("关省电失败:", e)

# 准备外设
button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_DOWN)     # 按下为高
i2c_ok = False
try:
    i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=400000)
    i2c.writeto_mem(0x68, 0x6B, b'\x00')
    time.sleep_ms(20)
    i2c.writeto_mem(0x68, 0x1C, b'\x10')
    time.sleep_ms(50)
    i2c_ok = 0x68 in i2c.scan()
    print("MPU6050:", "OK" if i2c_ok else "未检测到")
except Exception as e:
    print("I2C 初始化失败:", e)


def read_acc():
    def w(reg):
        d = i2c.readfrom_mem(0x68, reg, 2)
        v = (d[0] << 8) | d[1]
        return v - 0x10000 if v >= 0x8000 else v
    return w(0x3B) / 4096.0, w(0x3D) / 4096.0, w(0x3F) / 4096.0


def button_pressed():
    start = time.ticks_ms()
    while True:
        if button.value() != 1:
            return False
        if time.ticks_diff(time.ticks_ms(), start) >= 50:
            return True
        time.sleep_ms(5)


def run_stage(name, seconds, use_button=False, use_i2c=False,
              use_wlan_check=False, use_onenet=False, use_gc=False):
    print("\n" + "=" * 52)
    print(" %s" % name)
    print(" 用时%d秒  按键=%s I2C=%s WiFi查询=%s OneNET=%s GC=%s"
          % (seconds, use_button, use_i2c, use_wlan_check, use_onenet, use_gc))
    print("=" * 52)

    cid = "mirror-%d" % (time.ticks_ms() % 100000)
    c = None
    try:
        c = MQTTClient(cid, HOST, port=PORT, keepalive=60)
        c.connect()
        print(" CONNECT OK")
    except Exception as e:
        print(" 连接失败:", e)
        return False

    onenet_c = None
    ok = 0
    fail = 0
    last_pub = 0
    last_gc = 0
    t0 = time.ticks_ms()

    while time.ticks_diff(time.ticks_ms(), t0) < seconds * 1000:
        now = time.ticks_ms()

        # 每20ms 的外设操作
        if use_button:
            button_pressed()
        if use_i2c and i2c_ok:
            try:
                ax, ay, az = read_acc()
                mag = math.sqrt(ax * ax + ay * ay + az * az)
            except Exception as e:
                print("   I2C 读取异常:", e)
        if use_wlan_check:
            wlan.isconnected()

        # 每秒发布
        if time.ticks_diff(now, last_pub) >= 1000:
            last_pub = now
            try:
                c.publish(TOPIC, PAYLOAD)
                ok += 1
                if ok <= 3 or ok % 10 == 0:
                    print("   第%d条 OK" % ok)
            except Exception as e:
                fail += 1
                print("   第%d条失败: %s" % (ok + fail, e))
                if fail >= 3:
                    print("   → 连续失败3次，本阶段判定失败")
                    break
                # 重连
                try:
                    c.disconnect()
                except Exception:
                    pass
                try:
                    c.sock.close()
                except Exception:
                    pass
                try:
                    c = MQTTClient(cid + "-r%d" % fail, HOST, port=PORT, keepalive=60)
                    c.connect()
                    print("   已重连")
                except Exception as e2:
                    print("   重连失败:", e2)
                    break

        # 每秒尝试 OneNET（模拟固件的第二个 MQTTClient）
        if use_onenet and time.ticks_diff(now, last_pub) < 20:
            if onenet_c is None:
                try:
                    onenet_c = MQTTClient("fake-onenet-test", "183.230.40.39",
                                          port=6002, user="x", password="y", keepalive=60)
                    onenet_c.connect()
                    print("   （OneNET 竟然连上了）")
                except Exception as e:
                    onenet_c = None   # 预期失败，忽略

        if use_gc and time.ticks_diff(now, last_gc) >= 10000:
            last_gc = now
            gc.collect()

        time.sleep_ms(20)

    try:
        c.disconnect()
        c.sock.close()
    except Exception:
        pass
    if onenet_c:
        try:
            onenet_c.disconnect()
        except Exception:
            pass

    print(" ==> 成功 %d 条, 失败 %d 条  →  %s"
          % (ok, fail, "PASS" if fail == 0 else "FAIL"))
    time.sleep_ms(1500)
    return fail == 0


results = {}
results["A 基线（只发数据）"] = run_stage("A 基线：只连接+每秒发1条", 12)
results["B +读按键"] = run_stage("B：再加上每20ms读按键", 12, use_button=True)
results["C +读I2C"] = run_stage("C：再加上每20ms读MPU6050", 12,
                                use_button=True, use_i2c=True)
results["D +WiFi查询"] = run_stage("D：再加上每20ms查WiFi状态", 12,
                                   use_button=True, use_i2c=True, use_wlan_check=True)
results["E +OneNET尝试"] = run_stage("E：再加上每秒尝试连OneNET", 12,
                                     use_button=True, use_i2c=True,
                                     use_wlan_check=True, use_onenet=True)
results["F +GC"] = run_stage("F：再加上gc.collect", 12,
                             use_button=True, use_i2c=True, use_wlan_check=True,
                             use_onenet=True, use_gc=True)

print("\n\n" + "=" * 52)
print(" 总结：哪一阶段开始失败")
print("=" * 52)
for k, v in results.items():
    print(" %-22s %s" % (k, "PASS" if v else "★ FAIL ← 问题出在这"))
print("=" * 52)
