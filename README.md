<div align="center">

# pixmob-encore

**重新点亮演唱会发的 PixMob 手环：跟着音乐变色，也能替 AI agent 叫你一声**

Control the PixMob Wave2 wristband from The Weeknd's Hong Kong show with an ESP32 and a CC1101.

[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![ESP32](https://img.shields.io/badge/ESP32-Arduino-E7352C?logo=espressif&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)

[快速开始](#快速开始) · [接入 AI agent](#接入-ai-agent) · [文档](#文档) · [常见问题](#常见问题)

</div>

The Weeknd 香港启德站给观众发的 PixMob 手环，散场后收不到信号就不会再亮。这个项目用一块 ESP32 和一块 CC1101 射频模块，让它返场，重新亮起来。

适用于 **PixMob Wave2 Gen3 亚洲版**（主板丝印 `CEMENT V1.1r3`，922.36 MHz）。欧版和美版的频率不同，还没有测试过。

> [!WARNING]
> 固件默认向附近所有同款手环广播。不要在演唱会或别人的活动上使用，会打乱现场灯光。

## 功能

- **音乐律动**：读取电脑正在播放的声音，按频谱和鼓点实时变色，内置 After Hours、Dawn FM、Blinding Lights 等主题。
- **无线控制**：ESP32 连上 Wi-Fi 后，不插电脑、只接充电宝也能远程点亮。
- **AI agent 提醒灯**：Claude Code、Codex、Grok 等在等你批准、有重要消息或做完任务时，用不同的灯光提醒你。
- **启德 10/30 现场灯光**：按现场视频逐秒取色，还原了 40 首歌的灯光。

## 工作原理

```mermaid
flowchart TB
    music["电脑里的音乐"] --> app["桌面控制台"]
    agent["AI agent"] --> cloud["巴法云"]
    app -- "USB 串口" --> esp["ESP32 + CC1101"]
    cloud -- "Wi-Fi" --> esp
    esp -- "922.36 MHz" --> band(["PixMob 手环"])
```

两边同时有指令时，ESP32 先播 agent 发来的灯光，播完自动切回音乐。

## 硬件

| 部件 | 说明 |
| :--- | :--- |
| 手环 | PixMob Wave2 Gen3 亚洲版 |
| ESP32 | 标准 DevKit 开发板 |
| CC1101 模块 | 测试用的是亿佰特 E07-M1101D-SMA |
| 杜邦线 | 7 根，接法见[接线与烧录固件](docs/hardware.md) |

> [!CAUTION]
> CC1101 只能接 3.3V，接 5V 会烧坏。

## 快速开始

1. **接线并烧录固件**，步骤见[接线与烧录固件](docs/hardware.md)。
2. **启动桌面控制台**。不想装 Python 的话，直接到 [Releases](https://github.com/f1shQAQ/pixmob-encore/releases) 下载打包好的程序：Windows 用 `.exe`，Apple Silicon 的 Mac 用 `macOS-arm64.dmg`，Intel 的 Mac 用 `macOS-x86_64.dmg`，Linux 用 `.tar.gz`（解压后运行，Ubuntu / Debian 需要先装：`sudo apt install libportaudio2 libegl1 libxcb-cursor0`）。

   从源码运行需要 Python 3.10 以上。Windows 双击 `start_windows.bat`，macOS 双击 `start_macos.command`，第一次会自动安装依赖。也可以手动运行：

   ```bash
   pip install -r desktop_app/requirements.txt
   python desktop_app/app.py
   ```

3. **唤醒手环**：选择串口，点「连接 ESP32」，把手环靠近天线，点「一键唤醒手环 (40s)」。手环亮起彩虹光后，点「手环已亮！立即切入监听」。
4. **放歌**，手环就会跟着变色。

## 接入 AI agent

装上 hook 后，agent 弹出权限确认时手环会自动亮灯，不用一直盯着屏幕：

| 手环 | 意思 |
| :--- | :--- |
| 琥珀色缓慢呼吸 | 有 agent 在等你批准 |
| 翠绿呼吸 / 猩红急闪 | 已批准 / 已拒绝 |
| 冰蓝双闪 / 金色三连闪 / 红白爆闪 | 一般 / 重要 / 紧急提醒 |
| 紫色慢闪三下 | 耗时任务做完了 |

**最简单的办法**：在桌面控制台点右上角「🤖 接入 Agent」，一键接入 Claude Code、Codex 和 Antigravity，不需要装 Python。接入后按弹窗里的「下一步」操作，再点「测试手环灯」确认。

Grok Bot 在云端运行，不能一键接入：点弹窗里 Grok Bot 一栏的「接入指南」，复制填好参数的提示词发给它。

每个场景亮什么灯都可以自己改：点弹窗里的「🎨 灯效设置」，调整开关、颜色、闪法、快慢和时长，保存后下一次亮灯就生效。上表是默认灯效。

没有配置[无线配网](docs/wireless.md)时，需要保持控制台打开并用 USB 连接 ESP32，手环才会亮。

也可以把这段话发给你的 agent，让它自己接入：

```text
请把你自己接入我的 PixMob 手环，让你等我批准时手环自动亮灯。
项目在 https://github.com/f1shQAQ/pixmob-encore，本机没有就克隆到 ~/pixmob-encore。
照着 agents/integrations/INSTALL.md 做：先测试手环能不能亮，
再给你自己装 hook，最后告诉我怎么验证。
```

或者自己运行安装脚本：

```bash
python agents/integrations/install_hooks.py install claude codex antigravity
```

为了省电，手环平时是睡着的，给 agent 发消息时会自动叫醒（约 38 秒，不发光），全部做完 2 分钟后再睡。不到 38 秒就做完的任务，灯会晚一点亮。详见[省电说明](docs/wireless.md#省电干活时叫醒闲下来就睡)。

支持 Claude Code、Codex、Grok Build、Antigravity 和 DeepSeek Harness，详细步骤见[安装指南](agents/integrations/INSTALL.md)。

## 文档

| 文档 | 内容 |
| :--- | :--- |
| [接线与烧录固件](docs/hardware.md) | 引脚对照表、Arduino IDE 设置 |
| [无线控制](docs/wireless.md) | Wi-Fi 和巴法云配网、安全防护、现场演示清单 |
| [手环校准](docs/calibration.md) | 让屏幕预览和手环看起来一致 |
| [接入 AI agent](agents/README.md) | 命令行、MCP Server、各 agent 的 hook |
| [启德 10/30 灯光](kaitak_1030/README.md) | 灯光表是怎么做出来的 |

## 项目结构

```text
pixmob-encore
├── firmware/pixmob_esp32/   ESP32 固件
├── desktop_app/             桌面控制台（PySide6）
├── agents/                  命令行、MCP Server 和各 agent 的 hook
├── kaitak_1030/             启德 10/30 灯光表和生成脚本
├── docs/                    使用文档
├── packaging/               Windows / macOS / Linux 打包脚本
├── start_windows.bat        Windows 启动脚本
└── start_macos.command      macOS 启动脚本
```

## 常见问题

<details>
<summary>手环没有反应</summary>

先看桌面控制台有没有故障提示，再换一颗新电池试试。深睡的手环要连续唤醒 35～40 秒才会亮。把手环贴近天线，点「一键唤醒手环 (40s)」，等它亮起彩虹光。

</details>

<details>
<summary>控制台连不上 ESP32</summary>

先关掉 Arduino IDE 的串口监视器，它会占用串口。

</details>

<details>
<summary>ESP32 连不上 Wi-Fi</summary>

ESP32 只支持 2.4 GHz 频段，请确认它连的不是 5 GHz Wi-Fi。

</details>

<details>
<summary>macOS 上手环不跟着音乐变色</summary>

macOS 13 及以上默认用系统自带的 ScreenCaptureKit 内录电脑声音，不用再装 BlackHole。第一次点「开始音乐监听」时系统会请求权限，要在「系统设置 → 隐私与安全性 → 屏幕与系统录音」（旧版叫「屏幕录制」）里允许 PixMob Encore；用 `start_macos.command` 启动的话，允许的是「终端」。授权后要彻底退出程序再打开。

macOS 12 及以下没有这个接口，只能装 [BlackHole](https://github.com/ExistentialAudio/BlackHole) 这类虚拟声卡，或者在「音频源」里选麦克风。用麦克风时，要在「系统设置 → 隐私与安全性 → 麦克风」里允许终端或 Python。

</details>

## 参与贡献

欢迎提 Issue 和 PR，尤其是欧版、美版手环的测试结果。改完代码请先跑一遍自检：

```bash
python desktop_app/tests/test_band_model.py
python desktop_app/tests/test_settings.py
python kaitak_1030/tools/check_mode.py
```

配置文件 `~/.pixmob_config.json` 里有 Wi-Fi 密码和云端密钥，提 Issue 时不要贴出来。

## 致谢

固件的协议编码和射频参数来自 [sueppchen/PixMob_waveband](https://github.com/sueppchen/PixMob_waveband) 和 [ximloke/pixmob-studio](https://github.com/ximloke/pixmob-studio) 的逆向成果。

## 许可证

[MIT](LICENSE)，第三方部分见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

本项目与 PixMob、The Weeknd 和演出方无关。它会在 922.36 MHz 发射无线信号，使用前请确认当地法规允许。
