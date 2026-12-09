# -*- coding: utf-8 -*-
"""
MQTT → Flask 桥接服务
================================================================
这是三层架构里「云平台下发至 python 后端」那一环。

    ESP32-C3 ──MQTT──> broker.emqx.io ──(本程序订阅)──> HTTP POST ──> Flask /api/event ──> H5网页

为什么需要它：
    云平台（MQTT broker）只是消息中转，它不会主动来敲你 Flask 的门。
    必须有个常驻进程订阅主题、把消息转成 HTTP 请求打到 Flask 上，
    这个进程就是「中间层」，也就是原来项目里缺失的那一环。

部署：和 服务器.py 放在同一台云服务器上，两个进程同时跑。
      python mqtt_bridge.py

依赖：pip install paho-mqtt requests
"""

import json
import os
import sys
import time

import requests

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("缺少依赖，请先执行：pip install paho-mqtt requests")
    sys.exit(1)

# paho-mqtt 2.x 起必须显式声明回调 API 版本（1.x 没有这个常量，做兼容）
try:
    _CALLBACK_API = mqtt.CallbackAPIVersion.VERSION2
except AttributeError:
    _CALLBACK_API = None

import config as CFG

# ------------------------------------------------------------
# 读取设备接口密钥（与后端共用同一份配置文件）
# 服务器端首次运行时会在同目录生成 device_config.json，
# 其中包含 api_key 字段。本服务据此携带密钥访问后端。
# ------------------------------------------------------------
_CFG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "device_config.json")


