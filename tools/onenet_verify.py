# -*- coding: utf-8 -*-
"""
OneNET 物模型上报验证（在电脑上运行）
================================================================
目的：在烧录板子之前，确认物模型属性定义正确、能收到平台的成功反馈。

会依次做三件事：
  1. 连接并订阅平台反馈主题
  2. 上报一次【正常状态】的全部属性
  3. 上报一次【跌倒状态】的全部属性

预期：每次都能收到 success / accepted 反馈。
若收到 2306 = 标识符不存在（属性名拼错）
若收到其他 error code = 值类型或范围不对
"""

import base64
import hashlib
import hmac
import json
import sys
import time
import urllib.parse

# ============================================================
PRODUCT_ID = "YOUR_PRODUCT_ID"
DEVICE_NAME = "esp32c3-fall-01"
DEVICE_KEY = "RWJxaVdtVEFsV3I5UVRucUhqZzZRR0w2SjRJZUlwdHk="
# ============================================================

HOST, PORT = "mqtts.heclouds.com", 1883
TOPIC_POST = "$sys/%s/%s/thing/property/post" % (PRODUCT_ID, DEVICE_NAME)
# 平台反馈主题（新版 OneJSON 是 /reply，老写法也有 /accepted）
TOPICS_SUB = [
    "$sys/%s/%s/thing/property/post/reply" % (PRODUCT_ID, DEVICE_NAME),
    "$sys/%s/%s/thing/property/post/accepted" % (PRODUCT_ID, DEVICE_NAME),
    "$sys/%s/%s/thing/property/post/rejected" % (PRODUCT_ID, DEVICE_NAME),
]

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("请先安装: pip install paho-mqtt")
    sys.exit(1)


def gen_token():
    version = "2018-10-31"
    res = "products/%s/devices/%s" % (PRODUCT_ID, DEVICE_NAME)
    et = int(time.time()) + 3650 * 86400
    sfs = "%d\nsha256\n%s\n%s" % (et, res, version)
    ak = base64.b64decode(DEVICE_KEY)
    sig = hmac.new(ak, sfs.encode(), hashlib.sha256).digest()
    sb = base64.b64encode(sig).decode()
    q = urllib.parse.quote
    return "version=%s&res=%s&et=%d&method=sha256&sign=%s" % (
        version, q(res, safe=""), et, q(sb, safe=""))


REPLIES = []


def on_connect(c, u, f, rc, p=None):
    if rc == 0:
        print("CONNECT 成功")
        for t in TOPICS_SUB:
            c.subscribe(t)
        print("已订阅反馈主题")
    else:
        print("CONNECT 失败 rc=%s" % rc)


def on_message(c, u, msg):
    payload = msg.payload.decode("utf-8", "replace")
    REPLIES.append((msg.topic, payload))
    tail = msg.topic.split("/")[-1]
    print("  ← 平台反馈 [%s]: %s" % (tail, payload))


def send(c, label, params, msg_id):
    REPLIES.clear()
    body = json.dumps({
        "id": str(msg_id),
        "version": "1.0",
        "params": {k: {"value": v} for k, v in params.items()},
    }, separators=(",", ":"))
    print("\n>>> %s" % label)
    print("    报文: %s" % body)
    print("    长度: %d 字节, 非ASCII: %d" % (
        len(body.encode()), sum(1 for x in body.encode() if x > 127)))
    c.publish(TOPIC_POST, body, qos=1)
    for _ in range(24):
        if REPLIES:
            break
        time.sleep(0.25)
    if not REPLIES:
        print("    ✗ 20 秒内没收到任何平台反馈")
        return None
    return REPLIES[-1][1]


