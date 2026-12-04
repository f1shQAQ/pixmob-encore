/*
 * PixMob Wave2 Gen3 (CEMENT V1.1r3 / 亚洲版 922.36 MHz) Controller for ESP32 + CC1101
 * [Dual-Channel Edition: USB Serial Wired Music Sync + Bemfa Cloud Wireless AI FX]
 *
 * 关键社区实锤 (2026-11-25, ximloke/pixmob-studio & sueppchen/PixMob_waveband #10):
 *   - 亚洲版 Wave2 Gen3 主板 (CEMENT V1.1r3) 板载 27.138266 MHz 晶振，
 *     实际接收中心频率为 922.36 MHz (N=34 倍频，符合香港 920-925MHz / 东南亚 AS923 免牌照频段)!
 *   - 实测码元宽度为 512 us/bit (而非 500 us/bit)，单帧 90 bits = 46.08 ms，帧周期 50 ms。
 *   - 休眠手环需要约 35 秒 (700 帧) 连续唤醒帧才能苏醒。
 *   - 即使使用 433 MHz 版 CC1101 (如亿佰特 E07-M1101D-SMA)，在 922.36 MHz +10 dBm 下实测 3 米内仍可稳定点亮!
 *   - 本固件全程仅发送安全的 MODE 0x00 流式颜色帧 (绝不写 EEPROM，无线端严禁修改射频频率)。
 *   - 帧编码与射频参数参照上面两个项目，许可证见仓库根目录的 THIRD_PARTY_NOTICES.md。
 *
 * 升级特性 (零第三方 Arduino 库依赖，仅使用 ESP32 官方内置库):
 *   1. 硬件 RMT 精确脉冲发射 (1us 硬件时钟驱动 GPIO4，彻底免疫 Wi-Fi / TCP 中断抖动，兼容 Core 2.x / 3.x)。
 *   2. 双核无锁隔离架构: Core 0 负责 Wi-Fi / NTP / 巴法云 TCP(8344)，通过 FreeRTOS 队列投递；
 *      Core 1 独占 SPI / CC1101 / RMT 与三层优先级仲裁 (无线 AI 特效 > 有线音乐流 > 空闲防休眠保活)。
 *   3. 四层公网安全防护: HMAC-SHA256 签名 + 时间戳/单调防重放 + 硬件沙箱 (<=20s, <=20步, 锁定 MODE 0x00)
 *      + 500ms 冷却限流 + 板载 BOOT 键(GPIO0)一键物理断闸 (Kill Switch)。
 *   4. 串口免重烧动态配网: Preferences 持久化保存 Wi-Fi / 巴法云 UID & Topic / HMAC 密钥。
 *
 * ===================== 默认接线 (标准 ESP32 VSPI) =====================
 *   E07-M1101D-SMA 引脚   --->   ESP32 DevKit 引脚 (BOOT 同侧一排)
 *   -------------------------------------------------------------
 *   (1) GND  [黑]         --->   GND
 *   (2) VCC  [红]         --->   3V3  (严禁接 5V / VIN!)
 *   (3) GDO0 [紫]         --->   D4   (GPIO 4)
 *   (4) CSN  [橙]         --->   D5   (GPIO 5)
 *   (5) SCK  [黄]         --->   D18  (GPIO 18)
 *   (6) MOSI [绿]         --->   D23  (GPIO 23)
 *   (7) MISO [蓝]         --->   D19  (GPIO 19)
 *   (8) GDO2              --->   悬空不接
 *   板载 BOOT 键          --->   GPIO 0 (短按一键切换屏蔽/允许公网无线控制)
 * =====================================================================
 */

#include <Arduino.h>
#include <SPI.h>
#include <WiFi.h>
#include <Preferences.h>
#include <time.h>
#include <mbedtls/md.h>

#if __has_include(<esp_arduino_version.h>)
#include <esp_arduino_version.h>
#endif

#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
#define PIXMOB_USE_RMT_V3 1
#else
#define PIXMOB_USE_RMT_V3 0
#include <driver/rmt.h>
#endif

// ======================== 引脚定义 ========================
static const int PIN_SCK  = 18;
static const int PIN_MISO = 19;
static const int PIN_MOSI = 23;
static const int PIN_CSN  = 5;
static const int PIN_GDO0 = 4;
static const int PIN_BOOT = 0;  // 板载 BOOT 键: 一键切换公网无线屏蔽 (Kill Switch)

// ======================== 亚洲版实测射频与协议常量 (严禁改动) ========================
static const float    DEFAULT_FREQ_MHZ      = 922.36f;  // 亚洲版实测中心频点 (FREQ=0x2379B3)
static const float    CC1101_XOSC_MHZ       = 26.0f;    // E07-M1101D-SMA 标准 26 MHz 晶振
static const uint32_t BIT_TIME_US           = 512;      // 现场抓包实测 511.6~511.9 us/bit -> 512 us
static const uint32_t FRAME_BITS_US         = 90 * BIT_TIME_US;                 // 46080 us (46.08 ms)
static const uint32_t FRAME_PERIOD_US       = 50000;                            // 50000 us (50.00 ms)
static const uint32_t FRAME_GAP_US          = FRAME_PERIOD_US - FRAME_BITS_US;  // 3920 us 低电平间隔
static const uint32_t MIN_FRAME_INTERVAL_MS = 2;        // pixmobSendRaw9 自身已精准耗时 50ms
static const uint32_t KEEP_ALIVE_MS         = 90;       // 静态常亮时每 90ms 刷新一次防熄灭
static const uint32_t IDLE_KEEP_AWAKE_MS    = 2000;     // 关灯但在线时每 2 秒发 3 帧黑帧防睡死
static const uint16_t WAKE_REPEAT_COUNT     = 700;      // 35 秒唤醒 (700 帧 * 50 ms)

static const uint8_t  PREAMBLE_BYTE         = 0xAA;     // MSB-first 发送: 10101010
static const uint8_t  MODE_STREAM           = 0x00;     // 铁律: 仅使用安全流式模式 (绝不写 EEPROM!)
static const uint16_t CRC_INIT              = 0xC69;
static const uint16_t CRC_POLY_REVERSED     = 0x8F3;

// ======================== 巴法云与四层无线安全沙箱常量 ========================
static const char    *BEMFA_HOST                 = "bemfa.com";
static const uint16_t BEMFA_PORT                 = 8344;
static const uint32_t BEMFA_PING_INTERVAL_MS     = 40000;   // 40 秒心跳 (巴法云 65 秒超时)
static const uint32_t BEMFA_RX_WATCHDOG_MS       = 95000;   // 95 秒无任何下行/心跳回包则重连半开连接
static const uint32_t WIRELESS_MAX_DURATION_MS   = 20000;   // 硬件沙箱: 单次无线特效最长 20 秒
static const uint8_t  WIRELESS_MAX_STEPS         = 20;      // 硬件沙箱: 灯光秀最多 20 步
static const uint32_t WIRELESS_COOLDOWN_MS       = 500;     // 冷却限流: 最小间隔 500 ms 防洪泛
static const int64_t  WIRELESS_NTP_WINDOW_MS     = 120000;  // NTP 已同步时允许 ±120 秒时间窗

// 6b/8b 线路编码表 (按空中发射 MSB-first 顺序，与 sueppchen LSB-first 表逐位等价)
static const uint8_t LINE_CODE_MSB[64] = {
    0x84, 0xAC, 0x34, 0x2C, 0x66, 0x64, 0x35, 0x24,
    0x62, 0x6A, 0x22, 0x2A, 0x26, 0xB6, 0x32, 0x36,
    0x49, 0x4D, 0x65, 0x45, 0x2D, 0x29, 0x61, 0x69,
    0x42, 0x46, 0x54, 0x56, 0x6D, 0x6C, 0x44, 0x4C,
    0x8C, 0x8D, 0xA9, 0xAD, 0x89, 0x99, 0xA1, 0x91,
    0xA5, 0x25, 0x31, 0x21, 0x85, 0x95, 0xB1, 0xB5,
    0x59, 0x51, 0x5A, 0x52, 0x92, 0x9A, 0x4A, 0x8A,
    0xA4, 0xB4, 0x96, 0x94, 0xB2, 0xA2, 0x86, 0xA6,
};

// ======================== CC1101 寄存器地址 ========================
static const uint8_t CC_IOCFG2   = 0x00;
static const uint8_t CC_IOCFG0   = 0x02;
static const uint8_t CC_FIFOTHR  = 0x03;
static const uint8_t CC_PKTCTRL1 = 0x07;
static const uint8_t CC_PKTCTRL0 = 0x08;
static const uint8_t CC_CHANNR   = 0x0A;
static const uint8_t CC_FSCTRL1  = 0x0B;
static const uint8_t CC_FSCTRL0  = 0x0C;
static const uint8_t CC_FREQ2    = 0x0D;
static const uint8_t CC_FREQ1    = 0x0E;
static const uint8_t CC_FREQ0    = 0x0F;
static const uint8_t CC_MDMCFG4  = 0x10;
static const uint8_t CC_MDMCFG3  = 0x11;
static const uint8_t CC_MDMCFG2  = 0x12;
static const uint8_t CC_MDMCFG1  = 0x13;
static const uint8_t CC_MDMCFG0  = 0x14;
static const uint8_t CC_DEVIATN  = 0x15;
static const uint8_t CC_MCSM1    = 0x17;
static const uint8_t CC_MCSM0    = 0x18;
static const uint8_t CC_FOCCFG   = 0x19;
static const uint8_t CC_BSCFG    = 0x1A;
static const uint8_t CC_AGCCTRL2 = 0x1B;
static const uint8_t CC_AGCCTRL1 = 0x1C;
static const uint8_t CC_AGCCTRL0 = 0x1D;
static const uint8_t CC_FREND1   = 0x21;
static const uint8_t CC_FREND0   = 0x22;
static const uint8_t CC_FSCAL3   = 0x23;
static const uint8_t CC_FSCAL2   = 0x24;
static const uint8_t CC_FSCAL1   = 0x25;
static const uint8_t CC_FSCAL0   = 0x26;
static const uint8_t CC_FSTEST   = 0x29;
static const uint8_t CC_TEST2    = 0x2C;
static const uint8_t CC_TEST1    = 0x2D;
static const uint8_t CC_TEST0    = 0x2E;

static const uint8_t CC_SRES      = 0x30;
static const uint8_t CC_STX       = 0x35;
static const uint8_t CC_SIDLE     = 0x36;
static const uint8_t CC_PATABLE   = 0x3E;
static const uint8_t CC_PARTNUM   = 0x30;
static const uint8_t CC_VERSION   = 0x31;
static const uint8_t CC_MARCSTATE = 0x35;

// ======================== 无线指令队列结构 (Core 0 -> Core 1) ========================
enum WirelessOp : uint8_t {
  WOP_NONE = 0,
  WOP_OFF,
  WOP_SLEEP,
  WOP_WAKE,
  WOP_SOLID,
  WOP_PULSE,
  WOP_STROBE,
  WOP_SHOW,
};

struct ShowStep {
  uint8_t  r;
  uint8_t  g;
  uint8_t  b;
  uint16_t durMs;
};

struct WirelessCmd {
  WirelessOp op;
  uint8_t    r1, g1, b1;
  uint8_t    r2, g2, b2;
  uint8_t    attack, hold, release;
  uint32_t   durationMs;   // 沙箱裁剪 <= 20000 ms
  uint16_t   periodMs;     // pulse 周期 / strobe 间隔 / show 是否循环(1=循环)
  uint8_t    stepCount;    // 沙箱裁剪 <= 20
  ShowStep   steps[WIRELESS_MAX_STEPS];
};

