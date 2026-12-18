# 接线与烧录固件

## 接线（标准 ESP32 DevKit + 亿佰特 E07-M1101D-SMA）

> **⚠️ 警告：CC1101 只能接 `3V3`（3.3V），严禁接 `5V` 或 `VIN`，否则会直接烧毁射频芯片！**
>
> **射频基准参数**：中心频率 **`922.36 MHz`**（`FREQ=0x2379B3`，$N=34$ 倍频），码元宽度 **`512 µs/bit`**（硬件 RMT `1 µs` 时钟精准发射，彻底免疫 Wi-Fi 中断抖动），首次唤醒深睡手环需连续发射约 **`35~40 秒`**。

| 模块 / 按键 | ESP32 DevKit 引脚 | 说明 |
| :--- | :--- | :--- |
| **VCC** [红] | **3V3** | 必须接 3.3V |
| **GND** [黑] | **GND** | 共地 |
| **GDO0** [紫] | **GPIO 4 (D4)** | 异步 OOK 数据发射引脚（开机自检导通后挂载硬件 RMT） |
| **CSN** [橙] | **GPIO 5 (D5)** | VSPI 片选 |
| **SCK** [黄] | **GPIO 18 (D18)** | VSPI 时钟 |
| **MOSI** [绿] | **GPIO 23 (D23)** | VSPI 输出 |
| **MISO** [蓝] | **GPIO 19 (D19)** | VSPI 输入 |
| **GDO2** | 悬空不接 | 无需连接 |
| **板载 BOOT 键** | **GPIO 0** | **物理安全断闸**：长按 3 秒切换「屏蔽 / 允许」公网无线指令（重启或重新烧录后自动解除） |

## 烧录 ESP32 固件

1. 打开 Arduino IDE，直接打开 [`pixmob_esp32.ino`](../firmware/pixmob_esp32/pixmob_esp32.ino)。
   - **零外部库依赖**：仅使用 ESP32 官方内置 `<SPI.h>`、`<WiFi.h>`、`<Preferences.h>`、`<mbedtls/md.h>` 与内置硬件 RMT（自动兼容 Arduino-ESP32 `2.x` 与 `3.x`），**无需安装 `PubSubClient` 或 `ArduinoJson`**！
2. 开发板选择 **`ESP32 Dev Module`**，选择对应 `COM` 口点击上传。
3. 上传完成后关闭 Arduino 串口监视器（释放串口给桌面控制台）。
