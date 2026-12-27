# daos-companion · 搭子

> 把一台闲置的越狱 iPhone 7 变成 24 小时在线的 AI 语音搭子与苹果风桌面副屏。
>
> `License: GPL-3.0`

![sky idle](docs/screenshots/v5_final_sky_idle.png)

## 这是什么

「搭子」是一套跑在个人电脑上的本地后端 + 一个跑在越狱 iPhone 7 上的原生 WKWebView 壳。
电脑端负责媒体读取、语音合成、大模型对话与各类状态统计；iPhone 作为一块常驻副屏，用一组竖向翻页的卡片展示时钟天气、语音对话、电脑状态、歌词、听歌成分、黑胶氛围与 Token 消耗。

本仓库是从个人自用环境中**脱敏、抽离配置后**整理出的开源副本：真实密钥、内网地址、用户路径、设备标识均已移除，未配置的功能会自动优雅降级，不会因为缺 key 而起不来服务。

## 功能卡片（当前共 7 张）

| 卡片 | 页面 id | 说明 |
| --- | --- | --- |
| 时钟天气 | `clockPage` | 大屏时钟 + 实时天气，城市可在请求中指定 |
| Sky 流体球语音搭子 | `page2` | Canvas 代码绘制的流体球，待机 / 聆听 / 思考 / 说话状态动效，语音对话主界面 |
| 电脑副屏 | `page3` | 当前正在播放的媒体、CPU / GPU / 内存 / 网络下行等本机状态 |
| 歌词 | `lyricPage` | 跟随当前播放歌曲的滚动歌词与进度校准 |
| 耳朵成分表 | `earsPage` | 按曲风统计今日 / 本周听歌时长与常听歌手 |
| 黑胶星云 | `vinylPage` | 封面黑胶盘 / 星云 / 呼吸灯氛围可视化 |
| Token 品牌环图 | `legionPage` | 按 AI 品牌聚合今日 token 消耗 |

> 上表如实对应现有前端；部分高级能力（本地音色克隆、本地语音识别、屏幕视觉、USB 截屏等）依赖可选依赖与对应模型，未安装/未配置时对应功能关闭，不影响其余卡片运行。

## 运行架构

```
┌─────────────────────────────────────────────┐
│  电脑端 Python 后端（http.server，默认 8899）  │
│  · Windows SMTC 媒体会话读取（当前播放）      │
│  · Edge-TTS 语音合成                          │
│  · 配置的大模型 / 视觉 API（key 从 config 读取）│
│  · 听歌统计、成分表、Token 环图本地聚合        │
└─────────────────────────────────────────────┘
                  ▲ 局域网 / 本机端口转发（HTTP）
┌─────────────────┴───────────────────────────┐
│  越狱 iPhone 7（WKWebView 原生壳）           │
│  · 加载后端页面，展示 7 张卡片                │
│  · 麦克风采集 / 叫早兜底守护（手机端脚本）     │
└─────────────────────────────────────────────┘
```

- 后端默认监听 `0.0.0.0:8899`，端口可用环境变量 `DASH_PORT` 覆盖。
- 前端所有接口均走同源相对路径（`/api/...`），不写死后端地址。
- 手机端脚本通过环境变量 `DAOS_PC_IP` 指定电脑地址，默认 `127.0.0.1`（配合本机端口转发）。

## 快速开始

1. 准备 Python 3.10+ 环境（后端在 Windows 上开发测试）。
2. 安装依赖：

   ```bash
   cd backend
   pip install -r requirements.txt
   ```

   `requirements.txt` 中核心依赖默认启用；本地语音识别 / 音色克隆 / SSH / USB 设备等重型可选依赖以注释形式列出，按需取消注释安装。

3. 准备配置：

   ```bash
   cp config.example.json config.json
   ```

   编辑 `config.json`，填入你的 API 密钥、手机 / 电脑地址、本地模型路径等。**未填写的密钥对应功能会自动禁用**，不会抛异常导致服务起不来。`config.json` 已在 `.gitignore` 中，不会被提交。

4. 启动后端：

   ```bash
   python server.py
   ```