def _load_api_key():
    try:
        with open(_CFG_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("api_key", "") or ""
    except Exception:
        return ""


_API_KEY = _load_api_key()

# 订阅所有设备的 data / event（用通配符 +，换设备不用改代码）
SUB_TOPICS = [
    (CFG.TOPIC_BASE + "/+/data", 0),
    (CFG.TOPIC_BASE + "/+/event", 0),
]

# 客户端 ID 必须唯一：如果固定不变，broker 上残留的旧会话会让新连接
# 连上后立刻被 RST（表现为「已连接但收不到消息」）。这里加进程号+时间戳。
_BRIDGE_CLIENT_ID = "%s-bridge-%d-%d" % (
    CFG.MQTT_CLIENT_ID, os.getpid(), int(time.time()) % 1000000)

# 已转发过的事件用于简单去重（避免 broker 重发导致重复入库）
_recent = {}
DEDUP_WINDOW_S = 5


def _dedup_key(topic, payload):
    return "%s|%s" % (topic, payload[:120])


def _is_duplicate(topic, payload):
    now = time.time()
    key = _dedup_key(topic, payload)
    last = _recent.get(key)
    if last is not None and now - last < DEDUP_WINDOW_S:
        return True
    _recent[key] = now
    # 清理过期记录，防止内存无限增长
    if len(_recent) > 200:
        for k in [k for k, v in _recent.items() if now - v > DEDUP_WINDOW_S]:
            _recent.pop(k, None)
    return False


def _api_headers():
    """
    构造访问后端设备接口所需的请求头。

    服务器端已为设备接口（/api/event、/api/heartbeat）启用 API Key 认证，
    桥接服务作为"程序调用方"必须携带密钥。
    密钥由服务器首次运行时自动生成，保存在 device_config.json 中，
    本服务与后端共用同一份配置，因此可直接读取。
    """
    if _API_KEY:
        return {"X-API-Key": _API_KEY}
    return {}


def forward_to_backend(event_type, info):
    """把 MQTT 消息转成 Flask /api/event 认识的 JSON 结构"""
    body = {"type": event_type, "info": info}
    try:
        r = requests.post(CFG.SERVER_EVENT_URL, json=body,
                          headers=_api_headers(), timeout=5)
        if r.status_code == 200:
            print("  → 已转发到后端: %s" % r.json().get("time", ""))
            return True
        if r.status_code == 403:
            print("  → 后端拒绝访问（403）：API Key 不匹配。")
            print("     请确认本服务与后端使用的是同一份 config.py / 配置目录，")
            print("     并在后端首次启动后重启本服务以加载密钥。")
            return False
        print("  → 后端返回异常状态码 %s: %s" % (r.status_code, r.text[:200]))
    except requests.exceptions.RequestException as e:
        print("  → 转发失败（后端没启动或地址不对？）: %s" % e)
    return False


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        print("已连接 MQTT broker: %s:%s" % (CFG.MQTT_HOST, CFG.MQTT_PORT))
        for t, q in SUB_TOPICS:
            client.subscribe(t, qos=q)
            print("已订阅: %s" % t)
    else:
        print("MQTT 连接失败，返回码:", rc)


def on_disconnect(client, userdata, *args):
    """
    断开回调，兼容 paho-mqtt 1.x 与 2.x 两种签名。

    1.x: on_disconnect(client, userdata, rc)
    2.x: on_disconnect(client, userdata, disconnect_flags, reason_code, properties)

    注意：签名不匹配会导致回调抛出 TypeError，
    进而被上层捕获并触发重连，表现为"启动后第一次连接总是失败"。
    因此这里使用可变参数，两种版本都能正常处理。
    """
    rc = None
    # 2.x 中 reason_code 位于第 2 个位置参数（索引 1）
    if len(args) >= 2:
        rc = args[1]
    elif len(args) == 1:
        rc = args[0]
    # 判定是否为异常断开：0 与 ReasonCode(0) 均视为正常
    try:
        abnormal = (rc is not None) and (int(rc) != 0)
    except (TypeError, ValueError):
        # reason_code 可能不是可转 int 的对象，用其字符串判断
        abnormal = (rc is not None) and ("Normal" not in str(rc))
    if abnormal:
        print("MQTT 意外断开（%s），正在自动重连..." % rc)


def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode("utf-8")
    except Exception as e:
        print("载荷解码失败:", e)
        return

    print("[收到] %s : %s" % (msg.topic, payload))

    try:
        data = json.loads(payload)
    except Exception:
        print("  非 JSON 载荷，忽略")
        return

    if _is_duplicate(msg.topic, payload):
        print("  重复消息，跳过")
        return

    if msg.topic.endswith("/event"):
        event_type = str(data.get("type", "unknown"))
        info = dict(data)
        info.pop("type", None)
        # 取消事件不入库展示（只入库跌倒），需要记录可删掉这段
        if event_type == "cancel":
            print("  取消事件，不入库")
            return
        forward_to_backend(event_type, info)
    else:
        # 实时数据：不入库，避免数据库被 1 秒一条的数据撑爆；
        # 只转发给后端的内存缓存，用于网页「设备在线」显示
        try:
            requests.post(CFG.SERVER_HEARTBEAT_URL, json=data,
                          headers=_api_headers(), timeout=3)
        except requests.exceptions.RequestException:
            pass


def main():
    print("=" * 60)
    print(" MQTT → Flask 桥接服务")
    print(" 订阅前缀 : %s/+/..." % CFG.TOPIC_BASE)
    print(" 后端地址 : %s" % CFG.SERVER_EVENT_URL)
    if _API_KEY:
        print(" 接口密钥 : 已加载 (%s...)" % _API_KEY[:8])
    else:
        print(" 接口密钥 : 未找到！")
        print("            后端首次启动后会生成 device_config.json，")
        print("            届时重启本服务即可自动加载。")
    print("=" * 60)

    if _CALLBACK_API is not None:
        client = mqtt.Client(callback_api_version=_CALLBACK_API,
                             client_id=_BRIDGE_CLIENT_ID,
                             clean_session=True)
    else:
        client = mqtt.Client(client_id=_BRIDGE_CLIENT_ID, clean_session=True)
    if CFG.MQTT_USER:
        client.username_pw_set(CFG.MQTT_USER, CFG.MQTT_PASS)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    # 断线自动重连（指数退避由 paho 内部处理）
    while True:
        try:
            client.connect(CFG.MQTT_HOST, CFG.MQTT_PORT, keepalive=60)
            client.loop_forever()
        except KeyboardInterrupt:
            print("\n手动停止")
            break
        except Exception as e:
            print("连接异常: %s，5 秒后重试" % e)
            time.sleep(5)


if __name__ == "__main__":
    main()
