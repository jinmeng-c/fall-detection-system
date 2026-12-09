# -*- coding: utf-8 -*-
"""
OneNET 接入验证工具（在电脑上运行）
================================================================
作用：在改动固件之前，先用电脑把 OneNET 接通，确认：
  1. token 生成算法正确
  2. 接入地址（host:port）是哪个
  3. 数据上报主题与报文格式正确
  4. 平台是否回 accepted / rejected

用法：
  1. 在 OneNET 控制台创建产品 + 设备，拿到【产品ID】【设备名称】【设备密钥】
  2. 填到下面 CONFIG 区
  3. python onenet_setup.py
  4. 全部 OK 后，脚本会输出可直接粘进 config.py 的内容

依赖：pip install paho-mqtt
"""

import base64
import hashlib
import hmac
import json
import socket
import sys
import time
import urllib.parse

# ============================================================
# ★ 在这里填 OneNET 控制台拿到的三个值
# ============================================================
PRODUCT_ID = ""          # 产品ID，例如 238322
DEVICE_NAME = ""         # 设备名称，例如 esp32c3-fall-01
DEVICE_KEY = ""          # 设备密钥，例如 EnW4T71eIE55xOIQMN6pFMKuqel5T5HTzsGJRPiDhlM=
# ============================================================

# 候选接入地址（下面会逐个探测）
CANDIDATES = [
    ("mqtts.heclouds.com", 1883),
    ("mqtt.heclouds.com", 1883),
    ("183.230.40.39", 6002),
    ("183.230.40.39", 1883),
    ("iot-api.heclouds.com", 1883),
    ("open.iot.10086.cn", 1883),
]

TOPIC_DP = "$sys/%s/%s/dp/post/json"
TOPIC_OK = "$sys/%s/%s/dp/post/json/accepted"
TOPIC_BAD = "$sys/%s/%s/dp/post/json/rejected"


def gen_token(pid, dev, key, method="sha256", expire_days=3650):
    """按 OneNET 官方算法生成 token"""
    version = "2018-10-31"
    res = "products/%s/devices/%s" % (pid, dev)
    et = int(time.time()) + expire_days * 86400

    string_for_signature = "%d\n%s\n%s\n%s" % (et, method, res, version)
    try:
        access_key = base64.b64decode(key)
    except Exception as e:
        print("！设备密钥 base64 解码失败:", e)
        return None

    if method == "sha1":
        sign = hmac.new(access_key, string_for_signature.encode("utf-8"),
                        hashlib.sha1).digest()
    elif method == "sha256":
        sign = hmac.new(access_key, string_for_signature.encode("utf-8"),
                        hashlib.sha256).digest()
    else:
        sign = hmac.new(access_key, string_for_signature.encode("utf-8"),
                        hashlib.md5).digest()

    sign_b64 = base64.b64encode(sign).decode()

    # value 部分需要 URL 编码
    q = urllib.parse.quote
    token = ("version=%s&res=%s&et=%d&method=%s&sign=%s"
             % (version, q(res, safe=""), et, method, q(sign_b64, safe="")))
    return token


def probe_tcp():
    print("=" * 62)
    print(" 一、探测 OneNET 接入地址")
    print("=" * 62)
    reachable = []
    for host, port in CANDIDATES:
        try:
            s = socket.create_connection((host, port), timeout=6)
            s.close()
            print("  [可达] %s:%d" % (host, port))
            reachable.append((host, port))
        except Exception as e:
            print("  [不可达] %s:%d  (%s)" % (host, port, type(e).__name__))
    return reachable


