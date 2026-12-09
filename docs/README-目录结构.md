# 仓库结构说明

> 这份文档说明仓库里每个目录放什么、为什么这么分，以及本地怎么跑起来。

## 一、目录结构

```text
.
├─ firmware/                 # ESP32-C3 板端（MicroPython）
│  ├─ esp32-c3代码.py         # 主固件：采集 / 判定 / 上报 / 重连 / 按键 / OLED
│  └─ config.py              # 共享配置：WiFi、MQTT、OneNET、服务器地址
├─ server/                   # PC / 云服务器端
│  ├─ 服务器.py               # Flask + SQLite：登录、设备、事件、注册、通知设置
│  ├─ mqtt_bridge.py         # MQTT 订阅 → 事件 HTTP 上报
│  ├─ notify.py              # 通知通道：短信 / 电话 / 微信 / 邮件
│  ├─ config.py              # 与板端共享的配置（两边必须保持一致）
│  └─ device_config.json     # 设备/联系人/登录/密钥（首次运行自动生成）
├─ tools/                    # 硬件与链路自检脚本
│  ├─ hardware_check.py      # 硬件自检
│  ├─ mpu6050.py             # 传感器读数
│  ├─ key_test.py / button_check.py   # 按键与电平
│  ├─ mqtt_test.py / mqtt_debug4.py / mirror_test.py / broker_stress.py  # 链路与 broker 稳定性
│  ├─ onenet_probe.py / onenet_setup.py / onenet_verify.py             # OneNET 接入
│  └─ 汇总统计.py             # 采集数据汇总
├─ docs/                     # 交接文档、代码解析、实施手册、运维速查
├─ README.md
├─ LICENSE
└─ .gitignore
```

## 二、为什么 `config.py` 有两份

板端（MicroPython）和服务器端（电脑/云）**各放一份、内容必须一致**：

- 板端用它拿 WiFi、MQTT broker、OneNET 参数；
- 服务器端用它拿 MQTT 订阅参数和后端地址。

两边不一致时，最典型的症状是「板子在发数据、网页没有数据」——因为 MQTT 主题对不上，发布者和订阅者根本不在同一个频道上。所以改配置时**两边一起改**。

## 三、运行时文件

数据库 `events.db`、通知临时文件、`device_config.json` 里的密钥，都是**首次运行自动生成**的，不入库（见 `.gitignore`）：

- `events.db`：SQLite 事件库，首次启动建表；
- `device_config.json` 的 `secret_key` / `api_key` / `login_pass` / `register_code`：留空启动时自动生成并在终端打印。

## 四、本地怎么跑起来

```powershell
# 服务端
pip install paho-mqtt flask
python server/服务器.py
# 浏览器打开 http://127.0.0.1:5000

# 板端：把 firmware/ 下两个文件烧到 ESP32-C3（主文件另存为 main.py，可开机自启）
# 自检：先跑 hardware_check.py 确认接线，再跑 mqtt_test.py 确认链路
```

## 五、改文档时注意

- 改 `config.py` 的地址/主题后，`firmware/` 和 `server/` 两份都要同步；
- 改 README 里的验收数字时，以 `docs/` 里交接文档记录的口径为准。