// ======================== 全局运行状态 ========================
static SPISettings ccSpiSettings(1000000, MSBFIRST, SPI_MODE0);
static bool     radioReady      = false;
static bool     rmtReady        = false;
static bool     txActive        = false;
static float    currentFreqMHz  = DEFAULT_FREQ_MHZ;
static uint8_t  currentGroup    = 0;        // 0 = 全员广播组

// 中/低优先级: 有线串口音乐流、手动颜色与空闲防休眠状态 (仅 Core 1 读写)
static bool     keepAliveOn     = false;    // 有线亮灯时持续续帧
static bool     idleKeepAwake   = false;    // 关灯后每 2 秒发黑帧防睡死 (唤醒后自动开启，sleep 关闭)
static bool     demoRunning     = false;
static uint8_t  curR = 0, curG = 0, curB = 0;
static uint8_t  curAttack = 0, curHold = 7, curRelease = 2, curRand = 0;
static uint32_t lastFrameMs     = 0;
static uint32_t lastIdleAwakeMs = 0;
static uint32_t lastDemoStepMs  = 0;
static uint16_t demoHue         = 0;
static bool     dirtyColor      = false;
static uint8_t  pendingOffBurst = 0;

// 高优先级: 无线 AI 特效播放器状态 (仅 Core 1 读写)
static bool        wirelessFxActive  = false;
static WirelessCmd activeFx;
static uint32_t    fxStartMs         = 0;
static uint32_t    fxLastFrameMs     = 0;
static uint8_t     fxStepIndex       = 0;
static uint32_t    fxStepStartMs     = 0;

// 串口缓冲与 BOOT 键去抖
static char     serialLine[384];
static size_t   serialPos       = 0;
static bool     lastBootLevel   = HIGH;
static uint32_t bootChangeMs    = 0;
static bool     bootHandled     = false;

// 跨核配网与安全状态 (Core 0 / Core 1 通过临界区同步配置快照)
static Preferences   prefs;
static portMUX_TYPE  netCfgMux          = portMUX_INITIALIZER_UNLOCKED;
static QueueHandle_t wirelessQueue      = nullptr;
static char          cfgWifiSsid[64]    = {0};
static char          cfgWifiPass[64]    = {0};
static char          cfgBemfaUid[64]    = {0};
static char          cfgBemfaTopic[48]  = {0};
static char          cfgHmacSecret[96]  = {0};
static volatile bool cfgPubLock         = false;  // true = 屏蔽公网无线指令 (Kill Switch)
static volatile bool netConfigDirty     = false;

// Core 0 更新、Core 1 只读展示的网络状态标志
static volatile bool netWifiConnected   = false;
static volatile bool netBemfaConnected  = false;
static volatile bool netNtpSynced       = false;
static char          netLocalIp[24]     = "0.0.0.0";
static volatile int  netWifiRssi        = 0;

// 防重放与冷却限流状态 (仅 Core 0 访问)
static uint64_t      lastAcceptedTsMs   = 0;
static uint32_t      lastWirelessAcceptMs = 0;

// ======================== 硬件 RMT 脉冲发射驱动 (兼容 Core 2.x / 3.x) ========================

static bool rmtAttachGdo0() {
  if (rmtReady) return true;
#if PIXMOB_USE_RMT_V3
  // Arduino-ESP32 3.x: 1 MHz tick (1 tick = 1 us), 2 blocks = 128 symbols, 空闲默认低电平
  if (!rmtInit(PIN_GDO0, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_2, 1000000)) {
    Serial.println("[RMT] rmtInit(v3) 失败，自动回退至微秒定时模式");
    return false;
  }
  // 发送一拍短低电平确保 RMT 接管引脚后空闲保持 LOW
  rmt_data_t initLow;
  initLow.level0 = 0;
  initLow.duration0 = 10;
  initLow.level1 = 0;
  initLow.duration1 = 10;
  rmtWrite(PIN_GDO0, &initLow, 1, 20);
  rmtReady = true;
  return true;
#else
  // Arduino-ESP32 2.x: 80 MHz APB / 80 = 1 MHz (1 us/tick)
  rmt_config_t cfg = {};
  cfg.rmt_mode = RMT_MODE_TX;
  cfg.channel = RMT_CHANNEL_0;
  cfg.gpio_num = (gpio_num_t)PIN_GDO0;
  cfg.clk_div = 80;
  cfg.mem_block_num = 2;
  cfg.tx_config.loop_en = false;
  cfg.tx_config.carrier_en = false;
  cfg.tx_config.idle_output_en = true;
  cfg.tx_config.idle_level = RMT_IDLE_LEVEL_LOW;
  if (rmt_config(&cfg) != ESP_OK) {
    Serial.println("[RMT] rmt_config(v2) 失败，自动回退至微秒定时模式");
    return false;
  }
  if (rmt_driver_install(RMT_CHANNEL_0, 0, 0) != ESP_OK) {
    Serial.println("[RMT] rmt_driver_install(v2) 失败，自动回退至微秒定时模式");
    return false;
  }
  rmtReady = true;
  return true;
#endif
}

static void rmtDetachGdo0() {
  if (!rmtReady) return;
#if PIXMOB_USE_RMT_V3
  rmtDeinit(PIN_GDO0);
#else
  rmt_driver_uninstall(RMT_CHANNEL_0);
#endif
  rmtReady = false;
}

// 使用硬件 RMT 精确发送完整 50.000 ms 帧 (90 bits * 512 us + 3920 us 低电平间隔)
static bool rmtSendBits90(const uint8_t bits[90]) {
  if (!rmtReady) return false;
#if PIXMOB_USE_RMT_V3
  rmt_data_t syms[46];
  for (int i = 0; i < 45; i++) {
    syms[i].level0    = bits[i * 2] ? 1 : 0;
    syms[i].duration0 = BIT_TIME_US;
    syms[i].level1    = bits[i * 2 + 1] ? 1 : 0;
    syms[i].duration1 = BIT_TIME_US;
  }
  // 第 46 个符号承载 3920 us 帧间低电平间隔，确保空闲电平严格为 LOW 且凑满 50.00 ms
  syms[45].level0    = 0;
  syms[45].duration0 = FRAME_GAP_US / 2;
  syms[45].level1    = 0;
  syms[45].duration1 = FRAME_GAP_US - (FRAME_GAP_US / 2);
  return rmtWrite(PIN_GDO0, syms, 46, 120);
#else
  rmt_item32_t items[46];
  for (int i = 0; i < 45; i++) {
    items[i].level0    = bits[i * 2] ? 1 : 0;
    items[i].duration0 = BIT_TIME_US;
    items[i].level1    = bits[i * 2 + 1] ? 1 : 0;
    items[i].duration1 = BIT_TIME_US;
  }
  items[45].level0    = 0;
  items[45].duration0 = FRAME_GAP_US / 2;
  items[45].level1    = 0;
  items[45].duration1 = FRAME_GAP_US - (FRAME_GAP_US / 2);
  return (rmt_write_items(RMT_CHANNEL_0, items, 46, true) == ESP_OK);
#endif
}

// ======================== CC1101 底层 SPI 驱动 (仅 Core 1 调用) ========================

static void ccSelect() {
  digitalWrite(PIN_CSN, LOW);
  uint32_t t0 = micros();
  while (digitalRead(PIN_MISO) == HIGH && (micros() - t0) < 5000) {
  }
}

static void ccDeselect() {
  digitalWrite(PIN_CSN, HIGH);
}

static uint8_t ccStrobe(uint8_t cmd) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  uint8_t status = SPI.transfer(cmd);
  ccDeselect();
  SPI.endTransaction();
  return status;
}

static void ccWriteReg(uint8_t addr, uint8_t val) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer(addr & 0x3F);
  SPI.transfer(val);
  ccDeselect();
  SPI.endTransaction();
}

static void ccWriteBurst(uint8_t addr, const uint8_t *buf, size_t len) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer((addr & 0x3F) | 0x40);
  for (size_t i = 0; i < len; i++) {
    SPI.transfer(buf[i]);
  }
  ccDeselect();
  SPI.endTransaction();
}

static uint8_t ccReadReg(uint8_t addr) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer((addr & 0x3F) | 0x80);
  uint8_t val = SPI.transfer(0x00);
  ccDeselect();
  SPI.endTransaction();
  return val;
}

static uint8_t ccReadStatus(uint8_t addr) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer((addr & 0x3F) | 0xC0);
  uint8_t val = SPI.transfer(0x00);
  ccDeselect();
  SPI.endTransaction();
  return val;
}

static void ccReadBurst(uint8_t addr, uint8_t *buf, size_t len) {
  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer((addr & 0x3F) | 0xC0);
  for (size_t i = 0; i < len; i++) {
    buf[i] = SPI.transfer(0x00);
  }
  ccDeselect();
  SPI.endTransaction();
}

static uint8_t ccRadioState() {
  uint8_t last = 0xFF;
  for (int i = 0; i < 6; i++) {
    uint8_t now = ccReadStatus(CC_MARCSTATE) & 0x1F;
    if (now == last) return now;
    last = now;
  }
  return last;
}

static bool ccWaitMarcState(uint8_t target, uint32_t timeoutMs = 20) {
  uint32_t t0 = millis();
  while (millis() - t0 < timeoutMs) {
    if (ccRadioState() == target) return true;
    delayMicroseconds(100);
  }
  return false;
}

static void ccReset() {
  digitalWrite(PIN_CSN, HIGH);
  delayMicroseconds(30);
  digitalWrite(PIN_CSN, LOW);
  delayMicroseconds(30);
  digitalWrite(PIN_CSN, HIGH);
  delayMicroseconds(45);

  SPI.beginTransaction(ccSpiSettings);
  ccSelect();
  SPI.transfer(CC_SRES);
  uint32_t t0 = micros();
  while (digitalRead(PIN_MISO) == HIGH && (micros() - t0) < 10000) {
  }
  ccDeselect();
  SPI.endTransaction();
  delay(5);
}

static void ccReleaseGdo0() {
  if (!rmtReady) {
    // 注意: RMT 已挂载时严禁调用 pinMode/digitalWrite(PIN_GDO0)，否则会断开 GPIO 矩阵!
    digitalWrite(PIN_GDO0, LOW);
    pinMode(PIN_GDO0, INPUT_PULLDOWN);
  }
  ccWriteReg(CC_IOCFG0, 0x2E);  // 高阻态，IDLE 时绝不与 ESP32 抢引脚
}

static void ccEnterIdle() {
  if (!rmtReady) {
    digitalWrite(PIN_GDO0, LOW);
  }
  ccStrobe(CC_SIDLE);
  ccWaitMarcState(0x01, 20);
  ccReleaseGdo0();
  txActive = false;
}

static bool ccEnterTx() {
  if (txActive) return true;
  ccWriteReg(CC_IOCFG0, 0x2E);  // 异步 TX 模式下 CC1101 自动把 GDO0 作为数据输入，保持 0x2E 避免冲突
  if (!rmtReady) {
    pinMode(PIN_GDO0, OUTPUT);
    digitalWrite(PIN_GDO0, LOW);
  }

  for (int attempt = 0; attempt < 3; attempt++) {
    ccStrobe(CC_SIDLE);
    ccWaitMarcState(0x01, 10);
    ccStrobe(CC_STX);
    if (ccWaitMarcState(0x13, 20)) {
      uint8_t fscal1 = ccReadReg(CC_FSCAL1);
      if (fscal1 != 0x3F) {
        delayMicroseconds(800);  // 等载波彻底稳定
        txActive = true;
        return true;
      }
      Serial.println("[警告] CC1101 PLL 未锁定 (FSCAL1=0x3F)，重试校准...");
    }
  }
  Serial.printf("[错误] CC1101 无法进入 TX 状态! MARCSTATE=0x%02X, FSCAL1=0x%02X\n",
                ccRadioState(), ccReadReg(CC_FSCAL1));
  ccEnterIdle();
  return false;
}

