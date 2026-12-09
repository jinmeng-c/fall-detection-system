# 面向家庭看护的跌倒检测与紧急求助系统

> 系统简介：ESP32-C3 **50 Hz** 采样 → MQTT → 自研桥接 → Flask + SQLite → H5 监控页；双阈值跌倒判定 + 10 s 预报警确认，**46 次算法试验正确率 89.1%**，**连续 15 分钟 885 帧零失败**。

![ESP32](https://img.shields.io/badge/ESP32--C3-MicroPython-E7352C)
![MQTT](https://img.shields.io/badge/MQTT-broker.emqx.io-660066?logo=mqtt&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-3-003B57?logo=sqlite&logoColor=white)

## 1. 系统架构

```text
[JY61 + MPU6050]──I2C──[ESP32-C3 50Hz]──MQTT──[broker.emqx.io]──MQTT──[mqtt_bridge.py]
        │                                                                            │
        │ 蜂鸣器 / 按键取消 / OLED                                                     HTTP（X-API-Key）
        │                                                                            ▼
        └────────────────────── OneNET 旁路（演示曲线）              [Flask 服务器 + SQLite]
                                                                              │
                                                                      H5 监控页  ←  家属/管理员
                                                                              │
                                                                      notify.py → 短信 / 电话 / 微信
```

## 2. 技术栈

| 层 | 选型 | 为什么用它 |
|---|---|---|
| 终端 | ESP32-C3 + MicroPython + MPU6050 | 板载 WiFi，MicroPython 可现场改参数、串口直读调试 |
| 协议 | MQTT（broker.emqx.io） | 弱网下比 HTTP 轮询省电、可断线重连、天然支持多订阅者 |
| 云端旁路 | OneNET（属性上报） | 免费额度够用，用来展示「设备在线 / 数据曲线」 |
| 桥接 | Python + paho-mqtt → HTTP | 把 MQTT 消息落在自研后端，避免被平台绑定 |
| 后端 | Flask + SQLite | 零外部依赖、单文件可跑，家用场景够用 |
| 前端 | 内嵌 H5（无框架） | 手机浏览器直接开，无需装 App |
| 通知 | 腾讯云短信 / 语音 + 邮件 | 可插拔，一个通道失败不影响其余 |

## 3. 核心设计

| 模块 | 设计 |
|---|---|
| 采集 | 50 Hz 读取 MPU6050 三轴加速度 + 陀螺仪，合加速度 `sqrt(ax²+ay²+az²)` |
| 判定 | **双阈值时序法**：失重 `< 0.5 g` 触发候选 → `2 s` 窗口内撞击 `> 2.5 g` 确认跌倒 |
| 防误报 | 10 s 预报警确认期，期间按按键可取消；超时才真正上报（蜂鸣器提示） |
| 链路 | 板子 → MQTT → 桥接 → Flask 事件接口；断网自动重连、保活 ping、重连节流 |
| 存储 | SQLite 事件表 + 设备/用户/家属表，登录与多账号、注册码注册 |
| 通知 | 可插拔通知通道：短信 / 语音电话 / 微信（腾讯云 API，密钥留空由使用者填） |
| 演示 | OneNET 旁路上报属性曲线（`onenet_setup.py` 一键探测地址、生成 token） |

## 4. 验收结果

| 指标 | 结果 | 说明 |
|---|---|---|
| 算法试验 | 46 次试验，正确率 89.1% | 跌倒与日常动作混合样本 |
| 连续运行 | 15 分钟 885 帧，0 次失败 | 长稳测试 |
| 链路稳定性 | 连接中断问题已定位并修复 | 7 组对照实验，报文体积减少约 26% |

### 链路中断问题的处理

联调阶段出现 MQTT 连接数秒即断的现象。我依次排除了 Wi-Fi 信号、broker 侧限流与 QoS 配置，随后以报文内容和采样率为变量做了 7 组对照实验，确认根因是报文中包含未经转义的非 ASCII 字符，broker 因此主动断开连接。修复方式为发送前统一转义为 ASCII，报文体积同时下降约 26%。

## 5. 目录结构

```text
.
├─ firmware/            # ESP32-C3 板端（MicroPython）
│  ├─ esp32-c3代码.py    # 主固件：采集/判定/上报/重连/按键/OLED
│  └─ config.py         # 共享配置：WiFi、MQTT、OneNET、服务器地址
├─ server/              # PC / 云服务器端
│  ├─ 服务器.py          # Flask + SQLite：登录、设备、事件、注册、通知设置
│  ├─ mqtt_bridge.py    # MQTT 订阅 → 事件 HTTP 上报
│  ├─ notify.py         # 短信 / 电话 / 微信通知通道
│  ├─ config.py         # 与板端共享的配置（两边保持一致）
│  └─ device_config.json# 设备/联系人/登录/密钥（首次运行自动生成）
├─ tools/               # 硬件与链路自检脚本（MPU6050、按键、MQTT、OneNET…）
└─ docs/                # 交接文档、代码解析手册、实施手册、上线运维速查
```

## 6. 快速开始

```bash
git clone https://github.com/jinmeng-c/fall-detection-system.git
cd fall-detection-system
python -m venv .venv && .\.venv\Scripts\activate
pip install -r requirements.txt
python server/服务器.py        # 浏览器打开 http://127.0.0.1:5000
```

首次运行会在终端打印**登录密码、API Key、家属注册码**，并生成 `server/device_config.json`（不入库）。

> **完整部署（板端烧录、桥接、上云、通知渠道）请看 [docs/部署指南.md](docs/部署指南.md)**：分「只跑服务端」「接真板子」「上云」三步写，照着做就能落地。

板端：把 `firmware/` 两个文件烧到 ESP32-C3（主文件另存为 `main.py`），然后另开终端跑 `python server/mqtt_bridge.py`。

配置统一在 `config.py`：WiFi 账号密码、MQTT broker、OneNET、服务器地址（本地 `127.0.0.1`，上云改成公网 IP）。
`device_config.json` 里的 `secret_key` / `api_key` / `login_pass` / `register_code` 留空即可，首次运行自动生成。

## 7. 文档

- [`docs/部署指南.md`](docs/部署指南.md) — **从这里开始**：前置条件、依赖、配置、烧录、验证、常见问题
- [`docs/交接文档-20261130.md`](docs/交接文档-20261130.md) — 端到端交接
- [`docs/代码解析手册.md`](docs/代码解析手册.md) — 逐模块代码导读
- [`docs/1019-项目交接文档-v2.md`](docs/1019-项目交接文档-v2.md) — 迭代后的完整交接
- [`docs/1010-实施手册.md`](docs/1010-实施手册.md) — 部署与接线实施手册
- [`docs/速查-上线与运维命令.md`](docs/速查-上线与运维命令.md) — 部署与运维命令

## 8. 脱敏说明

- 板端 WiFi 账号密码、OneNET 设备 token、MQTT 主题前缀（原含学号）、联系人手机号/邮箱、服务器公网 IP **均已替换为示例值**，本地运行前请按自己环境填写。
- 不含运行数据库 `events.db` 与通知临时文件。
