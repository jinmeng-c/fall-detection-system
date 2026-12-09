# -*- coding: utf-8 -*-
"""
OneNET 接入方式探测（新版/旧版通吃）
================================================================
背景：你的产品ID是 YOUR_PRODUCT_ID（字母数字混合），属于【新版控制台】，
      而旧版 OneNET 的产品ID是纯数字。
      新版是否兼容旧版的 MQTT 主题与报文格式，必须实测。

本脚本会用同一套 token，逐一尝试所有可能的组合：
    A 接入地址   mqtts.heclouds.com:1883 / :6002
    B 密码形式   设备级 token / 设备密钥原文
    C 上报主题   旧版 $sys/{pid}/{dev}/dp/post/json
                 新版 $sys/{pid}/{dev}/thing/property/post
    D 报文格式   旧版 {"id":..,"dp":{..}} / 新版 {"id":..,"params":{..}}

每试一种就报告结果，成功即停。把完整输出发我即可。
"""

import base64
import hashlib
import hmac
import json
import sys
import time
import urllib.parse

# ============================================================
# 已按你的控制台信息填好，直接运行即可
PRODUCT_ID = "YOUR_PRODUCT_ID"
DEVICE_NAME = "esp32c3-fall-01"
DEVICE_KEY = "RWJxaVdtVEFsV3I5UVRucUhqZzZRR0w2SjRJZUlwdHk="
# ============================================================

HOSTS = [("mqtts.heclouds.com", 1883), ("mqtts.heclouds.com", 6002)]

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("请先安装: pip install paho-mqtt")
    sys.exit(1)


def gen_token(method="sha256", days=3650, res_style="device"):
    version = "2018-10-31"
    if res_style == "device":
        res = "products/%s/devices/%s" % (PRODUCT_ID, DEVICE_NAME)
    else:
        res = "products/%s" % PRODUCT_ID
    et = int(time.time()) + days * 86400
    sfs = "%d\n%s\n%s\n%s" % (et, method, res, version)
    ak = base64.b64decode(DEVICE_KEY)
    if method == "sha1":
        sig = hmac.new(ak, sfs.encode(), hashlib.sha1).digest()
    else:
        sig = hmac.new(ak, sfs.encode(), hashlib.sha256).digest()
    sb = base64.b64encode(sig).decode()
    q = urllib.parse.quote
    return "version=%s&res=%s&et=%d&method=%s&sign=%s" % (
        version, q(res, safe=""), et, method, q(sb, safe=""))


TOKEN_DEV = gen_token("sha256", res_style="device")
TOKEN_DEV_SHA1 = gen_token("sha1", res_style="device")

# 主题候选
TOPIC_OLD = "$sys/%s/%s/dp/post/json" % (PRODUCT_ID, DEVICE_NAME)
TOPIC_NEW = "$sys/%s/%s/thing/property/post" % (PRODUCT_ID, DEVICE_NAME)
TOPIC_NEW2 = "$sys/%s/%s/thing/event/property/post" % (PRODUCT_ID, DEVICE_NAME)

# 报文候选
def body_old():
    return json.dumps({"id": int(time.time()) % 100000,
                       "dp": {"mag": [{"v": 1.005}]}}, separators=(",", ":"))


def body_new():
    return json.dumps({"id": str(int(time.time()) % 100000),
                       "version": "1.0",
                       "params": {"mag": {"value": 1.005}}}, separators=(",", ":"))


CASES = [
    ("旧版主题 + 旧版报文", TOPIC_OLD, body_old),
    ("新版主题(thing/property) + 新版报文", TOPIC_NEW, body_new),
    ("新版主题(thing/property) + 旧版报文", TOPIC_NEW, body_old),
    ("新版主题(event/property) + 新版报文", TOPIC_NEW2, body_new),
    ("旧版主题 + 新版报文", TOPIC_OLD, body_new),
]