static bool ccTestGdo0Wiring() {
  bool wasRmt = rmtReady;
  if (wasRmt) {
    rmtDetachGdo0();
  }
  ccEnterIdle();
  pinMode(PIN_GDO0, INPUT_PULLDOWN);

  ccWriteReg(CC_IOCFG0, 0x6F);  // 恒定高电平
  delayMicroseconds(50);
  int highVal = digitalRead(PIN_GDO0);

  ccWriteReg(CC_IOCFG0, 0x2F);  // 恒定低电平
  delayMicroseconds(50);
  int lowVal = digitalRead(PIN_GDO0);

  ccWriteReg(CC_IOCFG0, 0x2E);  // 恢复高阻态
  delayMicroseconds(50);

  bool ok = (lowVal == LOW && highVal == HIGH);
  Serial.printf("[自检] GDO0 (GPIO%d) 连线验证: %s (读低=%d, 读高=%d)\n",
                PIN_GDO0, ok ? "PASS" : "FAIL! 请检查紫线 GDO0 -> D4",
                lowVal, highVal);
  if (wasRmt) {
    rmtAttachGdo0();
  }
  return ok;
}

// 仅供初始化与有线串口调试使用 (无线通道严禁调用!)
static void ccSetFrequencyMHz(float freqMHz) {
  bool wasTx = txActive;
  if (wasTx) ccEnterIdle();

  uint32_t freqWord = (uint32_t)((double)freqMHz * 65536.0 / (double)CC1101_XOSC_MHZ + 0.5);
  ccWriteReg(CC_FREQ2, (freqWord >> 16) & 0xFF);
  ccWriteReg(CC_FREQ1, (freqWord >> 8) & 0xFF);
  ccWriteReg(CC_FREQ0, freqWord & 0xFF);

  currentFreqMHz = (float)((double)freqWord * (double)CC1101_XOSC_MHZ / 65536.0);
  Serial.printf("[RF] 频率已设为 %.4f MHz (FREQ=0x%06lX)\n",
                currentFreqMHz, (unsigned long)freqWord);

  if (wasTx) ccEnterTx();
}

static void printDiagnostics() {
  Serial.println("\n================ CC1101 & RMT 实时诊断 ================");
  Serial.printf("PARTNUM=0x%02X, VERSION=0x%02X, RMT=%s\n",
                ccReadStatus(CC_PARTNUM), ccReadStatus(CC_VERSION),
                rmtReady ? "HARDWARE_ACTIVE" : "FALLBACK_MICROS");
  ccTestGdo0Wiring();
  uint8_t pa[8] = {0};
  ccReadBurst(CC_PATABLE, pa, sizeof(pa));
  Serial.printf("FREQ=0x%02X%02X%02X (%.4f MHz)\n",
                ccReadReg(CC_FREQ2), ccReadReg(CC_FREQ1), ccReadReg(CC_FREQ0), currentFreqMHz);
  Serial.printf("PKTCTRL0=0x%02X (期望 0x32), MDMCFG2=0x%02X (期望 0x30), FREND0=0x%02X (期望 0x11)\n",
                ccReadReg(CC_PKTCTRL0), ccReadReg(CC_MDMCFG2), ccReadReg(CC_FREND0));
  Serial.printf("PATABLE[0..1]=0x%02X, 0x%02X (期望 0x00, 0xC0)\n", pa[0], pa[1]);
  bool txOk = ccEnterTx();
  Serial.printf("进入 TX: %s, MARCSTATE=0x%02X (期望 0x13), FSCAL1=0x%02X (!=0x3F 表示锁相成功)\n",
                txOk ? "PASS" : "FAIL", ccRadioState(), ccReadReg(CC_FSCAL1));
  ccEnterIdle();
  Serial.println("=======================================================\n");
}

static bool ccInitAsyncOOK(float freqMHz) {
  pinMode(PIN_CSN, OUTPUT);
  digitalWrite(PIN_CSN, HIGH);
  pinMode(PIN_GDO0, INPUT_PULLDOWN);

  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, -1);
  ccReset();

  uint8_t partnum = ccReadStatus(CC_PARTNUM);
  uint8_t version = ccReadStatus(CC_VERSION);
  Serial.printf("[CC1101] PARTNUM=0x%02X, VERSION=0x%02X\n", partnum, version);

  if (partnum != 0x00 || (version != 0x14 && version != 0x04)) {
    Serial.println("[错误] 未检测到 CC1101! 请检查 3.3V 供电及 SPI 接线 (SCK=18, MISO=19, MOSI=23, CSN=5)");
    return false;
  }

  ccStrobe(CC_SIDLE);
  ccWaitMarcState(0x01, 20);
  // 先完成开机 GDO0 物理连线自检，通过后再在 setup() 挂载硬件 RMT
  ccTestGdo0Wiring();

  // 与 ximloke/pixmob-studio 在 922.36 MHz + 433M CC1101 上实测 3 米点亮完全一致的寄存器组!
  ccWriteReg(CC_IOCFG2,   0x2E);  // High-Z
  ccWriteReg(CC_IOCFG0,   0x2E);  // High-Z (TX 时自动作数据输入，IDLE 不抢线)
  ccWriteReg(CC_FIFOTHR,  0x47);
  ccWriteReg(CC_PKTCTRL1, 0x04);
  ccWriteReg(CC_PKTCTRL0, 0x32);  // 异步串口模式，无限包长
  ccWriteReg(CC_CHANNR,   0x00);
  ccWriteReg(CC_FSCTRL1,  0x06);
  ccWriteReg(CC_FSCTRL0,  0x00);
  ccWriteReg(CC_MDMCFG4,  0x07);  // ~5 kBaud 采样率，匹配 2 kBaud (512us/bit)
  ccWriteReg(CC_MDMCFG3,  0x93);
  ccWriteReg(CC_MDMCFG2,  0x30);  // ASK/OOK, 无同步字
  ccWriteReg(CC_MDMCFG1,  0x02);
  ccWriteReg(CC_MDMCFG0,  0xF8);
  ccWriteReg(CC_DEVIATN,  0x47);
  ccWriteReg(CC_MCSM1,    0x30);  // TX 结束回 IDLE
  ccWriteReg(CC_MCSM0,    0x18);  // IDLE -> TX 自动校准
  ccWriteReg(CC_FOCCFG,   0x16);
  ccWriteReg(CC_BSCFG,    0x1C);
  ccWriteReg(CC_AGCCTRL2, 0xC7);
  ccWriteReg(CC_AGCCTRL1, 0x00);
  ccWriteReg(CC_AGCCTRL0, 0xB2);
  ccWriteReg(CC_FREND1,   0x56);
  ccWriteReg(CC_FREND0,   0x11);  // OOK: '0' -> PATABLE[0], '1' -> PATABLE[1]
  // 高 VCO 配置: 适用于 >430.5 MHz 的 433 频段以及 900-928 MHz 频段
  ccWriteReg(CC_FSCAL3,   0xE9);
  ccWriteReg(CC_FSCAL2,   0x2A);
  ccWriteReg(CC_FSCAL1,   0x00);
  ccWriteReg(CC_FSCAL0,   0x1F);
  ccWriteReg(CC_FSTEST,   0x59);
  ccWriteReg(CC_TEST2,    0x81);
  ccWriteReg(CC_TEST1,    0x35);
  ccWriteReg(CC_TEST0,    0x09);

  // PATABLE: index 0 = 0x00 (关发射), index 1 = 0xC0 (+10 dBm)
  const uint8_t paTable[8] = {0x00, 0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00};
  ccWriteBurst(CC_PATABLE, paTable, sizeof(paTable));

  ccSetFrequencyMHz(freqMHz);

  bool txOk = ccEnterTx();
  Serial.printf("[自检] CC1101 TX 与 PLL 锁相: %s (MARCSTATE=0x%02X, FSCAL1=0x%02X)\n",
                txOk ? "PASS" : "FAIL", ccRadioState(), ccReadReg(CC_FSCAL1));
  ccEnterIdle();
  return txOk;
}

// ======================== PixMob Wave2 协议编码与发射 ========================

static uint16_t pixmobCrc12(const uint8_t encodedBody[7]) {
  uint16_t reg = CRC_INIT;
  for (int i = 0; i < 7; i++) {
    uint8_t b = encodedBody[i];
    for (int bit = 7; bit >= 0; bit--) {
      reg ^= (b >> bit) & 1;
      reg = (reg & 1) ? ((reg >> 1) ^ CRC_POLY_REVERSED) : (reg >> 1);
      reg &= 0x0FFF;
    }
  }
  return reg;
}

static void pixmobEncodeFrame(const uint8_t body[7], uint8_t out9[9]) {
  uint8_t encodedBody[7];
  for (int i = 0; i < 7; i++) {
    encodedBody[i] = LINE_CODE_MSB[body[i] & 0x3F];
  }
  uint16_t crc = pixmobCrc12(encodedBody);
  out9[0] = LINE_CODE_MSB[crc & 0x3F];
  for (int i = 0; i < 7; i++) {
    out9[i + 1] = encodedBody[i];
  }
  out9[8] = LINE_CODE_MSB[(crc >> 6) & 0x3F];
}

static void pixmobUnpack90Bits(const uint8_t frame9[9], uint8_t bits[90]) {
  int n = 0;
  for (int p = 0; p < 2; p++) {
    for (int b = 7; b >= 0; b--) bits[n++] = (PREAMBLE_BYTE >> b) & 1;
  }
  bits[n++] = 0;
  bits[n++] = 1;
  for (int i = 0; i < 9; i++) {
    for (int b = 7; b >= 0; b--) bits[n++] = (frame9[i] >> b) & 1;
  }
}

// 软件微秒回退发射 (仅当硬件 RMT 不可用时启用)
static void pixmobTransmitRaw9FallbackAt(const uint8_t bits[90], uint32_t startUs) {
  for (int i = 0; i <= 90; i++) {
    uint32_t edgeAt = startUs + (uint32_t)i * BIT_TIME_US;
    while ((int32_t)(micros() - edgeAt) < 0) {
    }
    digitalWrite(PIN_GDO0, (i < 90 && bits[i]) ? HIGH : LOW);
  }
}

// 发送单帧 90-bit 信号并凑满 50.00 ms 帧周期 (优先走硬件 RMT，零中断抖动)
static void pixmobSendRaw9(const uint8_t frame9[9], bool leaveTxOn = true) {
  if (!radioReady) return;
  if (!ccEnterTx()) return;

  uint8_t bits[90];
  pixmobUnpack90Bits(frame9, bits);

  bool sentByRmt = false;
  if (rmtReady) {
    sentByRmt = rmtSendBits90(bits);
    if (!sentByRmt) {
      Serial.println("[RMT] 发送异常，切换回微秒定时回退模式");
      rmtDetachGdo0();
      pinMode(PIN_GDO0, OUTPUT);
      digitalWrite(PIN_GDO0, LOW);
    }
  }

  if (!sentByRmt) {
    uint32_t startUs = micros();
    pixmobTransmitRaw9FallbackAt(bits, startUs);
    uint32_t endUs = startUs + FRAME_PERIOD_US;
    while ((int32_t)(micros() - endUs) < 0) {
    }
  }

  if (!leaveTxOn) ccEnterIdle();
  lastFrameMs = millis();
}

