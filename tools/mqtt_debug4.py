# -*- coding: utf-8 -*-
"""
MQTT 对照测试第 4 轮：复刻固件的【长连接持续发布】模式
================================================================
前面几轮测试都是「连上 → 发几条 → 断开」，全都成功。
但固件是「连一次 → 一直保持 → 每秒发一条」，这个模式还没测过。

本脚本测 3 种模式，找出固件失败的原因：
  模式1：长连接 + 每秒1条 + 固件完整 payload，跑 30 条
  模式2：长连接 + 每秒1条 + 极简 payload，跑 30 条（对比 payload 影响）
  模式3：长连接 + 每5秒1条，跑 10 条（对比频率影响）

同时监控：内存变化、WiFi 是否掉线、socket 是否被对端关闭。
"""

import gc
import time

import network

WIFI_SSID = "YOUR_WIFI_SSID"
WIFI_PASS = "YOUR_WIFI_PASSWORD"
HOST = "broker.emqx.io"
PORT = 1883
TOPIC = "demo/fall/esp32c3-fall-01/data"

FW_PAYLOAD = ('{"device":"esp32c3-fall-01","time":"uptime+12345ms",'
              '"ax":0.012,"ay":-0.031,"az":1.004,"mag":1.005,"state":"正常"}')
MIN_PAYLOAD = '{"mag":1.005}'

try:
    from umqtt.simple import MQTTClient
except ImportError:
    from mqtt.simple import MQTTClient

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
except Exception:
    pass

gc.collect()
print("初始可用内存:", gc.mem_free())


def long_run(label, payload, count, interval_ms, client_id):
    print("\n" + "=" * 56)
    print(" %s" % label)
    print(" payload=%d字节  条数=%d  间隔=%dms  client_id=%s"
          % (len(payload), count, interval_ms, client_id))
    print("=" * 56)

    c = None
    ok = 0
    try:
        gc.collect()
        mem_before = gc.mem_free()
        c = MQTTClient(client_id, HOST, port=PORT, keepalive=60)
        c.connect()
        print(" CONNECT OK，可用内存 %d" % gc.mem_free())

        for i in range(count):
            # 监控 WiFi 是否中途掉线
            if not wlan.isconnected():
                print(" ！！第%d条时 WiFi 掉线了" % (i + 1))
                break
            try:
                c.publish(TOPIC, payload)
                ok += 1
                if (i + 1) % 5 == 0 or i == 0:
                    print("  [OK] 第%d条  内存=%d  WiFi=%s"
                          % (i + 1, gc.mem_free(), wlan.isconnected()))
            except Exception as e:
                print("  [FAIL] 第%d条失败: %s" % (i + 1, e))
                print("         失败时内存=%d" % gc.mem_free())
                break
            time.sleep_ms(interval_ms)

        gc.collect()
        print(" 内存: %d -> %d (变化 %d)" % (mem_before, gc.mem_free(),
                                            gc.mem_free() - mem_before))
    except Exception as e:
        print(" 连接阶段异常: %s" % e)
    finally:
        if c:
            try:
                c.disconnect()
            except Exception:
                pass
            try:
                c.sock.close()
            except Exception:
                pass
        time.sleep_ms(2000)
    print(" ===> 结果: %d/%d 成功" % (ok, count))
    return ok


# 模式 1：完全复刻固件
long_run("模式1：长连接 + 每秒1条 + 固件完整payload",
         FW_PAYLOAD, 30, 1000, "mode1-fw-full")

# 模式 2：同样的长连接和频率，但 payload 极简
long_run("模式2：长连接 + 每秒1条 + 极简payload",
         MIN_PAYLOAD, 30, 1000, "mode2-min")

# 模式 3：长连接 + 5 秒一条
long_run("模式3：长连接 + 每5秒1条 + 固件payload",
         FW_PAYLOAD, 10, 5000, "mode3-slow")

print("\n" + "=" * 56)
print(" 测试结束，请把完整输出发我")
print("=" * 56)
