# -*- coding: utf-8 -*-
"""
MQTT 连通性隔离测试（在 Thonny 里运行）
================================================================
目的：一次性查清 ECONNRESET 到底出在哪一层

会依次测试：
  测试 1  裸 TCP 能否连到 broker
  测试 2  换另一家 broker（test.mosquitto.org）能否连
  测试 3  CONNECT → 等 3 秒 → 再 PUBLISH（看是否"等一会儿再发"就好）
  测试 4  连续发 5 条，看能撑几条
  测试 5  换一个全新的 client_id 再发

把每一步的结果发给我，就能定位问题层。
"""

import socket
import time

import network

# ================= 配置（和 config.py 保持一致）=================
WIFI_SSID = "YOUR_WIFI_SSID"
WIFI_PASS = "YOUR_WIFI_PASSWORD"

BROKERS = [
    ("broker.emqx.io", 1883),
    ("test.mosquitto.org", 1883),
]

TEST_TOPIC = "demo/fall/esp32c3-fall-01/data"
# ==============================================================


def line(msg):
    print("-" * 46)
    print(msg)
    print("-" * 46)


# ---------- WiFi ----------
wlan = network.WLAN(network.STA_IF)
if not wlan.isconnected():
    wlan.active(True)
    wlan.connect(WIFI_SSID, WIFI_PASS)
    for _ in range(30):
        if wlan.isconnected():
            break
        time.sleep(0.5)

if not wlan.isconnected():
    print("WiFi 连接失败，先解决网络")
    raise SystemExit

print("WiFi OK, IP =", wlan.ifconfig()[0])
try:
    wlan.config(pm=0)
    print("省电模式已关闭")
except Exception as e:
    print("关省电失败:", e)

try:
    import umqtt.simple as _umqtt
    print("使用 umqtt.simple")
except ImportError:
    import mqtt.simple as _umqtt
    print("使用 mqtt.simple")

print("umqtt 模块路径:", getattr(_umqtt, "__file__", "内置"))


# ============================================================
# 测试 1：裸 TCP
# ============================================================
line("测试 1：裸 TCP 连接")
for host, port in BROKERS:
    s = None
    try:
        s = socket.socket()
        s.settimeout(6)
        t0 = time.ticks_ms()
        s.connect((host, port))
        ms = time.ticks_diff(time.ticks_ms(), t0)
        print("  [OK]   %s:%d  耗时 %d ms" % (host, port, ms))
    except Exception as e:
        print("  [FAIL] %s:%d  %s" % (host, port, e))
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass


# ============================================================
# 测试 2~5：MQTT 行为
# ============================================================
def mqtt_test(host, port, client_id, wait_after_connect_ms, n_publish, label):
    print("\n>>> %s" % label)
    print("    broker=%s:%d  client_id=%s" % (host, port, client_id))
    print("    连接后等待 %d ms 再发，连续发 %d 条" % (wait_after_connect_ms, n_publish))

    c = None
    try:
        c = _umqtt.MQTTClient(client_id, host, port=port, keepalive=60)
        t0 = time.ticks_ms()
        c.connect()
        print("    [OK]   CONNECT 成功，耗时 %d ms" % time.ticks_diff(time.ticks_ms(), t0))

        if wait_after_connect_ms:
            time.sleep_ms(wait_after_connect_ms)

        ok = 0
        for i in range(n_publish):
            try:
                c.publish(TEST_TOPIC, '{"n":%d,"t":"test"}' % i)
                ok += 1
                print("    [OK]   第 %d 条发布成功" % (i + 1))
            except Exception as e:
                print("    [FAIL] 第 %d 条: %s" % (i + 1, e))
                break
            time.sleep_ms(500)
        print("    小结：成功 %d / %d 条" % (ok, n_publish))
        return ok
    except Exception as e:
        print("    [FAIL] 连接阶段异常: %s" % e)
        return 0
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


# 测试 2：换 broker
mqtt_test("test.mosquitto.org", 1883, "probe-mosq-01", 0, 3, "测试 2：换 broker（mosquitto）")

# 测试 3：EMQX，连上后等 3 秒再发
mqtt_test("broker.emqx.io", 1883, "probe-emqx-wait", 3000, 3,
          "测试 3：EMQX，等 3 秒再发（验证是否时序问题）")

# 测试 4：EMQX，全新 client_id，连上立刻发
mqtt_test("broker.emqx.io", 1883, "probe-emqx-fresh-%d" % (time.ticks_ms() % 100000),
          0, 5, "测试 4：EMQX，全新 client_id 连续发 5 条")

line("测试结束，请把完整输出发给我")