static void pixmobBuildColorFrame(uint8_t r, uint8_t g, uint8_t b,
                                  uint8_t attack, uint8_t hold, uint8_t release,
                                  uint8_t rnd, uint8_t group, uint8_t out9[9]) {
  uint8_t body[7] = {
      MODE_STREAM,  // 永远只用安全的 0x00 流式模式，严禁 0x0F / 0x11!
      (uint8_t)(g >> 2),
      (uint8_t)(r >> 2),
      (uint8_t)(b >> 2),
      (uint8_t)(((attack & 7) << 3) | (rnd & 7)),
      (uint8_t)(((release & 7) << 3) | (hold & 7)),
      (uint8_t)(group & 0x1F),
  };
  pixmobEncodeFrame(body, out9);
}

static void pixmobSendColor(uint8_t r, uint8_t g, uint8_t b,
                            uint8_t attack, uint8_t hold, uint8_t release,
                            uint8_t rnd, uint8_t group, bool leaveTxOn = true) {
  uint8_t frame9[9];
  pixmobBuildColorFrame(r, g, b, attack, hold, release, rnd, group, frame9);
  pixmobSendRaw9(frame9, leaveTxOn);
}

static bool selfTestVectors() {
  const uint8_t wakeBody[7] = {0x00, 0x00, 0x00, 0x00, 0x08, 0x0F, 0x00};
  const uint8_t wakeExp[9]  = {0x56, 0x84, 0x84, 0x84, 0x84, 0x62, 0x36, 0x84, 0x29};
  // wine_fade_in: mode=0, G=0, R=47, B=0, attack=4(0x20), release=2/hold=3(0x13), group=0
  const uint8_t wineBody[7] = {0x00, 0x00, 47, 0x00, 0x20, 0x13, 0x00};
  const uint8_t wineExp[9]  = {0xA6, 0x84, 0x84, 0xB5, 0x84, 0x8C, 0x45, 0x84, 0xA1};

  uint8_t out[9];
  pixmobEncodeFrame(wakeBody, out);
  if (memcmp(out, wakeExp, 9) != 0) return false;
  pixmobEncodeFrame(wineBody, out);
  if (memcmp(out, wineExp, 9) != 0) return false;
  return true;
}

static void hsvToRgb(uint16_t hue, uint8_t &r, uint8_t &g, uint8_t &b) {
  hue %= 360;
  uint8_t region = hue / 60;
  uint8_t rem = (uint8_t)((hue % 60) * 255 / 60);
  switch (region) {
    case 0: r = 255; g = rem; b = 0; break;
    case 1: r = 255 - rem; g = 255; b = 0; break;
    case 2: r = 0; g = 255; b = rem; break;
    case 3: r = 0; g = 255 - rem; b = 255; break;
    case 4: r = rem; g = 0; b = 255; break;
    default: r = 255; g = 0; b = 255 - rem; break;
  }
}

// 执行 35 秒亚洲版唤醒序列 (700 帧 nothing 黑帧 + 5 秒安全红灯 wine_fade_in，优先走硬件 RMT)
static void runWakeSequence(uint16_t wakeSeconds = 35, bool testFlashRed = true) {
  if (!radioReady) {
    Serial.println("[错误] CC1101 未就绪，无法唤醒");
    return;
  }
  wirelessFxActive = false;
  demoRunning = false;
  keepAliveOn = false;

  uint32_t wakeFrames = (uint32_t)wakeSeconds * 20;  // 每秒 20 帧 (50ms)
  uint32_t redFrames  = testFlashRed ? 100 : 0;      // 5 秒测试红灯 (100 帧)

  uint8_t wakeFrame[9], redFrame[9];
  pixmobBuildColorFrame(0, 0, 0, 1, 7, 1, 0, currentGroup, wakeFrame);        // nothing
  pixmobBuildColorFrame(47 << 2, 0, 0, 4, 3, 2, 0, currentGroup, redFrame);   // wine_fade_in

  Serial.printf("[唤醒] 开始在 %.4f MHz 发送 %lu 帧黑帧 (%u 秒) + %lu 帧安全红灯 (512us/bit, RMT=%d)...\n",
                currentFreqMHz, (unsigned long)wakeFrames, wakeSeconds,
                (unsigned long)redFrames, rmtReady ? 1 : 0);
  Serial.println("[提示] 发送过程中输入 x 可随时中止；停发几秒后手环会自动熄灭。");

  if (!ccEnterTx()) return;
  uint32_t nextStart = micros() + 1000;
  uint8_t wakeBits[90], redBits[90];
  pixmobUnpack90Bits(wakeFrame, wakeBits);
  pixmobUnpack90Bits(redFrame, redBits);

  for (uint32_t i = 0; i < wakeFrames; i++) {
    if (Serial.available()) {
      int c = Serial.peek();
      if (c == 'x' || c == 'X') {
        while (Serial.available()) Serial.read();
        ccEnterIdle();
        Serial.println("[唤醒] 已手动中止。");
        return;
      }
      Serial.read();
    }
    if (rmtReady) {
      rmtSendBits90(wakeBits);
    } else {
      while ((int32_t)(nextStart - micros()) > 2000) delay(1);
      pixmobTransmitRaw9FallbackAt(wakeBits, nextStart);
      nextStart += FRAME_PERIOD_US;
    }
    if ((i + 1) % 140 == 0) {
      Serial.printf("  唤醒进度: %lu%%\n", (unsigned long)((i + 1) * 100 / wakeFrames));
    }
  }

  if (testFlashRed) {
    Serial.println("[唤醒] 唤醒完成！正在发送 5 秒安全红灯 (wine_fade_in)...");
    for (uint32_t i = 0; i < redFrames; i++) {
      if (rmtReady) {
        rmtSendBits90(redBits);
      } else {
        while ((int32_t)(nextStart - micros()) > 2000) delay(1);
        pixmobTransmitRaw9FallbackAt(redBits, nextStart);
        nextStart += FRAME_PERIOD_US;
      }
    }
  }

  ccEnterIdle();
  lastFrameMs = millis();
  idleKeepAwake = true;
  lastIdleAwakeMs = millis();
  Serial.println("[唤醒] 结束！如果刚才看到手环亮红灯，现在可以立刻输 r/g/b/y/p/c/W/demo 或无线推送了！(已开启每2秒黑帧防睡死)");
}

static void runFreqScan() {
  if (!radioReady) return;
  const float freqs[] = {922.36f, 922.30f, 922.42f, 922.20f, 922.50f, 433.92f};
  const int count = sizeof(freqs) / sizeof(freqs[0]);

  Serial.println("[扫频] 在 922.36 MHz 附近逐点测试 (每档 35 秒唤醒 + 5 秒安全红灯，看到亮红灯立刻输 x 回车停下)...");
  for (int k = 0; k < count; k++) {
    Serial.printf("\n--- [%d/%d] 测试频点 %.3f MHz ---\n", k + 1, count, freqs[k]);
    ccSetFrequencyMHz(freqs[k]);
    runWakeSequence(35, true);
    uint32_t t0 = millis();
    while (millis() - t0 < 1500) {
      if (Serial.available()) {
        while (Serial.available()) Serial.read();
        Serial.println("[扫频] 收到输入，已停留在当前频点!");
        return;
      }
      delay(10);
    }
  }
  Serial.println("[扫频] 全部频点测试完毕。");
}

static void setTargetColor(uint8_t r, uint8_t g, uint8_t b,
                           uint8_t atk = 0, uint8_t hld = 7, uint8_t rel = 2,
                           bool quiet = false) {
  curR = r;
  curG = g;
  curB = b;
  curAttack = atk & 7;
  curHold = hld & 7;
  curRelease = rel & 7;

  if (r < 4 && g < 4 && b < 4) {
    keepAliveOn = false;
    // 若当前高优先级无线特效正在播放，不向空中插发黑帧打断特效
    if (!wirelessFxActive) {
      pendingOffBurst = quiet ? 1 : 3;
    }
  } else {
    keepAliveOn = true;
    pendingOffBurst = 0;
    dirtyColor = true;
  }
  if (!quiet) {
    Serial.printf("[LED] RGB=(%u,%u,%u) @ %.2f MHz (atk=%u hld=%u rel=%u)\n",
                  curR, curG, curB, currentFreqMHz, curAttack, curHold, curRelease);
  }
}

// ======================== 配网存储、HMAC-SHA256 验签与无线协议解析 ========================