def main():
    print("=" * 66)
    print(" OneNET 物模型上报验证")
    print("=" * 66)
    print(" 主题:", TOPIC_POST)
    print()

    token = gen_token()
    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_NAME)
    except AttributeError:
        c = mqtt.Client(client_id=DEVICE_NAME)
    c.on_connect = on_connect
    c.on_message = on_message
    c.username_pw_set(PRODUCT_ID, token)
    c.connect(HOST, PORT, keepalive=60)
    c.loop_start()
    time.sleep(2)

    results = []

    # 1) 正常状态（state=0）
    #    数值统一取到 3 位小数：必须与物模型步长(0.001)匹配，
    #    否则平台回 code 2254 "float not conform step"
    r1 = send(c, "【正常状态】全部 6 个属性（3位小数）", {
        "mag": 1.005, "ax": 0.012, "ay": -0.031, "az": 1.004,
        "state": 0, "count": 0,
    }, 1)
    results.append(("正常状态", r1))

    time.sleep(1.5)

    # 2) 跌倒状态（state=2, fall=True）
    #    ★ bool 必须发 JSON 原生布尔 True/False
    #      实测：整数 1 / 字符串 "true" 均被拒（code 2271）
    r2 = send(c, "【跌倒状态】fall=True(原生布尔) + state=2", {
        "mag": 3.421, "ax": 1.21, "ay": -2.93, "az": 1.13,
        "state": 2, "fall": True, "count": 1,
    }, 2)
    results.append(("跌倒状态", r2))

    time.sleep(1.5)

    # 3) 单个属性（最小报文）
    r3 = send(c, "【单属性】只发 mag", {"mag": 1.5}, 3)
    results.append(("单属性", r3))

    time.sleep(1.5)

    # 4) 边界值（静止近似值，验证 -0.0 之类不会出问题）
    r4 = send(c, "【边界】接近静止的典型值", {
        "mag": 1.0, "ax": 0.0, "ay": 0.0, "az": 1.0, "state": 0,
    }, 4)
    results.append(("边界值", r4))

    time.sleep(1.5)

    # 5) bool 属性：字符串 "true"（推断新版要求字符串形式）
    r5 = send(c, '【bool 测试】fall="true"（字符串）', {
        "fall": "true", "mag": 3.5, "state": 2,
    }, 5)
    results.append(("bool字符串true", r5))

    time.sleep(1.5)

    # 6) bool 属性：字符串 "false"
    r6 = send(c, '【bool 测试】fall="false"（字符串）', {
        "fall": "false",
    }, 6)
    results.append(("bool字符串false", r6))

    time.sleep(1.5)

    # 7) bool 属性：整数 0
    r7 = send(c, "【bool 测试】fall=0（整数）", {"fall": 0}, 7)
    results.append(("bool整数0", r7))

    time.sleep(1.5)

    # 8) bool 属性：JSON 原生布尔 true（不带引号）
    r8 = send(c, "【bool 测试】fall=true（JSON原生布尔）", {
        "fall": True, "mag": 3.5, "state": 2,
    }, 8)
    results.append(("bool原生true", r8))

    time.sleep(1.5)

    # 9) bool 属性：JSON 原生布尔 false
    r9 = send(c, "【bool 测试】fall=false（JSON原生布尔）", {"fall": False}, 9)
    results.append(("bool原生false", r9))

    c.loop_stop()
    try:
        c.disconnect()
    except Exception:
        pass

    print("\n" + "=" * 66)
    print(" 结论")
    print("=" * 66)
    allok = True
    for label, r in results:
        if r is None:
            print("  %-10s ✗ 无反馈（主题或权限问题）" % label)
            allok = False
        else:
            try:
                d = json.loads(r)
                code = d.get("code")
                if code == 200 or code == 0:
                    print("  %-10s ✓ 平台接受 (code=%s)" % (label, code))
                else:
                    print("  %-10s ✗ 平台报错 code=%s msg=%s"
                          % (label, code, d.get("msg")))
                    allok = False
            except Exception:
                print("  %-10s ? 反馈无法解析: %s" % (label, r[:120]))

    print()
    if allok:
        print(" ★ 全部通过！物模型配置正确，可以烧录固件了。")
        print("   烧录后到 OneNET 控制台设备详情页，应能看到：")
        print("     - 设备状态变为「在线」")
        print("     - 物模型各属性显示最新数值")
    else:
        print(" 有失败项。常见原因：")
        print("   code 2306 → 标识符不存在（属性名拼写不一致）")
        print("   其他 code → 值类型或取值范围不符合物模型定义")
    print("=" * 66)


if __name__ == "__main__":
    main()
