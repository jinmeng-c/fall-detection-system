# -*- coding: utf-8 -*-
"""
跌倒检测终端 —— ESP32-C3 MicroPython 固件（定稿版）
================================================================
架构（三层：设备 → 云平台 → python后端 → web网页）

    MPU6050 ──I2C──> ESP32-C3 ──MQTT──> broker.emqx.io
                                            │
                              订阅 ────────┘
                                ↓
                        mqtt_bridge.py ──HTTP──> Flask(服务器.py) ──> H5网页
                                                      │
                                                      └──> notify.py ──> 短信/电话/微信

    ESP32 同时把数据发一份到 OneNET（用于控制台展示产品ID/设备在线/数据曲线）

================================================================
功能清单
----------------------------------------------------------------
  [检测]  双阈值跌倒判定：失重(<0.5g) → 撞击(>2.5g)，1秒时间窗口
  [防误报] 10 秒预报警确认期，期间按按键可取消；超时才真正上报
  [报警]  蜂鸣器提示 + MQTT 上报事件主题 + OneNET 上报
  [网络]  WiFi 断线自动重连；MQTT 掉线重建；保活 ping；重连节流
  [按键]  上电自动识别极性（高/低有效都能用）+ 50ms 双确认抗抖动
  [显示]  SSD1306 OLED（可选，接了才启用）

★ 重要设计约束：MQTT 报文必须是纯 ASCII
----------------------------------------------------------------
  实测结论：报文里只要含【原始的非 ASCII 字节】（如中文直接 UTF-8 编码），
  broker 会在几条消息后断开连接，表现为
      「MQTT 已连接 → 发 3 条成功 → 之后永久 ECONNRESET」
  同样内容写成 ASCII（"normal" 或 "\u6b63\u5e38"）则完全正常。
  因此：设备侧一律发送 ASCII，中文只在串口/OLED/网页显示。
  所有上行报文都经过 _pub / _pub_evt 做强制 ASCII 处理。
================================================================
需要传到板子上的文件
    config.py          ——  WiFi / MQTT / OneNET 参数（必须）
    esp32-c3代码.py     ——  本文件（必须）
    mpu6050.py         ——  MPU6050 驱动，仅 hardware_check.py 用（可选）
依赖
    umqtt.simple       ——  MQTT 客户端（Thonny → 工具 → 管理包，搜 umqtt）
================================================================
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

try:
    import socket as _socket
except ImportError:
    _socket = None

# ---------- MQTT 客户端（兼容不同 MicroPython 固件的包名）----------
try:
    from umqtt.simple import MQTTClient
    _MQTT_LIB = "umqtt.simple"
except ImportError:
    try:
        from mqtt.simple import MQTTClient
        _MQTT_LIB = "mqtt.simple"
    except ImportError:
        from umqtt.robust import MQTTClient
        _MQTT_LIB = "umqtt.robust"

# ---------- 共享配置 ----------
try:
    import config as CFG
except ImportError:
    print("！！找不到 config.py，请把 config.py 一起拷到板子根目录")
    raise

FW_VERSION = "2026-11-fall-detector-v8-kb"


# ============================================================
#  一、引脚定义（按实际接线修改）
# ============================================================
I2C_SDA = 4          # MPU6050 SDA
I2C_SCL = 5          # MPU6050 SCL
BUZZER_PIN = 10      # 蜂鸣器
BUTTON_PIN = 7       # 按键 OUT


# ============================================================
#  二、检测参数
# ============================================================
LOW_G_THRESHOLD = 0.5      # 失重阈值(g)：跌落时合加速度短暂接近 0
HIGH_G_THRESHOLD = 2.5     # 撞击阈值(g)：着地冲击
FALL_WINDOW_MS = 1000      # 失重 → 撞击 的允许时间窗口
CONFIRM_MS = 10000         # 预报警确认时长，期间可长按按键取消
ALARM_HOLD_MS = 15000      # 报警状态保持时长（蜂鸣器+页面显示），之后自动复位
ALARM_COOLDOWN_MS = 60000  # 报警后的冷却时间，防止同一次跌倒被反复上报
DATA_PUBLISH_MS = 1000     # 实时数据上报间隔(ms)
ONENET_DEMO_FAST = True    # 演示模式：OneNET 曲线加密，便于展示跌倒全过程
ONENET_PUBLISH_MS = 300 if ONENET_DEMO_FAST else 1000
#   演示模式 300ms：一次跌倒(1~2 秒)能采到 4~7 个点，曲线能看出"失重→撞击"的形状
#   平时 1000ms：省流量。
WIFI_RETRY_MS = 10000      # WiFi 掉线检查间隔
WIFI_MAX_FAIL_BEFORE_RESTART = 6   # 连续失败这么多次就重启自愈（约 1 分钟）
MQTT_PING_MS = 20000       # MQTT 保活 ping 间隔（须 < keepalive）
MQTT_RECONNECT_GAP_MS = 5000   # 两次重连之间的最小间隔，避免被 broker 限流
MQTT_SOCK_TIMEOUT_S = 3        # ★socket 读写超时：网络抖动时 publish 不许无限期阻塞主循环
BUZZER_BEEP_MS = 200       # 预报警期间蜂鸣器断续周期
BTN_DEBOUNCE_MS = 50       # 按键电平需持续这么久才算真按下
BTN_LONG_MS = 1250         # 长按判定时长：达到这么久才算「长按」动作
BTN_STUCK_MS = 3000        # ★长按达成后仍继续按住超过这么久 → 判定按键被压住（如跌倒后身体压住），转报警
BTN_SHORT_BEEP_MS = 80     # 按下瞬间的确认短鸣
BTN_LONG_BEEP_MS = 300     # 长按达成（执行动作）的提示长鸣
STAT_PRINT_MS = 60000      # 运行统计打印间隔
WIFI_POWERSAVE_OFF = True  # 关闭 WiFi 省电（长连接必须关，否则易 ECONNRESET）

# 手动强制按键极性：None=自动识别；True=按下为高；False=按下为低
BTN_FORCE_ACTIVE_HIGH = True


# ============================================================
#  三、MQTT 客户端 ID
#  ★ 必须每次启动唯一！
#    固定 client_id 若在 broker 上残留旧会话，新连接会收到 CONNACK 后
#    立刻被 RST，表现为「MQTT 已连接 → 一 publish 就 ECONNRESET」。
# ============================================================
def _make_client_id():
    chip = "0000"
    try:
        import machine
        try:
            import ubinascii
        except ImportError:
            import binascii as ubinascii
        chip = ubinascii.hexlify(machine.unique_id()).decode()[-6:]
    except Exception:
        pass
    return "%s-%s-%d" % (CFG.DEVICE_ID, chip, time.ticks_ms() % 1000000)


_MQTT_CLIENT_ID = _make_client_id()

_client = None
_broker_ip = None
_last_ping_ms = 0
_last_reconnect_ms = 0

# 运行状态统计
_stat = {"data_sent": 0, "event_sent": 0, "mqtt_fail": 0, "onenet_sent": 0}
# 历史最低空闲内存：用启动时的值作为初始水位，便于观察是否持续下降
try:
    _mem_min = gc.mem_free()
except Exception:
    _mem_min = 0


# ============================================================
#  四、MPU6050
# ============================================================
MPU6050_ADDR = 0x68
_mpu_ok = False

try:
    i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=400000)
    i2c.writeto_mem(MPU6050_ADDR, 0x6B, b'\x00')   # 唤醒
    time.sleep_ms(20)
    i2c.writeto_mem(MPU6050_ADDR, 0x1C, b'\x10')   # 加速度 ±8g（4096 LSB/g）
    i2c.writeto_mem(MPU6050_ADDR, 0x1B, b'\x00')   # 陀螺仪 ±250°/s（预留）
    time.sleep_ms(50)
    _mpu_ok = MPU6050_ADDR in i2c.scan()
except Exception as e:
    print("！MPU6050 初始化失败:", e)
    _mpu_ok = False


def _read_word(reg):
    data = i2c.readfrom_mem(MPU6050_ADDR, reg, 2)
    val = (data[0] << 8) | data[1]
    return val - 0x10000 if val >= 0x8000 else val


def read_acc():
    """返回以 g 为单位的加速度 (ax, ay, az)，±8g 量程 → 4096 LSB/g"""
    return (_read_word(0x3B) / 4096.0,
            _read_word(0x3D) / 4096.0,
            _read_word(0x3F) / 4096.0)


# ============================================================
#  五、蜂鸣器 / 按键 / OLED
# ============================================================
buzzer = Pin(BUZZER_PIN, Pin.OUT)
buzzer.value(0)

# ---------- OLED（可选）----------
oled = None
try:
    from ssd1306 import SSD1306_I2C
    oled = SSD1306_I2C(128, 64, i2c)
    oled.fill(0)
    oled.text("Fall Detector", 0, 0)
    oled.text("booting...", 0, 16)
    oled.show()
except Exception:
    oled = None


def oled_show(line1, line2=""):
    if oled is None:
        return
    try:
        oled.fill(0)
        oled.text(str(line1)[:16], 0, 0)
        oled.text(str(line2)[:16], 0, 16)
        oled.show()
    except Exception:
        pass


# ---------- 按键极性自动识别 ----------
def _detect_button_polarity():
    """
    在【按键松开】状态下测量，判断按下对应高电平还是低电平。
    3 脚按键模块的 OUT 是主动驱动的，会盖过芯片内部上下拉，
    所以"上拉=下拉"是常见现象，此时用绝对电平判断。
    """
    def _read(mode):
        try:
            p = Pin(BUTTON_PIN, Pin.IN, mode)
            time.sleep_ms(40)
            return p.value()
        except Exception:
            return None

    up = _read(Pin.PULL_UP)
    down = _read(Pin.PULL_DOWN)

    if up == 1 and down == 0:
        return False, "松开=高 → 按下=低（标准上拉接法）"
    if up == 0 and down == 1:
        return True, "松开=低 → 按下=高（标准下拉接法）"
    if up == 1 and down == 1:
        return False, "松开=高 → 按下=低（引脚被外部拉高，主动驱动模块）"
    if up == 0 and down == 0:
        return True, "松开=低 → 按下=高（引脚被外部拉低，主动驱动模块）"
    return False, "！引脚读数异常（up=%s down=%s）" % (up, down)


if BTN_FORCE_ACTIVE_HIGH is not None:
    BUTTON_ACTIVE_HIGH = BTN_FORCE_ACTIVE_HIGH
    _btn_note = "手动强制：按下为%s" % ("高" if BTN_FORCE_ACTIVE_HIGH else "低")
else:
    BUTTON_ACTIVE_HIGH, _btn_note = _detect_button_polarity()

button = Pin(BUTTON_PIN, Pin.IN,
             Pin.PULL_DOWN if BUTTON_ACTIVE_HIGH else Pin.PULL_UP)


def button_pressed():
    """双确认读键：连续 BTN_DEBOUNCE_MS 都处于按下电平才算真按下"""
    start = time.ticks_ms()
    while True:
        v = button.value()
        is_press = (v == 1) if BUTTON_ACTIVE_HIGH else (v == 0)
        if not is_press:
            return False
        if time.ticks_diff(time.ticks_ms(), start) >= BTN_DEBOUNCE_MS:
            return True
        time.sleep_ms(5)


# ============================================================
#  六、WiFi
# ============================================================
wlan = network.WLAN(network.STA_IF)


def _disable_wifi_powersave():
    """
    关闭 WiFi 省电。长连接必须关：
    省电模式下射频会在收发间隙休眠，TCP 包被丢，broker 等超时后直接 RST。
    """
    if not WIFI_POWERSAVE_OFF:
        return
    try:
        wlan.config(pm=0)     # 0 = WIFI_PS_NONE
    except Exception:
        pass                  # 部分固件不支持，忽略


_wifi_fail = 0                 # 连续连接失败次数（一旦连上就清零）


def _wifi_maybe_restart():
    """连续失败太多次就重启一次板子，避免卡在坏状态里永远连不上。"""
    global _wifi_fail
    if _wifi_fail < WIFI_MAX_FAIL_BEFORE_RESTART:
        return
    print("！！WiFi 连续 %d 次连接失败，重启板子自愈（重启后会自动重连）" % _wifi_fail)
    time.sleep(1)
    try:
        import machine
        machine.reset()
    except Exception:
        _wifi_fail = 0


def wifi_connect(timeout_s=20):
    """连接 WiFi。

    ★关键：每次连接前必须先把接口复位。
      直接 active(True) 后立刻 connect()，射频还没就绪，ESP-IDF 返回
      ESP_ERR_WIFI_STATE，MicroPython 抛 "Wifi Internal State Error"。
      而失败后如果【不复位】就重试，会一直卡在这个状态里，表现为：
      「上电 / 按 RST 时在线，掉线一次之后就再也连不上」。
    """
    global _wifi_fail
    if wlan.isconnected():
        _wifi_fail = 0
        _disable_wifi_powersave()   # 已连上也要确保省电已关
        return True

    # ① 彻底复位接口
    try:
        wlan.disconnect()
    except Exception:
        pass
    try:
        wlan.active(False)
        time.sleep(0.5)
        wlan.active(True)
        time.sleep(0.8)             # 等射频初始化完成，别急着 connect
        _disable_wifi_powersave()
    except Exception as e:
        print("WiFi 初始化异常:", e)

    # ② 发起连接
    try:
        wlan.connect(CFG.WIFI_SSID, CFG.WIFI_PASS)
        print("WiFi 连接中:", CFG.WIFI_SSID)
    except Exception as e:
        print("WiFi 连接异常:", e)
        try:
            wlan.active(False)
        except Exception:
            pass
        _wifi_fail += 1
        _wifi_maybe_restart()
        return False

    # ③ 等结果
    for _ in range(int(timeout_s * 2)):
        if wlan.isconnected():
            _wifi_fail = 0
            print("WiFi 已连接，IP =", wlan.ifconfig()[0])
            _disable_wifi_powersave()
            return True
        time.sleep(0.5)

    print("WiFi 连接失败（检查 SSID/密码；必须 2.4 GHz 且 WPA2）")
    try:
        wlan.active(False)
    except Exception:
        pass
    _wifi_fail += 1
    _wifi_maybe_restart()
    return False


# ============================================================
#  七、时间戳
# ============================================================
def now_str():
    try:
        t = time.localtime()
        if t[0] < 2020:      # 未同步 NTP，年份还是 2000
            raise ValueError
        return "%04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])
    except Exception:
        return "uptime+%dms" % time.ticks_ms()


# ============================================================
#  八、MQTT 客户端（断线自动重建）
# ============================================================
def _resolve_broker():
    """把 broker 域名解析成 IP 并缓存（减少每次重连的 DNS 开销）"""
    global _broker_ip
    if _broker_ip:
        return _broker_ip
    if _socket is None:
        return CFG.MQTT_HOST
    try:
        _broker_ip = _socket.getaddrinfo(CFG.MQTT_HOST, CFG.MQTT_PORT)[0][-1][0]
        print("broker IP:", _broker_ip)
    except Exception as e:
        print("DNS 解析失败，直接用域名:", e)
        return CFG.MQTT_HOST
    return _broker_ip


def _close_client():
    """先 disconnect 再 close，避免残留 socket 吃内存"""
    global _client
    if _client is not None:
        try:
            _client.disconnect()
        except Exception:
            pass
        try:
            _client.sock.close()
        except Exception:
            pass
    _client = None


# ============================================================
#  ★ 报文强制 ASCII 化 —— 本项目的关键教训
# ------------------------------------------------------------
#  实测结论（真实 ESP32-C3 + broker.emqx.io 上反复验证）：
#    报文里只要出现【原始的非 ASCII 字节】（例如中文的直接 UTF-8 编码），
#    broker 会在几条之后断开连接，表现为
#        「MQTT 已连接 → 发 3 条成功 → 之后永久 ECONNRESET」
#    同样内容写成 ASCII（纯转义序列）则完全正常。
#
#  ⚠️ 注意：MicroPython 的 ujson.dumps() 【不支持 ensure_ascii 参数】
#     （标准库 json 支持，ujson 只接 separators），
#     所以这里必须自己做转义，见 _to_ascii()。
#
#  所有上行报文统一走 _pub / _pub_evt，从机制上杜绝非 ASCII 字节。
#  以后新增字段时【不要】直接把中文塞进 payload，中文只在串口/OLED/网页显示。
# ============================================================
def _to_ascii(s):
    """
    把字符串里所有非 ASCII 字符转成 \\uXXXX 转义，返回纯 ASCII 字符串。
    不依赖 str.encode / 命令式 JSON 参数，兼容所有 MicroPython 固件。
    """
    out = []
    for ch in s:
        c = ord(ch)
        if c < 128:
            out.append(ch)
        elif c <= 0xFFFF:
            out.append("\\u%04x" % c)
        else:                                   # 超出 BMP 的字符用代理对
            c -= 0x10000
            hi = 0xD800 + (c >> 10)
            lo = 0xDC00 + (c & 0x3FF)
            out.append("\\u%04x\\u%04x" % (hi, lo))
    return "".join(out)


def _dumps(obj):
    """
    MicroPython 安全的 JSON 序列化，并保证结果是纯 ASCII。

    注意：ujson.dumps() 只支持 separators 参数，
          不支持标准库 json 的 ensure_ascii / indent 等，
          所以这里用 separators 紧凑输出 + _to_ascii() 手工转义。
    """
    try:
        text = json.dumps(obj, separators=(",", ":"))
    except TypeError:
        text = json.dumps(obj)          # 极老固件连 separators 都不支持
    return _to_ascii(text)


def _pub(topic, obj):
    """发布一个 dict，保证报文 100% 是 ASCII 字节"""
    return mqtt_publish(topic, _dumps(obj))


_pending_events = []       # 发布失败的事件先缓存，链路恢复后补发（最多 5 条）


def _pub_evt(obj):
    """发布事件。★事件比实时数据重要：发不出去就排队，等重连后补发。"""
    if _pub(CFG.TOPIC_EVENT, obj):
        return True
    if len(_pending_events) < 5:
        _pending_events.append(obj)
        print("！！事件发布失败，已缓存待补发（队列 %d/5）" % len(_pending_events))
    else:
        print("！！事件发布失败，且缓存已满（队列 5/5），本条丢弃")
    return False


def _flush_pending_events():
    """把缓存的事件补发出去；链路还没恢复就留着下次再试。"""
    while _pending_events:
        obj = _pending_events[0]
        if not _pub(CFG.TOPIC_EVENT, obj):
            return
        _pending_events.pop(0)
        print("已补发缓存事件，剩余 %d 条" % len(_pending_events))


_mqtt_conn_fail = 0        # MQTT 建连连续失败次数


def _force_wifi_reset():
    """兜底：WiFi 显示已连、但 TCP 实际不通（半死连接）时硬复位射频。"""
    print("  → 强制复位 WiFi 射频后重试")
    try:
        wlan.disconnect()
    except Exception:
        pass
    try:
        wlan.active(False)
        time.sleep(0.5)
        wlan.active(True)
        time.sleep(0.8)
        _disable_wifi_powersave()
    except Exception:
        pass


def mqtt_client():
    """返回可用客户端；失败返回 None（不影响本地检测与蜂鸣器）"""
    global _client, _last_ping_ms, _last_reconnect_ms, _mqtt_conn_fail

    if _client is not None:
        return _client
    if not wlan.isconnected():
        return None

    now = time.ticks_ms()
    if _last_reconnect_ms and time.ticks_diff(now, _last_reconnect_ms) < MQTT_RECONNECT_GAP_MS:
        return None                      # 重连节流

    host = _resolve_broker()
    try:
        c = MQTTClient(_MQTT_CLIENT_ID, host, port=CFG.MQTT_PORT,
                       user=CFG.MQTT_USER or None,
                       password=CFG.MQTT_PASS or None,
                       keepalive=60)
        c.connect()
        # ★ 关键：给 socket 设超时。
        #   不设的话，一旦链路半死（WiFi 显示已连、实际发不出去），
        #   publish 里的 sock.write 会一直阻塞，主循环冻住 ——
        #   表现就是：网页离线、按键按了没反应、连提示音都不响。
        try:
            c.sock.settimeout(MQTT_SOCK_TIMEOUT_S)
        except Exception:
            pass
        _client = c
        _mqtt_conn_fail = 0
        _last_ping_ms = time.ticks_ms()
        print("MQTT 已连接: %s (%s)" % (CFG.MQTT_HOST, host))
        return c
    except Exception as e:
        print("MQTT 连接失败:", e)
        _close_client()
        _last_reconnect_ms = time.ticks_ms()
        _mqtt_conn_fail += 1
        # 连不上 6 次（约 30 秒）：先复位射频；连不上 18 次（约 90 秒）：重启板子
        if _mqtt_conn_fail % 6 == 0:
            _force_wifi_reset()
        if _mqtt_conn_fail >= 18:
            print("！！MQTT 连续 18 次连接失败，重启板子自愈")
            time.sleep(1)
            try:
                import machine
                machine.reset()
            except Exception:
                _mqtt_conn_fail = 0
        return None


def mqtt_publish(topic, payload):
    """发布消息；首次失败会立刻重连再试一次，仍失败则丢弃（不阻塞主循环）"""
    global _last_reconnect_ms
    for attempt in (1, 2):
        c = mqtt_client()
        if c is None:
            return False
        try:
            c.publish(topic, payload)
            return True
        except Exception as e:
            print("MQTT 发布失败(第%d次): %s" % (attempt, e))
            _close_client()
            # 允许立刻重连重试：把上次重连时间推得足够远，而不是清零
            _last_reconnect_ms = time.ticks_add(time.ticks_ms(),
                                                -MQTT_RECONNECT_GAP_MS)
            _stat["mqtt_fail"] += 1
            time.sleep_ms(300)
    return False


def mqtt_tick():
    """主循环定期调用：保活 ping + 掉线检测"""
    global _last_ping_ms
    if _client is None:
        return
    if time.ticks_diff(time.ticks_ms(), _last_ping_ms) >= MQTT_PING_MS:
        _last_ping_ms = time.ticks_ms()
        try:
            _client.ping()
        except Exception as e:
            print("MQTT ping 失败，视为掉线:", e)
            _close_client()


# ============================================================
#  九、OneNET 上报（可选；未配三元组自动跳过）
# ============================================================
_onenet = None
_onenet_ready = bool(CFG.ONENET_ENABLE and CFG.ONENET_PRODUCT_ID
                     and CFG.ONENET_DEVICE_NAME and CFG.ONENET_AUTH_INFO)
_last_onenet_ms = 0
_onenet_retry_at = 0    # 连接失败后的重试时刻（退避，避免每轮都卡在 connect 上）
_onenet_id = 0          # OneNET 消息ID，需为递增整数（报文里转成字符串）

# ★ 上报浮点数保留的小数位数，必须与 OneNET 物模型里的【步长】匹配：
#     步长 0.01  → 这里填 2
#     步长 0.001 → 这里填 3   ← 本项目用这个，保留加速度千分位精度
#   填大了平台会回 code 2254 "float not conform step"
ONENET_FLOAT_DIGITS = 3


def _onenet_client():
    """
    连接 OneNET MQTT 物联网套件。

    接入参数（依据 OneNET 官方《设备接入》文档）：
        Client ID = 设备名称
        User Name = 产品ID
        Password  = token（用设备密钥按算法算出，不是密钥原文！）
                    token 由电脑上的 onenet_setup.py 生成后填入 config.py
    """
    global _onenet, _onenet_retry_at
    if not _onenet_ready or not wlan.isconnected():
        return None
    if _onenet is not None:
        return _onenet
    # ★连接失败后退避 60 秒：否则每 0.3 秒就重连一次，每次都要等 TCP 超时，
    #   主循环会被彻底卡死（表现为按键无反应、蜂鸣器不响）
    if _onenet_retry_at and time.ticks_diff(time.ticks_ms(), _onenet_retry_at) < 0:
        return None
    try:
        c = MQTTClient(CFG.ONENET_DEVICE_NAME, CFG.ONENET_HOST,
                       port=CFG.ONENET_PORT,
                       user=CFG.ONENET_PRODUCT_ID,
                       password=CFG.ONENET_AUTH_INFO,
                       keepalive=60)
        c.connect()
        try:
            c.sock.settimeout(MQTT_SOCK_TIMEOUT_S)
        except Exception:
            pass
        _onenet = c
        _onenet_retry_at = 0
        print("OneNET 已连接（设备名=%s）" % CFG.ONENET_DEVICE_NAME)
        return c
    except Exception as e:
        print("OneNET 连接失败（60 秒后重试，不影响其他功能）:", e)
        _onenet = None
        _onenet_retry_at = time.ticks_ms() + 60000
        return False


def onenet_publish(params):
    """
    上报属性到 OneNET（★ 新版 OneNET Studio + 物模型 协议）

    实测确认（onenet_probe.py 的结果）：
        topic:   $sys/{产品ID}/{设备名称}/thing/property/post
        payload: {"id":"123","version":"1.0","params":{"mag":{"value":1.02}}}

    与旧版 MQTT套件的区别（旧版已不适用于本账号）：
        - 主题从 dp/post/json 改为 thing/property/post
        - 报文从 {"id":int,"dp":{名:[{"v":值}]}}
          改为 {"id":"字符串","version":"1.0","params":{名:{"value":值}}}
        - 属性名必须先在控制台【物模型】里定义好，否则平台回 2306

    ⚠️ 主题必须完全正确 —— 平台明确说明：
       「设备发布消息到非法 topic 时，平台会断开设备连接」

    params 形如 {"mag": 1.02, "ax": 0.01, "state": 0}
    """
    global _onenet, _onenet_id
    if not _onenet_ready:
        return False
    c = _onenet_client()
    if not c:
        return False

    # 消息ID：新版要求是【字符串】（旧版用整数，实测整数会被拒）
    _onenet_id += 1
    if _onenet_id > 2000000000:
        _onenet_id = 1

    body = {}
    for k, v in params.items():
        # ★ 浮点数精度必须不超过物模型里定义的【步长】，否则平台回
        #   code 2254 "float not conform step"
        #   （例如步长 0.01 时发 1.005 会被拒，因为小数位超了）
        #   这里统一把浮点值取到 ONENET_FLOAT_DIGITS 位小数。
        if isinstance(v, float):
            v = round(v, ONENET_FLOAT_DIGITS)
        body[str(k)] = {"value": v}

    try:
        # 强制 ASCII（属性名与值都保持 ASCII）
        text = _dumps({"id": str(_onenet_id), "version": "1.0", "params": body})
        # ★用 QoS0：QoS1 要等平台回 PUBACK，平台慢/不回包时 publish 会一直等，
        #   把主循环卡死（表现为按键无反应、蜂鸣器不响）。属性上报丢一帧无所谓。
        c.publish(CFG.ONENET_TOPIC_DATA, text, qos=0)
        _stat["onenet_sent"] += 1
        return True
    except Exception as e:
        print("OneNET 发布失败:", e)
        try:
            c.disconnect()
        except Exception:
            pass
        _onenet = None
        return False


# ============================================================
#  十、跌倒检测状态机
# ============================================================
STATE_NORMAL = 0     # 正常
STATE_PRE = 1        # 预报警：疑似跌倒，等待用户取消
STATE_ALARM = 2      # 已上报

# ★ 状态用 ASCII 编码发送，不在 MQTT 报文里放原始 UTF-8 中文字节
#   实测结论：报文含非 ASCII 字节时会触发 broker 断连（ECONNRESET），
#   而同样内容转义成 \uXXXX（纯 ASCII 字节）则完全正常。
#   中文由网页端做映射显示，设备侧一律发 ASCII。
STATE_CODES = {STATE_NORMAL: "normal", STATE_PRE: "pre", STATE_ALARM: "fall"}

state = STATE_NORMAL
low_start = None
pre_start = 0
alarm_start = 0
last_alarm_ms = 0        # 上次报警时刻，用于冷却期判断
alert_count = 0
beep_on = False
last_beep_ms = 0

# ---- 按键长按检测状态 ----
btn_down_ms = None        # 本次按下的起始时刻；None 表示当前没按
btn_long_fired = False    # 本次按下是否已经触发过长按动作
btn_cancel_hold_ms = None  # ★预报警中「长按已达成、等待松手」的起始时刻；用于识别按键被压住
beep_until = 0            # 提示音截止时刻（用于短鸣/长鸣反馈）
last_data_ms = 0
last_wifi_ms = 0
last_stat_ms = time.ticks_ms()   # ★用开机时刻，否则第一次统计会在第一圈就打印，数据条数看着像"只有几条"

current = {"ax": 0.0, "ay": 0.0, "az": 0.0, "mag": 1.0}

# ---- 波形环形缓冲：报警时把最近 2 秒的原始采样随事件一起发出 ----
# 说明：周期上报是 1 秒（或演示时 0.3 秒）一个点，跌倒峰值很可能正好落在两次上报之间，
#       所以报警瞬间补发一段连续采样，事后可完整回放"失重→撞击"的过程。
# 2 秒 @20ms = 100 点；每点存 5 个 float，约 10 KB 内存。
WAVE_BUF_N = 100
_wave = []               # [(ticks_ms, ax, ay, az, mag), ...]


# 让 GC 在累计分配超过该阈值时【自动】回收，不用手动管内存。
# 效果：每次上报产生的临时 JSON 字符串会被及时清掉，
#       空闲内存在一个稳定区间内小幅波动，而不是缓慢下降。
# 若固件不支持 gc.threshold（部分精简固件会没有），忽略即可。
try:
    gc.threshold(4096)
except Exception:
    pass


def _state_text():
    """给串口日志/OLED 用的中文显示"""
    if state == STATE_NORMAL:
        return "正常"
    if state == STATE_PRE:
        return "预报警"
    return "跌倒"


def enter_pre_alert(now, mag):
    global state, pre_start, beep_on, btn_cancel_hold_ms
    state = STATE_PRE
    pre_start = now
    btn_cancel_hold_ms = None      # 新一轮预报警，清掉上一次的「等待松手」
    beep_on = False
    print("★ 疑似跌倒（mag=%.2f）！%d 秒内长按 %.1f 秒并松手可取消"
          % (mag, CONFIRM_MS // 1000, BTN_LONG_MS / 1000.0))
    oled_show("FALL?", "press cancel")


def cancel_alert(reason="手动取消"):
    global state, low_start, beep_on, btn_cancel_hold_ms
    was = state
    state = STATE_NORMAL
    low_start = None
    btn_cancel_hold_ms = None
    beep_on = False
    buzzer.value(0)
    print("报警已复位（%s）" % reason)
    oled_show("Status", "Normal")
    # 只有真的报过警才上报取消事件（纯 ASCII 报文）
    if was == STATE_ALARM:
        _pub_evt({
            "type": "cancel", "reason": reason,
            "d": CFG.DEVICE_ID, "t": now_str(),
        })


def _alarm_done(reason):
    """
    ★ 报警结束，自动回到正常状态。

    为什么需要这个：
      早期版本把 state 留在 STATE_ALARM，只有按按键才能复位，
      结果是——报警后设备永久卡在"跌倒"状态，【再也检测不到下一次跌倒】。
      这是设计缺陷，必须自动复位。

    防重复报警：复位后进入 ALARM_COOLDOWN_MS 冷却期，
    期间即使又检测到疑似跌倒也不重复发短信，避免刷屏。
    """
    global state, low_start, beep_on, last_alarm_ms, btn_cancel_hold_ms
    was = state
    state = STATE_NORMAL
    low_start = None
    btn_cancel_hold_ms = None
    beep_on = False
    buzzer.value(0)
    last_alarm_ms = time.ticks_ms()
    print("报警结束（%s），已自动复位，%d 秒冷却期"
          % (reason, ALARM_COOLDOWN_MS // 1000))
    if oled is not None:
        oled_show("Status", "Normal")


def _beep(ms):
    """提示音：响 ms 毫秒后自动停（不阻塞主循环）"""
    global beep_until
    beep_until = time.ticks_ms() + ms
    buzzer.value(1)


def _beep_tick(now):
    """主循环里每轮调用：到点就关蜂鸣器"""
    global beep_until
    if beep_until and time.ticks_diff(now, beep_until) >= 0:
        beep_until = 0
        buzzer.value(0)


def sos_alarm():
    """老人主动长按按键 → 立即求助，不需要 10 秒确认期"""
    global state, alert_count, beep_on, alarm_start, last_alarm_ms
    state = STATE_ALARM
    alarm_start = time.ticks_ms()
    last_alarm_ms = alarm_start
    alert_count += 1
    beep_on = True
    buzzer.value(1)
    print("=== 手动求助！老人按下按键，立即上报（第%d次）===" % alert_count)
    oled_show("!! SOS !!", "sent")

    evt = {
        "type": "sos",
        "src": "button",
        "d": CFG.DEVICE_ID,
        "t": now_str(),
        "m": round(current["mag"], 3),
        "n": alert_count,
    }
    if _pub_evt(evt):
        _stat["event_sent"] += 1
    onenet_publish({
        "fall": True,
        "state": STATE_ALARM,
        "count": alert_count,
        "mag": round(current["mag"], 3),
        "ax": round(current["ax"], 3),
        "ay": round(current["ay"], 3),
        "az": round(current["az"], 3),
    })


def _wave_snapshot():
    """把环形缓冲整理成紧凑数组：[相对时间ms, ax, ay, az, mag]，保留两位小数。"""
    if not _wave:
        return []
    t0 = _wave[0][0]
    out = []
    for it in _wave:
        out.append([
            time.ticks_diff(it[0], t0),
            round(it[1], 2), round(it[2], 2),
            round(it[3], 2), round(it[4], 2),
        ])
    return out


def raise_alarm(mag, ax, ay, az):
    global state, alert_count, beep_on, alarm_start, last_alarm_ms, btn_cancel_hold_ms
    state = STATE_ALARM
    alarm_start = time.ticks_ms()
    last_alarm_ms = alarm_start
    btn_cancel_hold_ms = None
    alert_count += 1
    beep_on = True
    buzzer.value(1)
    print("=== 确认跌倒！上报云端（第%d次）===" % alert_count)
    oled_show("!! FALL !!", "sent")

    # ★ 纯 ASCII 报文（中文只在串口/OLED 显示，不进 MQTT）
    evt = {
        "type": "fall",
        "src": "algo",
        "d": CFG.DEVICE_ID,
        "t": now_str(),
        "m": round(mag, 3),
        "x": round(ax, 3), "y": round(ay, 3), "z": round(az, 3),
        "n": alert_count,
    }
    # ★附带最近 2 秒的原始采样（20ms 一个点），供网页回放波形并与阈值对照
    #   格式：[相对时间ms, ax, ay, az, mag]，两位小数，约 100 点 / 3 KB
    w = _wave_snapshot()
    if w:
        evt["w"] = w
        print("   已附带波形快照 %d 点（约 %d 字节）" % (len(w), len(str(w))))
    if _pub_evt(evt):
        _stat["event_sent"] += 1
    # 跌倒时额外上报：报警标志 / 跌倒次数 / 三轴
    # 属性名必须与 OneNET 物模型里的标识符一致（否则平台回 2306）
    #
    # ★ fall 是 bool 属性：必须发【JSON 原生布尔 True/False】
    #   实测（onenet_verify.py 对照测试）：
    #     整数 1 / 整数 0 / 字符串 "true"  → 全部被拒，回 code 2271
    #     原生 True / 原生 False           → 平台接受 code 200
    #   state 是 enum 属性，值对应 STATE_NORMAL/PRE/ALARM 的编号
    onenet_publish({
        "fall": True,
        "state": STATE_ALARM,
        "count": alert_count,
        "mag": round(mag, 3),
        "ax": round(ax, 3), "ay": round(ay, 3), "az": round(az, 3),
    })


# ============================================================
#  十一、启动流程
# ============================================================
print("=" * 48)
print(" 跌倒检测固件 %s" % FW_VERSION)
print("=" * 48)
print(" MQTT 库  : %s" % _MQTT_LIB)
print(" 设备ID   : %s" % CFG.DEVICE_ID)
print(" 客户端ID : %s" % _MQTT_CLIENT_ID)
print(" 服务器   : %s:%d" % (CFG.MQTT_HOST, CFG.MQTT_PORT))
print(" 主题前缀 : %s" % CFG.TOPIC_BASE)
print(" OneNET   : %s" % ("已配置" if _onenet_ready
                          else "未配置（自动跳过，不影响其他功能）"))
print(" 按键     : %s" % _btn_note)
print(" MPU6050  : %s" % ("OK" if _mpu_ok else "未检测到！"))
print("=" * 48)

if not _mpu_ok:
    print("！！没检测到 MPU6050，跌倒检测无法工作。")
    print("   请检查 SDA=GPIO%d / SCL=GPIO%d / VCC=3.3V / GND 接线。" % (I2C_SDA, I2C_SCL))
    print("   可以先跑 hardware_check.py 定位问题。")

wifi_ok = wifi_connect()
oled_show("WiFi", "OK" if wifi_ok else "FAIL")

# ---------- 按键上电自检 ----------
if button_pressed():
    print("！！警告：此刻没有操作按键，却检测到'按下'")
    print("   说明按键极性判断错误。请把本文件顶部的")
    print("   BTN_FORCE_ACTIVE_HIGH 改成 %s 再烧一次。" % (not BUTTON_ACTIVE_HIGH))
    oled_show("Button", "ERR")
else:
    print("按键自检: 松开状态正常 ✓")
    oled_show("Status", "Normal")

# ---------- 建立 MQTT 连接 ----------
if wifi_ok:
    mqtt_client()

print("开始采样，周期约 20ms")


# ============================================================
#  十二、主循环
# ============================================================
while True:
    try:
        ax, ay, az = read_acc()
    except Exception as e:
        print("读取 MPU6050 失败，跳过本轮:", e)
        time.sleep_ms(200)
        continue

    mag = math.sqrt(ax * ax + ay * ay + az * az)
    now = time.ticks_ms()

    current["ax"], current["ay"], current["az"], current["mag"] = ax, ay, az, mag

    # 记录到波形缓冲（报警时随事件发出）
    _wave.append((now, ax, ay, az, mag))
    if len(_wave) > WAVE_BUF_N:
        _wave.pop(0)

    pressed = button_pressed()

    # ---------------- 按键长按识别（上升沿/下降沿） ----------------
    # 语义由【当前状态】决定，长按时长统一为 BTN_LONG_MS：
    #   正常    : 长按 → 手动求助(SOS)
    #   预报警  : 长按 → 取消报警（短按只提示，不取消）
    #   报警中  : 长按/短按 → 只给提示（已有报警，不重复上报）
    long_evt = False
    short_evt = False
    if pressed:
        if btn_down_ms is None:
            btn_down_ms = now
            _beep(BTN_SHORT_BEEP_MS)            # 按下瞬间给个反馈
        elif (not btn_long_fired) and \
                time.ticks_diff(now, btn_down_ms) >= BTN_LONG_MS:
            btn_long_fired = True
            long_evt = True
    else:
        if btn_down_ms is not None:
            held = time.ticks_diff(now, btn_down_ms)
            if not btn_long_fired and held < BTN_LONG_MS:
                short_evt = True
            btn_down_ms = None
            btn_long_fired = False

    if long_evt:
        _beep(BTN_LONG_BEEP_MS)                 # 长按达成，长鸣反馈

    # ---------------- 跌倒判定状态机 ----------------
    if state == STATE_NORMAL:
        if long_evt:
            # 按键求助在任意状态（含冷却期）均有效：
            # 冷却期只屏蔽算法判定，不屏蔽人工求助 —— 求助可达性优先
            sos_alarm()                         # 老人主动求助，立即上报
        elif short_evt:
            print("短按：如需求助请长按 %.2f 秒" % (BTN_LONG_MS / 1000.0))
        else:
            # 冷却期内不做跌倒判定，避免同一次跌倒被反复上报
            in_cooldown = (last_alarm_ms and
                           time.ticks_diff(now, last_alarm_ms) < ALARM_COOLDOWN_MS)
            if in_cooldown:
                low_start = None
            elif mag < LOW_G_THRESHOLD and low_start is None:
                low_start = now                 # 记录失重起点
            elif low_start is not None:
                elapsed = time.ticks_diff(now, low_start)
                if mag > HIGH_G_THRESHOLD and elapsed <= FALL_WINDOW_MS:
                    low_start = None
                    enter_pre_alert(now, mag)   # 窗口内撞击 → 疑似跌倒
                elif elapsed > FALL_WINDOW_MS:
                    low_start = None            # 超窗口无撞击 → 不算跌倒

    elif state == STATE_PRE:
        if long_evt:
            # ★ 长按达成后【不立刻取消】，先进入「等待松手」。
            #   原因：人摔倒后可能整个人压在按键上，按键被持续按住会被误当成
            #   "我要取消"，把真正的告警掐掉。所以取消必须由【松手】来确认。
            btn_cancel_hold_ms = now
            print("长按已达成：松手=取消；若继续按住超过 %.1f 秒，判定按键被压住 → 直接报警"
                  % (BTN_STUCK_MS / 1000.0))
            oled_show("release=cancel", "hold>%.0fs=alarm" % (BTN_STUCK_MS / 1000.0))
        elif short_evt:
            # 短按不取消：真人跌倒时可能误碰按键，取消权限只给长按
            print("预报警中：短按无效，长按 %.2f 秒并松手可取消" % (BTN_LONG_MS / 1000.0))
        elif btn_cancel_hold_ms is not None:
            # 已经长按达成，正在等松手：松手 → 取消；一直按着 → 判定被压住
            if not pressed:
                cancel_alert("用户长按松手取消")
            elif time.ticks_diff(now, btn_cancel_hold_ms) >= BTN_STUCK_MS:
                btn_cancel_hold_ms = None
                print("！！按键已持续按住 %.1f 秒仍未松开，疑似身体压住按键 → 判为异常，直接报警"
                      % ((BTN_LONG_MS + BTN_STUCK_MS) / 1000.0))
                oled_show("!! STUCK !!", "alarm now")
                raise_alarm(mag, ax, ay, az)
        elif time.ticks_diff(now, pre_start) >= CONFIRM_MS:
            raise_alarm(mag, ax, ay, az)        # 确认跌倒
        else:
            if not beep_until and \
                    time.ticks_diff(now, last_beep_ms) >= BUZZER_BEEP_MS:
                last_beep_ms = now
                beep_on = not beep_on
                buzzer.value(1 if beep_on else 0)

    elif state == STATE_ALARM:
        # 已经报过警，按键只给反馈，不重复上报（两个报警有一个就够）
        if long_evt or short_evt:
            print("报警进行中：按键不再触发新报警")
            _beep(BTN_SHORT_BEEP_MS)
        elif time.ticks_diff(now, alarm_start) >= ALARM_HOLD_MS:
            _alarm_done("报警提示已结束")
        elif beep_on and time.ticks_diff(now, alarm_start) >= 5000:
            beep_on = False
            buzzer.value(0)                     # 响 5 秒后自动停

    # 提示音到点关闭
    _beep_tick(now)

    if state != STATE_PRE and state != STATE_ALARM and beep_on:
        beep_on = False
        buzzer.value(0)

    # ---------------- 周期性上报实时数据 ----------------
    if time.ticks_diff(now, last_data_ms) >= DATA_PUBLISH_MS:
        last_data_ms = now
        # ★ 必须保持纯 ASCII：不要在这里放中文！
        #   实测：报文含非 ASCII 字节会导致 broker 断连(ECONNRESET)。
        #   状态用 normal/pre/fall 表示，网页端负责翻译成中文。
        if _pub(CFG.TOPIC_DATA, {
            "d": CFG.DEVICE_ID,
            "t": now_str(),
            "x": round(ax, 3), "y": round(ay, 3), "z": round(az, 3),
            "m": round(mag, 3),
            "s": STATE_CODES[state],
        }):
            _stat["data_sent"] += 1
        # 每轮上报后主动回收临时对象（json 字符串等），
        # 避免长时间运行后堆碎片累积。开销极小（微秒级）。
        gc.collect()

    # ---------------- OneNET 上报（较慢）----------------
    if time.ticks_diff(now, _last_onenet_ms) >= ONENET_PUBLISH_MS:
        _last_onenet_ms = now
        # 属性名/枚举值必须与物模型一致；state 用整数（0/1/2）
        onenet_publish({
            "mag": round(mag, 3),
            "ax": round(ax, 3), "ay": round(ay, 3), "az": round(az, 3),
            "state": state,
        })

    # ---------------- MQTT 保活 ----------------
    mqtt_tick()

    # 有缓存的事件就尝试补发（链路没恢复时会失败，下轮再试）
    if _pending_events:
        _flush_pending_events()

    # ---------------- WiFi 掉线重连 ----------------
    if time.ticks_diff(now, last_wifi_ms) >= WIFI_RETRY_MS:
        last_wifi_ms = now
        if not wlan.isconnected():
            print("WiFi 掉线，尝试重连...")
            _close_client()
            wifi_connect(timeout_s=10)

    # ---------------- 每 60 秒打印一次运行统计 ----------------
    if time.ticks_diff(now, last_stat_ms) >= STAT_PRINT_MS:
        last_stat_ms = now
        gc.collect()
        free_now = gc.mem_free()
        # 记录历史最低水位：如果它一直不下降，说明内存是"波动"而不是"泄漏"
        if free_now < _mem_min:
            _mem_min = free_now
        print("[统计] 数据%d条 事件%d条 MQTT失败%d次 OneNET%d条 空闲内存%d 最低水位%d"
              % (_stat["data_sent"], _stat["event_sent"], _stat["mqtt_fail"],
                 _stat["onenet_sent"], free_now, _mem_min))
        # 网络诊断：RSSI 低于 -80 dBm 就会频繁掉线，需换位置或靠近路由器
        try:
            if wlan.isconnected():
                print("       WiFi 已连 IP=%s RSSI=%s dBm  MQTT=%s"
                      % (wlan.ifconfig()[0], wlan.status("rssi"),
                         "在线" if _client is not None else "离线"))
            else:
                print("       WiFi 断开 状态码=%s  MQTT=%s"
                      % (wlan.status(),
                         "在线" if _client is not None else "离线"))
        except Exception:
            pass

    time.sleep_ms(20)