static int hexVal(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static bool parseHexColor6(const char *s, uint8_t &r, uint8_t &g, uint8_t &b) {
  if (*s == '#') s++;
  for (int i = 0; i < 6; i++) {
    if (hexVal(s[i]) < 0) return false;
  }
  r = (uint8_t)((hexVal(s[0]) << 4) | hexVal(s[1]));
  g = (uint8_t)((hexVal(s[2]) << 4) | hexVal(s[3]));
  b = (uint8_t)((hexVal(s[4]) << 4) | hexVal(s[5]));
  return true;
}

// 支持 %XX URL 转义解码，方便串口安全传输含空格/特殊符号/中文的 Wi-Fi 名称与密码
static void urlUnescapeInPlace(char *s) {
  char *dst = s;
  while (*s) {
    if (*s == '%' && hexVal(s[1]) >= 0 && hexVal(s[2]) >= 0) {
      *dst++ = (char)((hexVal(s[1]) << 4) | hexVal(s[2]));
      s += 3;
    } else {
      *dst++ = *s++;
    }
  }
  *dst = '\0';
}

static void loadNetConfig() {
  prefs.begin("pixmob", true);
  String ssid   = prefs.getString("ssid", "");
  String pass   = prefs.getString("pass", "");
  String uid    = prefs.getString("uid", "");
  String topic  = prefs.getString("topic", "");
  String secret = prefs.getString("secret", "");
  bool lockVal  = prefs.getBool("publock", false);
  prefs.end();

  portENTER_CRITICAL(&netCfgMux);
  strncpy(cfgWifiSsid, ssid.c_str(), sizeof(cfgWifiSsid) - 1);
  cfgWifiSsid[sizeof(cfgWifiSsid) - 1] = '\0';
  strncpy(cfgWifiPass, pass.c_str(), sizeof(cfgWifiPass) - 1);
  cfgWifiPass[sizeof(cfgWifiPass) - 1] = '\0';
  strncpy(cfgBemfaUid, uid.c_str(), sizeof(cfgBemfaUid) - 1);
  cfgBemfaUid[sizeof(cfgBemfaUid) - 1] = '\0';
  strncpy(cfgBemfaTopic, topic.c_str(), sizeof(cfgBemfaTopic) - 1);
  cfgBemfaTopic[sizeof(cfgBemfaTopic) - 1] = '\0';
  strncpy(cfgHmacSecret, secret.c_str(), sizeof(cfgHmacSecret) - 1);
  cfgHmacSecret[sizeof(cfgHmacSecret) - 1] = '\0';
  cfgPubLock = lockVal;
  portEXIT_CRITICAL(&netCfgMux);
}

static void saveWifiConfig(const char *ssid, const char *pass) {
  prefs.begin("pixmob", false);
  prefs.putString("ssid", ssid);
  prefs.putString("pass", pass);
  prefs.end();

  portENTER_CRITICAL(&netCfgMux);
  strncpy(cfgWifiSsid, ssid, sizeof(cfgWifiSsid) - 1);
  cfgWifiSsid[sizeof(cfgWifiSsid) - 1] = '\0';
  strncpy(cfgWifiPass, pass, sizeof(cfgWifiPass) - 1);
  cfgWifiPass[sizeof(cfgWifiPass) - 1] = '\0';
  netConfigDirty = true;
  portEXIT_CRITICAL(&netCfgMux);

  Serial.printf("[配网] Wi-Fi 配置已保存至闪存: SSID='%s' (密码长度=%u)，正在后台重连...\n",
                cfgWifiSsid, (unsigned)strlen(cfgWifiPass));
}

static void saveBemfaConfig(const char *uid, const char *topic, const char *secretOrNull) {
  prefs.begin("pixmob", false);
  prefs.putString("uid", uid);
  prefs.putString("topic", topic);
  if (secretOrNull != nullptr) {
    prefs.putString("secret", secretOrNull);
  }
  prefs.end();

  portENTER_CRITICAL(&netCfgMux);
  strncpy(cfgBemfaUid, uid, sizeof(cfgBemfaUid) - 1);
  cfgBemfaUid[sizeof(cfgBemfaUid) - 1] = '\0';
  strncpy(cfgBemfaTopic, topic, sizeof(cfgBemfaTopic) - 1);
  cfgBemfaTopic[sizeof(cfgBemfaTopic) - 1] = '\0';
  if (secretOrNull != nullptr) {
    strncpy(cfgHmacSecret, secretOrNull, sizeof(cfgHmacSecret) - 1);
    cfgHmacSecret[sizeof(cfgHmacSecret) - 1] = '\0';
  }
  netConfigDirty = true;
  portEXIT_CRITICAL(&netCfgMux);

  bool hasSec = (cfgHmacSecret[0] != '\0');
  Serial.printf("[配网] 巴法云配置已保存至闪存: Topic='%s', HMAC鉴权=%s\n",
                cfgBemfaTopic, hasSec ? "已启用" : "未设置(明文调试模式)");
}

static void printNetStatus() {
  char ipBuf[24];
  char topicBuf[48];
  bool hasSec = false;
  portENTER_CRITICAL(&netCfgMux);
  strncpy(ipBuf, netLocalIp, sizeof(ipBuf));
  ipBuf[sizeof(ipBuf) - 1] = '\0';
  strncpy(topicBuf, cfgBemfaTopic[0] ? cfgBemfaTopic : "-", sizeof(topicBuf));
  topicBuf[sizeof(topicBuf) - 1] = '\0';
  hasSec = (cfgHmacSecret[0] != '\0');
  portEXIT_CRITICAL(&netCfgMux);

  Serial.printf("NETSTATUS WIFI=%d IP=%s RSSI=%d BEMFA=%d NTP=%d LOCK=%d SEC=%d TOPIC=%s FX=%d\n",
                netWifiConnected ? 1 : 0,
                ipBuf,
                netWifiRssi,
                netBemfaConnected ? 1 : 0,
                netNtpSynced ? 1 : 0,
                cfgPubLock ? 1 : 0,
                hasSec ? 1 : 0,
                topicBuf,
                wirelessFxActive ? 1 : 0);
}

static void setPubLockState(bool lockOn, const char *sourceTag) {
  cfgPubLock = lockOn;
  prefs.begin("pixmob", false);
  prefs.putBool("publock", lockOn);
  prefs.end();

  if (lockOn && wirelessFxActive) {
    wirelessFxActive = false;
    if (keepAliveOn) {
      dirtyColor = true;
    } else {
      pendingOffBurst = 3;
    }
  }
  Serial.printf("[%s] 公网无线控制已%s (LOCK=%d)\n",
                sourceTag, lockOn ? "屏蔽 (上台独占安全态)" : "恢复允许", lockOn ? 1 : 0);
  printNetStatus();
}

// 计算 HMAC-SHA256 前 8 字节 (16 个小写 hex 字符，64-bit 认证标签)
static bool computeHmacHex16(const char *secret, const char *msg, size_t msgLen, char outHex17[17]) {
  uint8_t digest[32] = {0};
  const mbedtls_md_info_t *mdInfo = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
  if (!mdInfo) return false;

  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  int rc = mbedtls_md_setup(&ctx, mdInfo, 1);
  if (rc == 0) {
    rc = mbedtls_md_hmac_starts(&ctx, (const unsigned char *)secret, strlen(secret));
  }
  if (rc == 0) {
    rc = mbedtls_md_hmac_update(&ctx, (const unsigned char *)msg, msgLen);
  }
  if (rc == 0) {
    rc = mbedtls_md_hmac_finish(&ctx, digest);
  }
  mbedtls_md_free(&ctx);
  if (rc != 0) return false;

  static const char *hexChars = "0123456789abcdef";
  for (int i = 0; i < 8; i++) {
    outHex17[i * 2]     = hexChars[(digest[i] >> 4) & 0x0F];
    outHex17[i * 2 + 1] = hexChars[digest[i] & 0x0F];
  }
  outHex17[16] = '\0';
  return true;
}

// 解析指令负载 (硬件沙箱强制裁剪 duration <= 20000 ms, steps <= 20, 绝不允许改频或写 EEPROM)
static bool parseWirelessCmdPayload(const char *payload, WirelessCmd &out) {
  memset(&out, 0, sizeof(out));
  out.hold = 7;
  out.release = 2;

  if (strcmp(payload, "off") == 0) {
    out.op = WOP_OFF;
    return true;
  }
  if (strcmp(payload, "sleep") == 0) {
    out.op = WOP_SLEEP;
    return true;
  }
  if (strcmp(payload, "on") == 0) {
    out.op = WOP_SOLID;
    out.r1 = 255; out.g1 = 30; out.b1 = 80;
    out.durationMs = 5000;
    return true;
  }
  if (strcmp(payload, "wake") == 0 || strncmp(payload, "wake:", 5) == 0) {
    out.op = WOP_WAKE;
    uint32_t dur = 15000;
    if (strncmp(payload, "wake:", 5) == 0) {
      dur = (uint32_t)strtoul(payload + 5, nullptr, 10);
    }
    out.durationMs = constrain(dur, 1000UL, WIRELESS_MAX_DURATION_MS);
    return true;
  }

  // solid:RRGGBB[,dur_ms[,atk,hld,rel]]
  if (strncmp(payload, "solid:", 6) == 0) {
    const char *p = payload + 6;
    if (!parseHexColor6(p, out.r1, out.g1, out.b1)) return false;
    p += (*p == '#') ? 7 : 6;
    uint32_t dur = 4000;
    int atk = 0, hld = 7, rel = 2;
    if (*p == ',') {
      sscanf(p + 1, "%lu,%d,%d,%d", (unsigned long *)&dur, &atk, &hld, &rel);
    }
    out.op = WOP_SOLID;
    out.durationMs = constrain(dur, 100UL, WIRELESS_MAX_DURATION_MS);
    out.attack  = (uint8_t)constrain(atk, 0, 7);
    out.hold    = (uint8_t)constrain(hld, 0, 7);
    out.release = (uint8_t)constrain(rel, 0, 7);
    return true;
  }

  // pulse:RRGGBB[,dur_ms[,period_ms]]
  if (strncmp(payload, "pulse:", 6) == 0) {
    const char *p = payload + 6;
    if (!parseHexColor6(p, out.r1, out.g1, out.b1)) return false;
    p += (*p == '#') ? 7 : 6;
    uint32_t dur = 5000, period = 1000;
    if (*p == ',') {
      sscanf(p + 1, "%lu,%lu", (unsigned long *)&dur, (unsigned long *)&period);
    }
    out.op = WOP_PULSE;
    out.durationMs = constrain(dur, 300UL, WIRELESS_MAX_DURATION_MS);
    out.periodMs   = (uint16_t)constrain(period, 300UL, 5000UL);
    return true;
  }

  // strobe:RRGGBB[-RRGGBB][,dur_ms[,interval_ms]]
  if (strncmp(payload, "strobe:", 7) == 0) {
    const char *p = payload + 7;
    if (!parseHexColor6(p, out.r1, out.g1, out.b1)) return false;
    p += (*p == '#') ? 7 : 6;
    out.r2 = 0; out.g2 = 0; out.b2 = 0;
    if (*p == '-') {
      p++;
      if (!parseHexColor6(p, out.r2, out.g2, out.b2)) return false;
      p += (*p == '#') ? 7 : 6;
    }
    uint32_t dur = 4000, interval = 150;
    if (*p == ',') {
      sscanf(p + 1, "%lu,%lu", (unsigned long *)&dur, (unsigned long *)&interval);
    }
    out.op = WOP_STROBE;
    out.durationMs = constrain(dur, 200UL, WIRELESS_MAX_DURATION_MS);
    out.periodMs   = (uint16_t)constrain(interval, 100UL, 2000UL);
    return true;
  }

  // show:RRGGBB@ms,RRGGBB@ms... 或 showL:dur_ms:RRGGBB@ms,RRGGBB@ms... (循环剧本)
  bool loopShow = (strncmp(payload, "showL:", 6) == 0);
  if (strncmp(payload, "show:", 5) == 0 || loopShow) {
    const char *p = payload + (loopShow ? 6 : 5);
    uint32_t requestedTotalMs = 0;
    if (loopShow) {
      char *endNum = nullptr;
      requestedTotalMs = (uint32_t)strtoul(p, &endNum, 10);
      if (!endNum || *endNum != ':') return false;
      p = endNum + 1;
    }

    uint32_t sumStepsMs = 0;
    while (*p && out.stepCount < WIRELESS_MAX_STEPS) {
      uint8_t sr = 0, sg = 0, sb = 0;
      if (!parseHexColor6(p, sr, sg, sb)) return false;
      p += (*p == '#') ? 7 : 6;
      uint32_t stepDur = 400;
      if (*p == '@' || *p == ':') {
        char *endDur = nullptr;
        stepDur = (uint32_t)strtoul(p + 1, &endDur, 10);
        p = endDur ? endDur : (p + 1);
      }
      stepDur = constrain(stepDur, 100UL, WIRELESS_MAX_DURATION_MS);
      out.steps[out.stepCount].r = sr;
      out.steps[out.stepCount].g = sg;
      out.steps[out.stepCount].b = sb;
      out.steps[out.stepCount].durMs = (uint16_t)stepDur;
      out.stepCount++;
      sumStepsMs += stepDur;

      if (*p == ',' || *p == ';') {
        p++;
      } else if (*p == '\0') {
        break;
      } else {
        return false;
      }
    }
    if (out.stepCount == 0) return false;
    out.op = WOP_SHOW;
    out.periodMs = loopShow ? 1 : 0;
    uint32_t totalDur = loopShow ? requestedTotalMs : sumStepsMs;
    out.durationMs = constrain(totalDur, 100UL, WIRELESS_MAX_DURATION_MS);
    return true;
  }

  return false;
}

// 四层安全校验入口: v1|<ts_ms>|<cmd_payload>|<hmac_hex16>
static bool verifyAndParseWirelessMsg(const char *msg, const char *secret,
                                      bool ntpSynced, int64_t nowEpochMs,
                                      WirelessCmd &outCmd) {
  bool requireHmac = (secret != nullptr && secret[0] != '\0');

  if (strncmp(msg, "v1|", 3) != 0) {
    if (!requireHmac) {
      Serial.println("[安全提示] 未配置 HMAC 密钥，放行调试明文指令 (建议在控制台生成密钥)");
      return parseWirelessCmdPayload(msg, outCmd);
    }
    Serial.println("[安全拦截] 拒绝无签名或协议版本不匹配的报文");
    return false;
  }

  // 定位最后一个 '|'，左侧为完整待签名原文 "v1|<ts_ms>|<cmd_payload>"，右侧为 16 位 hex 签名
  const char *lastPipe = strrchr(msg, '|');
  const char *secondPipe = strchr(msg + 3, '|');
  if (!lastPipe || !secondPipe || secondPipe >= lastPipe) {
    Serial.println("[安全拦截] 报文结构非法");
    return false;
  }

  const char *sigHex = lastPipe + 1;
  size_t signedLen = (size_t)(lastPipe - msg);

  if (requireHmac) {
    if (strlen(sigHex) != 16) {
      Serial.println("[安全拦截] 签名长度非法 (需 16 hex)");
      return false;
    }
    char expectedHex[17] = {0};
    if (!computeHmacHex16(secret, msg, signedLen, expectedHex)) {
      Serial.println("[安全拦截] HMAC 计算内部错误");
      return false;
    }
    // 常量时间比对，防止计时侧信道
    uint8_t diff = 0;
    for (int i = 0; i < 16; i++) {
      char c = sigHex[i];
      if (c >= 'A' && c <= 'F') c = (char)(c - 'A' + 'a');
      diff |= (uint8_t)(c ^ expectedHex[i]);
    }
    if (diff != 0) {
      Serial.println("[安全拦截] HMAC-SHA256 签名校验失败！已丢弃伪造/篡改指令");
      return false;
    }
  } else {
    Serial.println("[安全提示] 当前未配置 HMAC 密钥，建议在桌面控制台生成并写入 ESP32");
  }

  // 解析毫秒级时间戳 ts_ms 并做防重放校验
  char tsBuf[24] = {0};
  size_t tsLen = (size_t)(secondPipe - (msg + 3));
  if (tsLen == 0 || tsLen >= sizeof(tsBuf)) {
    Serial.println("[安全拦截] 时间戳字段非法");
    return false;
  }
  memcpy(tsBuf, msg + 3, tsLen);
  tsBuf[tsLen] = '\0';
  for (size_t i = 0; i < tsLen; i++) {
    if (!isdigit((unsigned char)tsBuf[i])) {
      Serial.println("[安全拦截] 时间戳包含非数字字符");
      return false;
    }
  }
  uint64_t tsMs = strtoull(tsBuf, nullptr, 10);
  if (tsMs == 0) {
    Serial.println("[安全拦截] 时间戳不能为 0");
    return false;
  }

  if (ntpSynced) {
    int64_t skewMs = (int64_t)tsMs - nowEpochMs;
    if (skewMs < -WIRELESS_NTP_WINDOW_MS || skewMs > WIRELESS_NTP_WINDOW_MS) {
      Serial.printf("[安全拦截] 时间戳超出 ±120s 窗口 (skew=%lld ms)，拒绝过期/重放包\n",
                    (long long)skewMs);
      return false;
    }
  }

  if (tsMs <= lastAcceptedTsMs) {
    Serial.printf("[安全拦截] 检测到重放或乱序旧包 (ts=%llu <= last=%llu)，已拦截\n",
                  (unsigned long long)tsMs, (unsigned long long)lastAcceptedTsMs);
    return false;
  }

  // 提取中间 <cmd_payload> 子串并送入硬件沙箱解析
  size_t cmdLen = (size_t)(lastPipe - (secondPipe + 1));
  if (cmdLen == 0 || cmdLen >= 300) {
    Serial.println("[安全拦截] 指令负载长度超限");
    return false;
  }
  char cmdBuf[304];
  memcpy(cmdBuf, secondPipe + 1, cmdLen);
  cmdBuf[cmdLen] = '\0';

  if (!parseWirelessCmdPayload(cmdBuf, outCmd)) {
    Serial.printf("[安全拦截] 未知或非法无线指令负载: '%s'\n", cmdBuf);
    return false;
  }

  lastAcceptedTsMs = tsMs;
  return true;
}

// ======================== Core 0 后台网络任务 (绝不触碰 SPI / CC1101) ========================

static void bemfaHandleTcpLine(char *line, const char *secret) {
  size_t len = strlen(line);
  while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n' || line[len - 1] == ' ')) {
    line[--len] = '\0';
  }
  if (len == 0) return;

  // 订阅确认或心跳响应
  if (strncmp(line, "cmd=1&res=1", 11) == 0) {
    Serial.println("[巴法云] 主题订阅成功 (cmd=1&res=1) ✓");
    return;
  }
  if (strncmp(line, "cmd=0&", 6) == 0 || strcmp(line, "cmd=2&res=1") == 0) {
    return;
  }

  // 仅处理巴法云实时下发消息: cmd=2&uid=...&topic=...&msg=<payload>
  if (strncmp(line, "cmd=2&", 6) != 0) {
    return;
  }
  const char *msgTag = strstr(line, "&msg=");
  if (!msgTag) return;
  const char *msgVal = msgTag + 5;

  // 第一道闸: 硬件/串口 Kill Switch
  if (cfgPubLock) {
    Serial.println("[无线拦截] 已开启公网屏蔽 (LOCK=1)，丢弃云端下发指令");
    return;
  }

  // 第二道闸: 500ms 冷却限流防洪泛 (off/sleep 紧急关灯指令允许随时通过)
  uint32_t nowMs = millis();
  bool isUrgentStop = (strstr(msgVal, "|off|") != nullptr || strstr(msgVal, "|sleep|") != nullptr ||
                       strcmp(msgVal, "off") == 0);
  if (!isUrgentStop && lastWirelessAcceptMs != 0 && (nowMs - lastWirelessAcceptMs < WIRELESS_COOLDOWN_MS)) {
    Serial.println("[无线限流] 触发 500ms 冷却保护，忽略高频刷屏包");
    return;
  }

  time_t nowSec = time(nullptr);
  bool ntpOk = (nowSec >= 1700000000);
  netNtpSynced = ntpOk;
  int64_t nowEpochMs = ntpOk ? ((int64_t)nowSec * 1000LL) : 0;

  WirelessCmd parsed;
  if (verifyAndParseWirelessMsg(msgVal, secret, ntpOk, nowEpochMs, parsed)) {
    lastWirelessAcceptMs = nowMs;
    if (wirelessQueue != nullptr) {
      // 长度 1 覆盖队列: 新特效直接顶替尚未消费的旧包，绝不堆积延迟!
      xQueueOverwrite(wirelessQueue, &parsed);
    }
  }
}