def attempt(host, port, password, pwd_label, topic, body_fn, case_label):
    """返回 (是否连接成功, 是否收到成功反馈, 收到的话题列表, 错误)"""
    res = {"conn": False, "ack": None, "topics": [], "err": None}

    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_NAME)
    except AttributeError:
        c = mqtt.Client(client_id=DEVICE_NAME)

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            res["conn"] = True
            # 订阅各类反馈话题（新旧都订）
            for t in ("$sys/%s/%s/dp/post/json/accepted" % (PRODUCT_ID, DEVICE_NAME),
                      "$sys/%s/%s/dp/post/json/rejected" % (PRODUCT_ID, DEVICE_NAME),
                      "$sys/%s/%s/thing/property/post/reply" % (PRODUCT_ID, DEVICE_NAME),
                      "$sys/%s/%s/thing/event/property/post_reply" % (PRODUCT_ID, DEVICE_NAME)):
                try:
                    client.subscribe(t)
                except Exception:
                    pass
        else:
            res["err"] = "CONNACK rc=%s" % rc

    def on_message(client, userdata, msg):
        res["topics"].append((msg.topic, msg.payload.decode("utf-8", "replace")[:120]))
        if "accepted" in msg.topic or "reply" in msg.topic:
            res["ack"] = "OK"
        if "rejected" in msg.topic:
            res["ack"] = "REJECTED"

    c.on_connect = on_connect
    c.on_message = on_message
    c.username_pw_set(PRODUCT_ID, password)

    try:
        c.connect(host, port, keepalive=30)
        c.loop_start()
    except Exception as e:
        res["err"] = "%s: %s" % (type(e).__name__, e)
        return res

    for _ in range(24):
        if res["conn"] or res["err"]:
            break
        time.sleep(0.25)

    if not res["conn"]:
        c.loop_stop()
        try:
            c.disconnect()
        except Exception:
            pass
        return res

    try:
        c.publish(topic, body_fn(), qos=1)
    except Exception as e:
        res["err"] = "publish异常: %s" % e

    for _ in range(20):
        if res["ack"]:
            break
        time.sleep(0.25)

    c.loop_stop()
    try:
        c.disconnect()
    except Exception:
        pass
    return res


def main():
    print("=" * 70)
    print(" OneNET 接入方式探测")
    print("=" * 70)
    print(" 产品ID   :", PRODUCT_ID)
    print(" 设备名称 :", DEVICE_NAME)
    print()
    print(" 设备级 token(sha256):")
    print("   %s" % TOKEN_DEV[:100] + "...")
    print()

    winners = []

    for host, port in HOSTS:
        for pwd, pwd_label in ((TOKEN_DEV, "token(sha256)"),
                               (TOKEN_DEV_SHA1, "token(sha1)"),
                               (DEVICE_KEY, "密钥原文")):
            # 先只测连接，避免刷屏
            r = attempt(host, port, pwd, pwd_label,
                        TOPIC_OLD, body_old, "连接测试")
            if not r["conn"]:
                print(" [%s:%d] 密码=%-14s → 连接失败: %s"
                      % (host, port, pwd_label, r["err"]))
                continue
            print("\n" + "=" * 70)
            print(" ★ 连接成功！地址=%s:%d  密码=%s" % (host, port, pwd_label))
            print("=" * 70)
            # 连接成功就遍历所有主题/报文组合
            for label, topic, body_fn in CASES:
                rr = attempt(host, port, pwd, pwd_label, topic, body_fn, label)
                status = "无反馈"
                if rr["ack"] == "OK":
                    status = "★ 平台接受 (accepted/reply)"
                elif rr["ack"] == "REJECTED":
                    status = "平台拒绝 (rejected)"
                elif rr["err"]:
                    status = "错误: %s" % rr["err"]
                print("   %-38s → %s" % (label, status))
                if rr["topics"]:
                    for t, p in rr["topics"]:
                        print("        收到: %s" % t.split("/")[-1] + " : " + p)
                if rr["ack"] == "OK":
                    winners.append((host, port, pwd_label, topic, label))
            if winners:
                break
        if winners:
            break

    print("\n" + "=" * 70)
    if winners:
        print(" 成功！可用组合：")
        for w in winners:
            print("   地址=%s:%d  密码=%s" % (w[0], w[1], w[2]))
            print("   主题=%s" % w[3])
            print("   报文=%s" % w[4])
        print()
        print(" 把它连同上一条的输出发我，我就按这个改固件。")
    else:
        print(" 所有组合都没能成功上报。")
        print(" 可能原因：")
        print("   1) 新版控制台需要不同的接入参数（如 Auth_Code / PSK）")
        print("   2) 设备需要在控制台先『激活』")
        print("   3) 需要先用物模型定义属性")
        print(" 请把完整输出发我。")
    print("=" * 70)


if __name__ == "__main__":
    main()