5. 访问：
   - 本机浏览器：`http://127.0.0.1:8899/`
   - 同一局域网内的手机 / 平板：`http://电脑局域网IP:8899/`

## iOS 原生壳与越狱相关说明

```
ios/
├── native_app/        # WKWebView 原生壳（纯 C，无 SDK 头文件）
│   ├── app.c
│   ├── test_full.c    # 早期壳链路验证 Demo
│   └── Info.plist
├── daos_app_pkg/      # 打包信息与 entitlements 示例
│   ├── ent_app.plist
│   └── DaosApp.app/Info.plist
├── wake_daemon/       # 麦克风采集 + 唤醒词上行的 root 守护
│   ├── wake_mic.c
│   └── ent_wake.plist
└── phone_scripts/     # 手机端 Python 守护（麦克风服务、叫早兜底）
    ├── mic_service_remote.py
    └── wake8_phone_guard.py
```

- **壳实现**：`app.c` 用纯 C 直接调用 Objective-C runtime 创建 `UIWindow` / `WKWebView`，加载后端页面；状态栏隐藏通过 `prefersStatusBarHidden` 实现（非 Theos tweak）；相机 / 麦克风用途在 `Info.plist` 中声明。
- **隐藏状态栏**：由壳内视图控制器方法直接返回，未附带独立的 `.xm` / `.x` 越狱 tweak 源码。
- **手机端端口转发**：壳默认加载 `http://localhost:8899/app_index.html`。手机上可通过 SSH 端口转发或 local.relay 一类工具把电脑的 8899 映射到本机 `localhost`；若直连局域网，把壳内地址或 `DAOS_PC_IP` 改为电脑局域网 IP 即可。
- **编译依赖**：越狱设备 + 交叉编译工具链（Theos 或本机 clang + lld 均可）；`wake_mic.c` 为 root 守护，需配合对应 entitlements。本仓库**不附带任何编译好的二进制**（`.o` / `.dylib` / `.app` / `.ipa` 等均已排除）。

## 目录结构

```
daos-companion/
├── README.md
├── LICENSE                  # GPL-3.0
├── .gitignore
├── backend/
│   ├── server.py            # 后端入口（HTTP 服务 + 对话 + 媒体 + 叫早）
│   ├── app_index.html       # 新版 7 卡前端（与后端同源）
│   ├── config.py             # 配置读取（config.json / 环境变量，安全默认值）
│   ├── config.example.json   # 配置示例（占位符，可入库）
│   ├── feature_cards_backend.py
│   ├── morning_brief.py
│   ├── screen_watch.py
│   ├── token_ring.py
│   └── requirements.txt
├── ios/                     # 见上一节
└── docs/
    └── screenshots/         # 演示截图
```

## 隐私说明

- 听歌记录、封面缓存、歌词缓存、登录态、语音样本、聊天账本等均为**本机运行时生成**，不写入仓库、不上传远端；对应文件已在 `.gitignore` 中按具体文件名排除。
- 仓库内不包含任何个人密钥、内网地址、用户目录路径或设备标识。
- 截图中的歌曲名、歌手名与封面仅作界面演示，版权归原权利人。

## 许可协议

本项目采用 **GPL-3.0** 协议，完整法律文本见 [`LICENSE`](LICENSE)。允许自由使用、修改与分发；基于本项目二次修改后对外分发的作品，必须同样以 GPL-3.0 开源并保留协议与版权声明。

## Roadmap（实验性 / 规划中）

- **海信安卓电视大屏伴侣 APK**：已编译内测中，作为电视端大屏展示入口（实验性）。
- **小爱音箱 LX05 播报接入**：规划中，拟把语音播报推送到小爱音箱（规划中，尚未上线）。

## 免责声明

- 本项目为个人非官方作品，与 Apple、各音乐平台、各大模型厂商均无关联或授权关系。
- 仓库**不附带**任何版权封面图包、歌词文本库或第三方商标素材；封面与歌词均为运行时从用户个人设备或公开接口拉取，相关权利归原权利人所有。
- 使用本项目时请遵守你所在地的法律法规及所使用服务的条款。