static void netTaskMain(void *param) {
  (void)param;
  WiFiClient tcpClient;
  char ssid[64]   = {0};
  char pass[64]   = {0};
  char uid[64]    = {0};
  char topic[48]  = {0};
  char secret[96] = {0};

  char tcpRxBuf[768];
  size_t tcpRxPos = 0;

  uint32_t lastWifiAttemptMs  = 0;
  uint32_t lastBemfaAttemptMs = 0;
  uint32_t lastPingMs         = 0;
  uint32_t lastRxActivityMs   = 0;
  bool ntpConfigured          = false;

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);

  for (;;) {
    bool reload = false;
    portENTER_CRITICAL(&netCfgMux);
    if (netConfigDirty) {
      reload = true;
      netConfigDirty = false;
    }
    strncpy(ssid, cfgWifiSsid, sizeof(ssid));
    strncpy(pass, cfgWifiPass, sizeof(pass));
    strncpy(uid, cfgBemfaUid, sizeof(uid));
    strncpy(topic, cfgBemfaTopic, sizeof(topic));
    strncpy(secret, cfgHmacSecret, sizeof(secret));
    portEXIT_CRITICAL(&netCfgMux);

    if (reload) {
      if (tcpClient.connected()) tcpClient.stop();
      netBemfaConnected = false;
      tcpRxPos = 0;
      if (ssid[0] != '\0') {
        WiFi.disconnect(false, false);
        delay(100);
        WiFi.begin(ssid, pass);
        WiFi.setSleep(false);  // 降低无线推送延迟
        lastWifiAttemptMs = millis();
      } else {
        WiFi.disconnect(true, false);
      }
    }

    // 未配置 Wi-Fi 时安静休眠，绝不干扰有线模式
    if (ssid[0] == '\0') {
      netWifiConnected = false;
      netBemfaConnected = false;
      vTaskDelay(pdMS_TO_TICKS(500));
      continue;
    }

    wl_status_t wst = WiFi.status();
    if (wst != WL_CONNECTED) {
      if (netWifiConnected) {
        Serial.println("[Wi-Fi] 连接已断开，等待自动重连...");
      }
      netWifiConnected = false;
      netBemfaConnected = false;
      if (tcpClient.connected()) tcpClient.stop();

      uint32_t now = millis();
      if (lastWifiAttemptMs == 0 || (now - lastWifiAttemptMs >= 12000)) {
        lastWifiAttemptMs = now;
        Serial.printf("[Wi-Fi] 正在连接热点 '%s'...\n", ssid);
        WiFi.begin(ssid, pass);
        WiFi.setSleep(false);
      }
      vTaskDelay(pdMS_TO_TICKS(300));
      continue;
    }

    // Wi-Fi 已连上
    if (!netWifiConnected) {
      netWifiConnected = true;
      IPAddress ip = WiFi.localIP();
      portENTER_CRITICAL(&netCfgMux);
      snprintf(netLocalIp, sizeof(netLocalIp), "%u.%u.%u.%u", ip[0], ip[1], ip[2], ip[3]);
      portEXIT_CRITICAL(&netCfgMux);
      Serial.printf("[Wi-Fi] 已连接! IP=%s, RSSI=%d dBm\n", netLocalIp, WiFi.RSSI());
      if (!ntpConfigured) {
        configTime(0, 0, "ntp.aliyun.com", "ntp.tencent.com", "pool.ntp.org");
        ntpConfigured = true;
      }
    }
    netWifiRssi = WiFi.RSSI();
    if (time(nullptr) >= 1700000000) {
      netNtpSynced = true;
    }

    // 若尚未配置巴法云 UID 或 Topic，仅保持 Wi-Fi 在线
    if (uid[0] == '\0' || topic[0] == '\0') {
      netBemfaConnected = false;
      if (tcpClient.connected()) tcpClient.stop();
      vTaskDelay(pdMS_TO_TICKS(400));
      continue;
    }

    // 维护巴法云 TCP 创客云 (bemfa.com:8344) 长连接
    if (!tcpClient.connected()) {
      if (netBemfaConnected) {
        Serial.println("[巴法云] TCP 连接断开，准备重连...");
      }
      netBemfaConnected = false;
      uint32_t now = millis();
      if (lastBemfaAttemptMs == 0 || (now - lastBemfaAttemptMs >= 5000)) {
        lastBemfaAttemptMs = now;
        tcpClient.setTimeout(3);
        if (tcpClient.connect(BEMFA_HOST, BEMFA_PORT)) {
          tcpClient.setNoDelay(true);
          char subLine[192];
          snprintf(subLine, sizeof(subLine), "cmd=1&uid=%s&topic=%s\r\n", uid, topic);
          tcpClient.print(subLine);
          netBemfaConnected = true;
          tcpRxPos = 0;
          lastPingMs = millis();
          lastRxActivityMs = millis();
          Serial.printf("[巴法云] 已连接 %s:%u，订阅主题 '%s'\n", BEMFA_HOST, BEMFA_PORT, topic);
        } else {
          Serial.println("[巴法云] 连接 bemfa.com:8344 失败，5 秒后重试");
        }
      }
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }

    // 非阻塞读取 TCP 下行数据
    while (tcpClient.available() > 0) {
      int ch = tcpClient.read();
      if (ch < 0) break;
      lastRxActivityMs = millis();
      if (ch == '\n') {
        tcpRxBuf[tcpRxPos] = '\0';
        bemfaHandleTcpLine(tcpRxBuf, secret);
        tcpRxPos = 0;
      } else if (ch != '\r' && tcpRxPos < sizeof(tcpRxBuf) - 1) {
        tcpRxBuf[tcpRxPos++] = (char)ch;
      }
    }

    // 定期发送 ping\r\n 保活 + 半开死连接检测
    uint32_t now = millis();
    if (now - lastPingMs >= BEMFA_PING_INTERVAL_MS) {
      lastPingMs = now;
      tcpClient.print("ping\r\n");
    }
    if (now - lastRxActivityMs >= BEMFA_RX_WATCHDOG_MS) {
      Serial.println("[巴法云] 心跳回包超时，主动重建 TCP 连接...");
      tcpClient.stop();
      netBemfaConnected = false;
    }

    vTaskDelay(pdMS_TO_TICKS(15));
  }
}

