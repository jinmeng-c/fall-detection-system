# -*- coding: utf-8 -*-
"""
多 broker 可靠性对比测试
================================================================
目的：找出哪家公共 broker 能稳定承受固件那种「长连接 + 持续发布」的压力。

对每家 broker 做同样的压力测试：
  连一次 → 每秒发 1 条 → 连续 30 条
记录成功率，找出最稳的那家。

结果直接告诉你要把 config.py 的 MQTT_HOST 改成什么。
"""

import time

import network

WIFI_SSID = "YOUR_WIFI_SSID"
WIFI_PASS = "YOUR_WIFI_PASSWORD"

PORT = 1883
TOPIC = "demo/fall/esp32c3-fall-01/data"
PAYLOAD = ('{"device":"esp32c3-fall-01","time":"uptime+1ms",'
           '"ax":0.01,"ay":-0.03,"az":1.00,"mag":1.00,"state":"正常"}')

BROKERS = [
    ("broker.emqx.io", "EMQX（你现在用的，失败）"),
    ("test.mosquitto.org", "mosquitto（测试中通过）"),
    ("broker.hivemq.com", "HiveMQ"),
    ("mqtt.p2hp.com", "EMQX 国内节点"),
]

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
except Exception:
    pass


def stress(host, label):
    print("\n" + "=" * 58)
    print(" %s" % host)
    print(" %s" % label)
    print("=" * 58)

    # 先测 DNS + TCP
    import socket
    try:
        s = socket.socket()
        s.settimeout(6)
        t0 = time.ticks_ms()
        s.connect((host, PORT))
        ms = time.ticks_diff(time.ticks_ms(), t0)
        s.close()
        print(" TCP 连接 OK (%d ms)" % ms)
    except Exception as e:
        print(" TCP 连接失败: %s" % e)
        print(" ===> 跳过（网络层不通）")
        return 0, 0

    c = None
    ok = 0
    tries = 30
    try:
        cid = "stress-%s-%d" % (host.split(".")[1][:6], time.ticks_ms() % 100000)
        c = MQTTClient(cid, host, port=PORT, keepalive=60)
        c.connect()
        print(" MQTT CONNECT OK")
        for i in range(tries):
            try:
                c.publish(TOPIC, PAYLOAD)
                ok += 1
                if (i + 1) % 10 == 0:
                    print("   已成功 %d 条" % (i + 1))
            except Exception as e:
                print("   第 %d 条失败: %s" % (i + 1, e))
                break
            time.sleep_ms(1000)
    except Exception as e:
        print(" 连接阶段失败: %s" % e)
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

    print(" ===> 结果: %d/%d 成功" % (ok, tries))
    return ok, tries


results = []
for host, label in BROKERS:
    try:
        ok, total = stress(host, label)
    except Exception as e:
        print("\n%s 测试异常: %s" % (host, e))
        ok, total = 0, 0
    results.append((host, ok, total))

print("\n\n" + "=" * 58)
print(" 总结：哪家能扛住「长连接+每秒1条+30条」")
print("=" * 58)
best = None
for host, ok, total in results:
    if total == 0:
        tag = "网络不通"
    elif ok == total:
        tag = "★ 完全稳定"
        if best is None:
            best = host
    elif ok > 0:
        tag = "部分成功（不稳）"
    else:
        tag = "完全失败"
    print(" %-24s %2d/%-2d  %s" % (host, ok, total, tag))

print()
if best:
    print(" 建议把 config.py 改成：")
    print('     MQTT_HOST = "%s"' % best)
else:
    print(" 没有一家完全稳定 → 建议改用云服务器自建 broker")