def try_connect(host, port, pid, dev, token):
    """尝试连接并上报一个数据点，返回 (成功?, 说明)"""
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        print("缺少 paho-mqtt，请先: pip install paho-mqtt")
        sys.exit(1)

    result = {"connected": False, "accepted": False, "rejected": None,
              "error": None, "msgs": []}

    try:
        try:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=dev)
        except AttributeError:
            c = mqtt.Client(client_id=dev)
    except Exception as e:
        result["error"] = "创建客户端失败: %s" % e
        return result

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            result["connected"] = True
            client.subscribe(TOPIC_OK)
            client.subscribe(TOPIC_BAD)
        else:
            result["error"] = "CONNACK rc=%s（认证被拒）" % rc

    def on_message(client, userdata, msg):
        payload = msg.payload.decode("utf-8", "replace")
        result["msgs"].append((msg.topic, payload))
        if msg.topic.endswith("/accepted"):
            result["accepted"] = True
        elif msg.topic.endswith("/rejected"):
            result["rejected"] = payload

    c.on_connect = on_connect
    c.on_message = on_message
    c.username_pw_set(pid, token)

    try:
        c.connect(host, port, keepalive=60)
        c.loop_start()
    except Exception as e:
        result["error"] = "%s: %s" % (type(e).__name__, e)
        return result

    # 等 CONNACK
    for _ in range(40):
        if result["connected"] or result["error"]:
            break
        time.sleep(0.25)

    if not result["connected"]:
        c.loop_stop()
        return result

    # 上报一个数据点
    body = json.dumps({
        "id": int(time.time()) % 100000,
        "dp": {
            "mag": [{"v": 1.005}],
            "test": [{"v": 1}],
        },
    })
    c.publish(TOPIC_DP % (pid, dev), body, qos=1)

    for _ in range(24):
        if result["accepted"] or result["rejected"]:
            break
        time.sleep(0.25)

    c.loop_stop()
    try:
        c.disconnect()
    except Exception:
        pass
    return result


def main():
    if not (PRODUCT_ID and DEVICE_NAME and DEVICE_KEY):
        print("请先在脚本顶部填写 PRODUCT_ID / DEVICE_NAME / DEVICE_KEY")
        print("（在 OneNET 控制台创建产品与设备后获得）")
        return

    print("=" * 62)
    print(" OneNET 接入验证")
    print("=" * 62)
    print(" 产品ID   :", PRODUCT_ID)
    print(" 设备名称 :", DEVICE_NAME)
    print(" 设备密钥 :", DEVICE_KEY[:12] + "..." if len(DEVICE_KEY) > 12 else DEVICE_KEY)
    print()

    # token
    for method in ("sha256", "sha1"):
        tok = gen_token(PRODUCT_ID, DEVICE_NAME, DEVICE_KEY, method)
        if tok:
            print(" 生成 token (method=%s):" % method)
            print("   %s" % tok[:110] + ("..." if len(tok) > 110 else ""))
    print()

    reachable = probe_tcp()
    if not reachable:
        print("\n没有可达的接入地址，请检查网络")
        return

    token = gen_token(PRODUCT_ID, DEVICE_NAME, DEVICE_KEY, "sha256")
    print()
    print("=" * 62)
    print(" 二、逐个尝试连接并上报数据点")
    print("=" * 62)

    winner = None
    for host, port in reachable:
        print("\n>>> 尝试 %s:%d" % (host, port))
        r = try_connect(host, port, PRODUCT_ID, DEVICE_NAME, token)
        if r["error"] and not r["connected"]:
            print("    连接失败: %s" % r["error"])
            continue
        print("    CONNECT: %s" % ("成功" if r["connected"] else "失败"))
        if r["accepted"]:
            print("    数据上报: 平台返回 accepted ✓  ← 完全成功！")
            winner = (host, port, token)
            break
        if r["rejected"]:
            print("    数据上报: 平台返回 rejected ✗")
            print("      平台说: %s" % r["rejected"])
            continue
        if r["connected"]:
            print("    数据上报: 没收到 accepted/rejected（主题或权限可能有问题）")
        for t, p in r["msgs"]:
            print("      收到: %s -> %s" % (t, p[:80]))

    print()
    print("=" * 62)
    if winner:
        host, port, token = winner
        print(" 成功！把下面内容填进 config.py：")
        print("=" * 62)
        print('ONENET_ENABLE = True')
        print('ONENET_PRODUCT_ID = "%s"' % PRODUCT_ID)
        print('ONENET_DEVICE_NAME = "%s"' % DEVICE_NAME)
        print('ONENET_AUTH_INFO = "YOUR_ONENET_TOKEN"' % token)
        print('ONENET_HOST = "%s"' % host)
        print('ONENET_PORT = %d' % port)
        print('ONENET_TOPIC_DATA = "$sys/%s/%s/dp/post/json"'
              % (PRODUCT_ID, DEVICE_NAME))
        print()
        print("提示：ONENET_TOPIC_DATA 在 config.py 里已由产品ID+设备名自动拼出，")
        print("      正常情况下这一行不用手改。")
    else:
        print(" 没有完全成功。可能原因：")
        print("   1) 设备密钥填错（要设备级密钥，不是产品密钥）")
        print("   2) 产品/设备还没创建成功")
        print("   3) 新账号需要用 OneNET Studio 而非旧版 MQTT 套件")
        print("=" * 62)


if __name__ == "__main__":
    main()