// ======================== Core 1 高优先级无线特效引擎 ========================

static void startWirelessFx(const WirelessCmd &cmd) {
  if (cmd.op == WOP_OFF) {
    wirelessFxActive = false;
    demoRunning = false;
    keepAliveOn = false;
    idleKeepAwake = true;
    pendingOffBurst = 3;
    Serial.println("[无线指令] 立即关灯 (保留防休眠心跳)");
    return;
  }
  if (cmd.op == WOP_SLEEP) {
    wirelessFxActive = false;
    demoRunning = false;
    keepAliveOn = false;
    idleKeepAwake = false;
    pendingOffBurst = 5;
    Serial.println("[无线指令] 进入休眠省电模式");
    return;
  }

  activeFx         = cmd;
  wirelessFxActive = true;
  fxStartMs        = millis();
  fxLastFrameMs    = 0;
  fxStepIndex      = 0;
  fxStepStartMs    = fxStartMs;
  idleKeepAwake    = true;
  pendingOffBurst  = 0;

  Serial.printf("[无线特效] 启动 op=%u, 时长=%lu ms (自动压制有线流，结束后无缝恢复)\n",
                (unsigned)cmd.op, (unsigned long)cmd.durationMs);
}

static void tickWirelessFx(uint32_t now) {
  if (!wirelessFxActive) return;

  uint32_t elapsed = now - fxStartMs;
  if (elapsed >= activeFx.durationMs) {
    wirelessFxActive = false;
    idleKeepAwake = true;
    lastIdleAwakeMs = now;
    if (keepAliveOn) {
      dirtyColor = true;
      Serial.println("[无线特效] 结束 -> 自动无缝恢复有线灯光流!");
    } else {
      pendingOffBurst = 3;
      Serial.println("[无线特效] 结束 -> 关灯并转入每 2 秒防休眠保活");
    }
    return;
  }

  uint8_t r = 0, g = 0, b = 0;
  uint8_t atk = 0, hld = 2, rel = 1;
  uint32_t frameInterval = 55;

  switch (activeFx.op) {
    case WOP_WAKE: {
      uint16_t hue = (uint16_t)((elapsed * 360UL / 4500UL) % 360UL);
      hsvToRgb(hue, r, g, b);
      atk = 0; hld = 3; rel = 2;
      frameInterval = 52;
      break;
    }
    case WOP_SOLID: {
      r = activeFx.r1; g = activeFx.g1; b = activeFx.b1;
      atk = activeFx.attack; hld = activeFx.hold; rel = activeFx.release;
      frameInterval = KEEP_ALIVE_MS;
      break;
    }
    case WOP_PULSE: {
      // 余弦平滑呼吸 (底亮 10% ~ 峰值 100%)
      uint32_t p = (activeFx.periodMs >= 300) ? activeFx.periodMs : 1000;
      float phase = (float)(elapsed % p) / (float)p;
      float wave = 0.5f - 0.5f * cosf(phase * 2.0f * 3.14159265f);
      float scale = 0.10f + 0.90f * wave;
      r = (uint8_t)(activeFx.r1 * scale);
      g = (uint8_t)(activeFx.g1 * scale);
      b = (uint8_t)(activeFx.b1 * scale);
      atk = 0; hld = 2; rel = 1;
      frameInterval = 55;
      break;
    }
    case WOP_STROBE: {
      uint32_t iv = (activeFx.periodMs >= 100) ? activeFx.periodMs : 150;
      bool firstHalf = (((elapsed / iv) & 1U) == 0);
      r = firstHalf ? activeFx.r1 : activeFx.r2;
      g = firstHalf ? activeFx.g1 : activeFx.g2;
      b = firstHalf ? activeFx.b1 : activeFx.b2;
      atk = 0; hld = 1; rel = 0;
      frameInterval = 50;
      break;
    }
    case WOP_SHOW: {
      if (activeFx.stepCount == 0) {
        wirelessFxActive = false;
        return;
      }
      while (now - fxStepStartMs >= activeFx.steps[fxStepIndex].durMs) {
        fxStepStartMs += activeFx.steps[fxStepIndex].durMs;
        if (fxStepIndex + 1 < activeFx.stepCount) {
          fxStepIndex++;
        } else if (activeFx.periodMs == 1) {
          fxStepIndex = 0;
        } else {
          wirelessFxActive = false;
          if (keepAliveOn) dirtyColor = true;
          else pendingOffBurst = 3;
          return;
        }
      }
      r = activeFx.steps[fxStepIndex].r;
      g = activeFx.steps[fxStepIndex].g;
      b = activeFx.steps[fxStepIndex].b;
      atk = 0; hld = 2; rel = 1;
      frameInterval = 55;
      break;
    }
    default:
      wirelessFxActive = false;
      return;
  }

  if (fxLastFrameMs == 0 || (now - fxLastFrameMs >= frameInterval)) {
    pixmobSendColor(r, g, b, atk, hld, rel, 0, currentGroup, true);
    fxLastFrameMs = millis();
    lastIdleAwakeMs = fxLastFrameMs;
  }
}

// ======================== 串口控制台与 BOOT 硬件断闸 ========================

static void printHelp() {
  Serial.println("\n========= PixMob Wave2 亚洲版 (922.36 MHz) 有线+无线双模安全控制台 =========");
  Serial.println("  w            : 发送 35 秒唤醒序列 + 5 秒安全红灯 (首次必按! 约 40 秒)");
  Serial.println("  w60          : 发送 60 秒长唤醒 + 5 秒红灯 (深睡手环用)");
  Serial.println("  r/g/b/y/p/c/W: 切红/绿/蓝/黄/紫/青/白 (全程安全 MODE 0x00 流式模式)");
  Serial.println("  o / off      : 立即关灯 (同时中止当前无线特效)");
  Serial.println("  demo         : 开关本地彩虹循环演示");
  Serial.println("  sleep        : 关闭空闲保活黑帧，让手环十几秒后自然休眠省电");
  Serial.println("  #RRGGBB      : 快速设色 (例: #FF0040)");
  Serial.println("  C R G B [a h r]: 桌面音乐同步专用高频指令");
  Serial.println("  FLASH R G B a h r: 校准用单次闪光 (只发 1 帧，不续帧，看手环自然熄灭)");
  Serial.println("  wifi <ssid> <pass>          : 动态配置手机热点/Wi-Fi 并存入闪存 (支持 %20 转义)");
  Serial.println("  bemfa <uid> <topic> [secret]: 配置巴法云私钥、主题(如 pixmob002)与 HMAC 密钥");
  Serial.println("  publock 0|1  : 允许(0) / 屏蔽(1) 公网无线控制 (等同短按板载 BOOT 键!)");
  Serial.println("  netstatus    : 查询 Wi-Fi / 巴法云 / NTP / 安全锁实时状态");
  Serial.println("  diag         : 打印 CC1101 寄存器 / PLL锁相 / GDO0连线 / RMT 诊断");
  Serial.println("  f 922.36     : [仅限有线调试] 修改发射频点 (MHz)");
  Serial.println("  scan         : [仅限有线调试] 922.36 MHz 附近自动扫频唤醒");
  Serial.println("  h / ?        : 显示本帮助");
  Serial.println("=============================================================================\n");
}

// 按空白或 Tab 提取下一个参数 token，并自动做 %XX 解码
static char *nextToken(char *&cursor) {
  while (*cursor == ' ' || *cursor == '\t') cursor++;
  if (*cursor == '\0') return nullptr;

  char *start = cursor;
  if (*cursor == '"') {
    start = ++cursor;
    while (*cursor && *cursor != '"') cursor++;
    if (*cursor == '"') *cursor++ = '\0';
  } else {
    while (*cursor && *cursor != ' ' && *cursor != '\t') cursor++;
    if (*cursor) *cursor++ = '\0';
  }
  urlUnescapeInPlace(start);
  return start;
}

static void handleCommand(char *cmd) {
  while (*cmd == ' ' || *cmd == '\t') cmd++;
  size_t len = strlen(cmd);
  while (len > 0 && (cmd[len - 1] == ' ' || cmd[len - 1] == '\t' ||
                     cmd[len - 1] == '\r' || cmd[len - 1] == '\n')) {
    cmd[--len] = '\0';
  }
  if (len == 0) return;

  // 高频音乐同步指令: C R G B [attack hold release] (中优先级，不打断无线 AI 特效)
  if ((cmd[0] == 'C' || cmd[0] == 'c') && cmd[1] == ' ') {
    demoRunning = false;
    idleKeepAwake = true;
    int r = 0, g = 0, b = 0, a = 0, h = 7, rel = 1;
    int matched = sscanf(cmd + 2, "%d %d %d %d %d %d", &r, &g, &b, &a, &h, &rel);
    if (matched >= 3) {
      setTargetColor((uint8_t)constrain(r, 0, 255),
                     (uint8_t)constrain(g, 0, 255),
                     (uint8_t)constrain(b, 0, 255),
                     (uint8_t)constrain(a, 0, 7),
                     (uint8_t)constrain(h, 0, 7),
                     (uint8_t)constrain(rel, 0, 7),
                     true);
    }
    return;
  }

  // 校准用单次闪光: FLASH R G B attack hold release
  // 只发 1 帧，之后不续帧、不补黑帧，让手环按自身 hold/release 自然熄灭，
  // 供桌面端「手环校准」对照测量真实保持/渐暗时长。仍是 MODE 0x00 流式帧，不写 EEPROM。
  if (strncmp(cmd, "FLASH ", 6) == 0) {
    if (wirelessFxActive) {
      Serial.println("[FLASH] 无线特效播放中，已忽略");
      return;
    }
    int r = 0, g = 0, b = 0, a = 0, h = 2, rel = 1;
    if (sscanf(cmd + 6, "%d %d %d %d %d %d", &r, &g, &b, &a, &h, &rel) >= 3) {
      demoRunning = false;
      keepAliveOn = false;      // 不续帧
      dirtyColor = false;
      pendingOffBurst = 0;      // 不补黑帧
      idleKeepAwake = true;
      pixmobSendColor((uint8_t)constrain(r, 0, 255), (uint8_t)constrain(g, 0, 255),
                      (uint8_t)constrain(b, 0, 255), (uint8_t)constrain(a, 0, 7),
                      (uint8_t)constrain(h, 0, 7), (uint8_t)constrain(rel, 0, 7),
                      curRand, currentGroup, false);
      lastIdleAwakeMs = millis();  // 推迟 2 秒空闲黑帧，避免打断渐暗
    }
    return;
  }

  // 保活心跳指令 (发 3 帧黑帧防睡死；若无线特效正在播放则无需重复发黑帧)
  if (strcmp(cmd, "K") == 0) {
    demoRunning = false;
    keepAliveOn = false;
    idleKeepAwake = true;
    if (!wirelessFxActive) {
      pendingOffBurst = 0;
      uint8_t wakeFrame[9];
      pixmobBuildColorFrame(0, 0, 0, 1, 7, 1, 0, currentGroup, wakeFrame);
      for (int i = 0; i < 3; i++) pixmobSendRaw9(wakeFrame, i < 2);
      lastIdleAwakeMs = millis();
    }
    return;
  }

  // 动态 Wi-Fi 配网: wifi <ssid> [password]
  if (strncmp(cmd, "wifi ", 5) == 0 || strncmp(cmd, "wifi\t", 5) == 0) {
    char *cur = cmd + 5;
    char *ssidTok = nextToken(cur);
    char *passTok = nextToken(cur);
    if (!ssidTok || ssidTok[0] == '\0') {
      Serial.println("[用法] wifi <热点名称> <密码>  (清空配置可用 wifi CLEAR)");
      return;
    }
    if (strcmp(ssidTok, "CLEAR") == 0) {
      saveWifiConfig("", "");
    } else {
      saveWifiConfig(ssidTok, passTok ? passTok : "");
    }
    printNetStatus();
    return;
  }

  // 动态巴法云与密钥配置: bemfa <uid> <topic> [secret]
  if (strncmp(cmd, "bemfa ", 6) == 0 || strncmp(cmd, "bemfa\t", 6) == 0) {
    char *cur = cmd + 6;
    char *uidTok = nextToken(cur);
    char *topicTok = nextToken(cur);
    char *secTok = nextToken(cur);
    if (!uidTok || !topicTok) {
      Serial.println("[用法] bemfa <私钥UID> <主题名> [HMAC密钥|-]");
      return;
    }
    const char *secToSave = nullptr;
    if (secTok != nullptr) {
      secToSave = (strcmp(secTok, "-") == 0 || strcmp(secTok, "CLEAR") == 0) ? "" : secTok;
    }
    saveBemfaConfig(uidTok, topicTok, secToSave);
    printNetStatus();
    return;
  }

  // 公网无线屏蔽开关: publock 0|1
  if (strcmp(cmd, "publock") == 0 || strncmp(cmd, "publock ", 8) == 0) {
    if (strlen(cmd) > 8) {
      int v = atoi(cmd + 8);
      setPubLockState(v != 0, "串口开关");
    } else {
      setPubLockState(!cfgPubLock, "串口切换");
    }
    return;
  }

  // 查询网络与安全状态
  if (strcasecmp(cmd, "netstatus") == 0) {
    printNetStatus();
    return;
  }

  // #RRGGBB 快速设色
  if (cmd[0] == '#' && len == 7) {
    uint8_t r, g, b;
    if (parseHexColor6(cmd, r, g, b)) {
      demoRunning = false;
      setTargetColor(r, g, b);
      return;
    }
  }

  if (strcmp(cmd, "h") == 0 || strcmp(cmd, "?") == 0) {
    printHelp();
  } else if (strcmp(cmd, "w") == 0 || strcmp(cmd, "wake") == 0) {
    runWakeSequence(35, true);
  } else if (strcmp(cmd, "w0") == 0) {
    runWakeSequence(35, false);
  } else if (cmd[0] == 'w' && isdigit((unsigned char)cmd[1])) {
    int sec = constrain(atoi(cmd + 1), 5, 120);
    runWakeSequence((uint16_t)sec, true);
  } else if (strcmp(cmd, "r") == 0) {
    demoRunning = false; setTargetColor(255, 0, 0);
  } else if (strcmp(cmd, "g") == 0) {
    demoRunning = false; setTargetColor(0, 255, 0);
  } else if (strcmp(cmd, "b") == 0) {
    demoRunning = false; setTargetColor(0, 0, 255);
  } else if (strcmp(cmd, "y") == 0) {
    demoRunning = false; setTargetColor(255, 220, 0);
  } else if (strcmp(cmd, "p") == 0) {
    demoRunning = false; setTargetColor(180, 0, 255);
  } else if (strcmp(cmd, "c") == 0) {
    demoRunning = false; setTargetColor(0, 255, 255);
  } else if (strcmp(cmd, "W") == 0) {
    demoRunning = false; setTargetColor(255, 255, 255);
  } else if (strcmp(cmd, "o") == 0 || strcmp(cmd, "off") == 0) {
    wirelessFxActive = false;
    demoRunning = false;
    setTargetColor(0, 0, 0);
  } else if (strcmp(cmd, "sleep") == 0) {
    wirelessFxActive = false;
    demoRunning = false;
    keepAliveOn = false;
    idleKeepAwake = false;
    pendingOffBurst = 5;
    Serial.println("[省电] 已停止所有保活帧，手环约 15 秒后将自动进入休眠省电模式。");
  } else if (strcmp(cmd, "demo") == 0) {
    demoRunning = !demoRunning;
    Serial.printf("[DEMO] 彩虹演示: %s\n", demoRunning ? "开启" : "关闭");
    if (!demoRunning) setTargetColor(0, 0, 0);
  } else if (strcmp(cmd, "scan") == 0) {
    runFreqScan();
  } else if (strcmp(cmd, "diag") == 0) {
    printDiagnostics();
  } else if (strncmp(cmd, "f ", 2) == 0) {
    float f = atof(cmd + 2);
    if (f >= 300.0f && f <= 928.0f) {
      ccSetFrequencyMHz(f);
    } else {
      Serial.println("[错误] 频点超出 CC1101 范围 (300~928 MHz)");
    }
  } else if (strncmp(cmd, "grp ", 4) == 0) {
    int g = atoi(cmd + 4);
    if (g >= 0 && g <= 31) {
      currentGroup = (uint8_t)g;
      Serial.printf("[GROUP] 当前目标组: %u\n", currentGroup);
    }
  } else if (strcmp(cmd, "PING") == 0) {
    Serial.printf("PONG PIXMOB_922 %.4f READY=%d RMT=%d FLASH=1\n",
                  currentFreqMHz, radioReady ? 1 : 0, rmtReady ? 1 : 0);
    printNetStatus();
  } else {
    Serial.printf("[未知指令] '%s' (输入 h 查看帮助)\n", cmd);
  }
}

static void pollBootKillSwitch(uint32_t now) {
  bool level = (digitalRead(PIN_BOOT) == HIGH);
  if (level != lastBootLevel) {
    lastBootLevel = level;
    bootChangeMs = now;
    if (level == HIGH) {
      bootHandled = false;
    }
  } else if (level == LOW && !bootHandled && (now - bootChangeMs >= 45)) {
    bootHandled = true;
    setPubLockState(!cfgPubLock, "BOOT键断闸");
  }
}

// ======================== Arduino 主入口 (Core 1) ========================

void setup() {
  Serial.begin(115200);
  pinMode(PIN_BOOT, INPUT_PULLUP);
  delay(400);
  Serial.println("\n=== PixMob Wave2 Gen3 (922.36 MHz / 512us) ESP32 有线+巴法云无线双核固件 ===");

  if (selfTestVectors()) {
    Serial.println("[自检] 6b/8b 编码与 CRC-12 向量验证: PASS");
  } else {
    Serial.println("[自检] 协议向量验证失败! 请检查代码");
  }

  radioReady = ccInitAsyncOOK(DEFAULT_FREQ_MHZ);
  if (radioReady) {
    if (rmtAttachGdo0()) {
      Serial.println("[RMT] 硬件 RMT 精确脉冲引擎已挂载 GPIO4 (1us 时钟, 抗 Wi-Fi 抖动): PASS");
    }
  }

  loadNetConfig();
  wirelessQueue = xQueueCreate(1, sizeof(WirelessCmd));
  xTaskCreatePinnedToCore(
      netTaskMain,
      "PixMobNetCore0",
      8192,
      nullptr,
      1,
      nullptr,
      0  // 锁定在 Core 0，绝不与 Core 1 的 CC1101 SPI 操作争抢
  );

  printHelp();
  printNetStatus();
}

void loop() {
  // 1. 处理 USB 串口指令
  while (Serial.available() > 0) {
    char ch = (char)Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (serialPos > 0) {
        serialLine[serialPos] = '\0';
        handleCommand(serialLine);
        serialPos = 0;
      }
    } else if (serialPos < sizeof(serialLine) - 1) {
      serialLine[serialPos++] = ch;
    }
  }

  uint32_t now = millis();

  // 2. 检测板载 BOOT 键一键物理屏蔽/恢复公网无线控制
  pollBootKillSwitch(now);

  // 3. 接收来自 Core 0 验签通过的无线指令
  if (wirelessQueue != nullptr) {
    WirelessCmd incoming;
    if (xQueueReceive(wirelessQueue, &incoming, 0) == pdTRUE) {
      if (!cfgPubLock) {
        startWirelessFx(incoming);
      }
    }
  }

  // 4. 本地彩虹演示步进 (中优先级)
  if (demoRunning && (now - lastDemoStepMs >= 80)) {
    lastDemoStepMs = now;
    demoHue = (demoHue + 6) % 360;
    uint8_t r, g, b;
    hsvToRgb(demoHue, r, g, b);
    setTargetColor(r, g, b, 0, 7, 2, true);
  }

  if (!radioReady) {
    return;
  }

  // 5. 三层优先级仲裁发射:
  //    [最高优先级] 无线 AI 特效 / 灯光秀序列 (自动压制有线流，演完自动恢复)
  if (wirelessFxActive) {
    tickWirelessFx(now);
    return;
  }

  if (now - lastFrameMs < MIN_FRAME_INTERVAL_MS) {
    return;
  }

  //    [中优先级] 关灯连发脉冲
  if (pendingOffBurst > 0) {
    pixmobSendColor(0, 0, 0, 0, 0, 0, 0, currentGroup, pendingOffBurst > 1);
    pendingOffBurst--;
    if (pendingOffBurst == 0) {
      ccEnterIdle();
      lastIdleAwakeMs = millis();
    }
    return;
  }

  //    [中优先级] 有线 USB 实时音乐流 / 手动常亮
  if (keepAliveOn) {
    if (dirtyColor || (now - lastFrameMs >= KEEP_ALIVE_MS)) {
      pixmobSendColor(curR, curG, curB, curAttack, curHold, curRelease, curRand, currentGroup, true);
      dirtyColor = false;
      lastIdleAwakeMs = millis();
    }
  } else if (idleKeepAwake && (now - lastIdleAwakeMs >= IDLE_KEEP_AWAKE_MS)) {
    //  [低优先级] 空闲每 2 秒发 3 帧黑帧防睡死 (不发光，防止下次切色又要等 35 秒)
    uint8_t wakeFrame[9];
    pixmobBuildColorFrame(0, 0, 0, 1, 7, 1, 0, currentGroup, wakeFrame);
    for (int i = 0; i < 3; i++) {
      pixmobSendRaw9(wakeFrame, i < 2);
    }
    lastIdleAwakeMs = millis();
  } else if (txActive && (now - lastFrameMs >= 200)) {
    ccEnterIdle();
  }
}
