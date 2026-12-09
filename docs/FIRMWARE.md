# Stock firmware reference: MicroInv_Model2 v1.7 (ESP32-C3 comms module)

This document describes how the manufacturer's firmware on the inverter's Wi-Fi/BLE comms module works. It covers the image, the hardware it drives, both UART protocols, the factory data, the cloud MQTT interface and the two firmware-update paths (MQTT and BLE). It was produced by static analysis of a 1,238,544-byte application image (strings, image structure and RISC-V disassembly). Details were then confirmed on a running unit (a `VN4T16EU`, 4 × 400 W) by replacing the firmware with ESPHome.

Confidence markers used below:

- **[confirmed]**: observed working on real hardware.
- **[disassembly]**: read directly from the code; not yet exercised on hardware.
- **[inferred]**: a reasonable reading of the code that hasn't been proven.

---

## 1. Image

| Item | Value |
|---|---|
| Chip | ESP32-C3 (RISC-V), chip ID 5, minimum revision v0.3 |
| Project / version | `MicroInv_Model2` / `v1.7-dirty` (built from a modified tree) |
| Build time | Aug 8 2024 15:14:23 |
| ESP-IDF | `v5.2-dev-350-g56123c52aa-dirty` |
| Flash settings in the header | DIO, 80 MHz, 4 MB |
| Signature | **None**: no Secure Boot v2 signature block is appended |
| Version reported to the cloud | `netFirmVer` is hard-coded as `1.7` |
| Bootloader on the device [confirmed] | ESP-IDF `v5.2-dev-350-g56123c52aa-dirty`, the same build tree as the app. ESPHome reports it as "Legacy": it predates the bootloader description block added in ESP-IDF 5.3 |

The image is an application image only, not a full flash dump. It contains neither the bootloader nor the partition table.

**Bootloader compatibility [confirmed].** The device's bootloader has booted both the stock app and an ESPHome image built with ESP-IDF 5.5.6. So:

- It accepts newer ESP-IDF 5.x apps.
- It treats an app's maximum eFuse block revision of 0.0 (as in the stock app header) as "no limit". The ESPHome image declared 0.0–1.99 and also booted.

`tools/make_test_flash.py` substitutes a prebuilt ESP-IDF 5.1 bootloader, which applies the same boot checks but is not a byte-for-byte copy of this one.

## 2. Flash layout [confirmed]

This table was read from a running unit:

| Label | Offset | Size | Purpose |
|---|---|---|---|
| `nvs` | 0x9000 | 16 KB | NVS: Wi-Fi settings (`USR_CONFIG`) and the energy record (`RECORD_SPACE`) |
| `otadata` | 0xD000 | 8 KB | Selects which OTA slot boots |
| `phy_init` | 0xF000 | 4 KB | RF calibration |
| `ota_0` | 0x10000 | 1536 KB | App slot A |
| `ota_1` | 0x190000 | 1536 KB | App slot B |
| `app_cd` | 0x310000 | 64 KB | Custom type 0x40/0x00: staging area for the inverter MCU's firmware ("APP") |
| `app_cd2` | 0x320000 | 64 KB | Custom type 0x40/0x01: staging area for a second MCU image ("APP2") |
| `fact_if` | 0x3FE000 | 8 KB | Custom type 0x41/0x00: **factory data (`ptFact`)**. Primary copy at +0, backup (`ptFactBK`) at +0x1000 |

The firmware finds the custom partitions by type and subtype, not by label. Its lookup table has three entries: (0x40,0), (0x40,1) and (0x41,0).

## 3. What the ESP32-C3 does

The ESP32-C3 takes no measurements itself. It is a bridge between the inverter's control MCU (over UART) and the cloud (over Wi-Fi and BLE). The only GPIO calls in the firmware are inside UART pin setup.

| # | Function | Peripheral | Details | Source module |
|---|---|---|---|---|
| 1 | Boot, clocks, watchdogs | RTC, timer WDT, task WDT | Standard ESP-IDF startup | IDF |
| 2 | Flash | Internal SPI flash, 4 MB DIO | Partition table, app mapping, custom partitions | `spi_flash`, "CUST PARTI" |
| 3 | Settings | NVS | `USR_CONFIG/user_config` (Wi-Fi). Erased by `FACTRST` | `main/system/user_config.c` |
| 4 | Energy record | NVS | `RECORD_SPACE/record_key`: lifetime kWh, restored at boot | "APRCD" |
| 5 | 1-second tick | `esp_timer` | `apptime_timer` drives polling and the run-time counter | `main/app/app.c` |
| 6 | **Inverter MCU link** | **UART1** (GPIO6/7) | Telemetry polling, control commands | `app_conn`, `uart_event_task` |
| 7 | Inverter MCU firmware update | UART1 | XMODEM/YMODEM-style transfer ("MCU OTA") | `app_conn` |
| 8 | Factory/provisioning port | **UART0** (GPIO20/21) | Binary command protocol (§6) | `bsp_uart_fact_task` |
| 9 | Debug console | USB-Serial/JTAG + UART0 | ESP-IDF logs | IDF VFS |
| 10 | GPIO | GPIO matrix | UART pins only. RX pins are configured as light-sleep wake sources | `uart_set_pin` |
| 11 | Sleep | RTC / modem sleep | Wi-Fi and BLE run together; UART RX wakes the chip | IDF |
| 12 | Crypto | AES, RSA/bignum, RNG | TLS for MQTTS | mbedTLS |
| 13 | Bluetooth LE | NimBLE (peripheral and central) | Setup service `EW_MiroInv` (0xFFF0), **YMODEM firmware loader** (§12.2), debug-bridge scan | `main/ble/*`, `load_bin_task` |
| 14 | Wi-Fi | Station only | DHCP, DNS | `main/wifi/wifi.c` |
| 15 | MQTT | esp-mqtt over TLS | Starts once the product ID has loaded from `ptFact` ("get product id ok, init MQTT!") | `main/app/app_net.c` |

No SPI-master, I²C, ADC, PWM/LEDC, RMT or PCNT drivers are linked.

## 4. Attack surface summary

| Interface | Exposure |
|---|---|
| Network listeners | **None**: no HTTP server, telnet or console. All traffic is outbound |
| MQTT | Outbound to `mqtts://inverter-mqtt-en.easycharging-tech.com:8883`. **No CA certificate is configured** (see §8.1) |
| OTA | URL pushed over MQTT. **Plain HTTP only**, no signature. For the ESP32's own image (type 1) **the MD5 isn't checked either**; only the image's self-contained checksum/SHA-256 is validated |
| BLE | Setup service with "Set URI"/"Set ACC" commands, and a **YMODEM firmware loader that needs no pairing or authentication**: anyone in radio range can replace the firmware (§12.2) |
| BLE debug bridge | The device scans for a peer named `EW-DBGerRx`, connects to it, and relays UART1 to it |
| UART0 | Factory protocol can read and write broker, credentials and Wi-Fi with no authentication |
| Default credentials | Built in and shared across units, but used only when `ptFact` is blank or corrupt (§7) |

---

## 5. UART configuration [disassembly, UART1 confirmed]

| | **UART0: factory port** | **UART1: inverter MCU link** |
|---|---|---|
| Pins | TX = GPIO21, RX = GPIO20 | TX = GPIO6, RX = GPIO7 |
| Settings | 115200 baud, 8 data bits, no parity, 1 stop bit, no flow control | 115200 baud, 8 data bits, no parity, 1 stop bit, no flow control |
| Driver | 256 B RX buffer, no TX buffer, no event queue | 256 B RX and TX buffers, 10-entry event queue, RX timeout of 2 symbols |
| Light-sleep wake | Yes: RX pulled up, threshold of 4 edges | Yes: same setup |
| Task | `bsp_uart_fact_task`: reads 128-byte chunks | `uart_event_task`: 2 KB stack, priority 8 |

## 6. UART0: factory protocol [disassembly]

Frame: `A0 · cmd · len · data[len] · cks`. The checksum is `cks = ~XOR(all preceding bytes, including the A0)`. Setting bit 7 of `cmd` turns the command into a read. Replies have the form `A0 · cmd|0x80 · len · data · cks`.

| Command | Write / read | Field | Notes |
|---|---|---|---|
| `00` | read `A0 80 00 DF` | Enter factory mode | **Must be sent first**; every other command is ignored until then |
| `01` | `01` / `81` | Model / serial (≤19 bytes) | `ptFact + 0x00` |
| `02` | `02` / `82` | **MQTT broker URI** (variable length) | `ptFact + 0x26` |
| `03` | `03` / `83` | **MQTT username + password** (two strings, ≤32 bytes each) | `ptFact + 0xA6`, `+0xC7` |
| `04` | `04` / `84` | Device ID (≤17 bytes) | `ptFact + 0x14` |
| `05` | `05` / `85` | Wi-Fi SSID + password (≤31 / ≤63 bytes) | Saved to NVS; connects immediately |

The image loader (`[DOWNLOAD:START]`, `load_bin_task`) is **not** reached from UART0: its only caller is the BLE write handler (§12.2).

## 7. Factory data (`ptFact`) [disassembly, confirmed on a unit]

The data lives in partition type 0x41, subtype 0x00 (labelled `fact_if`). The primary copy is at offset 0 and the backup at offset 0x1000. Each copy is **0xEA bytes**.

| Offset | Size | Field |
|---|---|---|
| 0x00 | 20 | Model / product key, e.g. `VN4T16EU-xxxxxxx` |
| 0x14 | 18 | Device ID (default built from the BT MAC address) |
| 0x26 | 128 | MQTT URI, e.g. `mqtts://inverter-mqtt-en.easycharging-tech.com:8883` |
| 0xA6 | 33 | MQTT username |
| 0xC7 | 33 | MQTT password |
| 0xE8 | 2 | Checksum, u16 LE = `-(sum of bytes 0x00..0xE7) & 0xFFFF` |

At boot, the firmware reads the primary copy and then the backup. If neither checksum is valid, it logs `ptFact Reset!` and writes **defaults**:

- Model `VN2T10EU-C621201`.
- Device ID derived from the BT MAC address.
- The vendor URI above.
- A hard-coded username.
- A password derived as `hex(MD5("<secret A>#<secret B>#"))`, built from two hard-coded hex strings.

Those default values are identical in every unit with this firmware, so they are **not reproduced here**. A unit seen in the field had **per-device** values in `ptFact` (a different model string and username), so the defaults are only a fallback.

The MQTT client ID is `<model>/<deviceId>`. Topics are `/<model>/<deviceId>/<suffix>`.

## 8. Cloud MQTT

### 8.1 Connection [disassembly, confirmed]

| Setting | Value |
|---|---|
| URI, username, password | From `ptFact` |
| Client ID | `<model>/<deviceId>` |
| Keepalive | 60 s |
| Last will | `will/post` with payload `offline` |
| TLS | `mqtts`, but **no CA certificate, bundle or global store is configured**. The esp-tls "no server verification option" error string is absent from the build, so the firmware was most likely built with `CONFIG_ESP_TLS_SKIP_SERVER_CERT_VERIFY`, and **any server certificate is accepted**. This matches the behaviour seen in ha-eway-solar [inferred → confirmed by DNS redirection] |

### 8.2 Topics [disassembly]

| Direction | Suffix | Purpose |
|---|---|---|
| Subscribe | `info/get` | Request an `info/post` |
| Subscribe | `ota/get` | Firmware update (§9) |
| Subscribe | `function/get` | Commands: `inverter-lock`, `vn-restart`, … |
| Subscribe | `reset/get` | `inverter-reset`: resets the ESP's energy counters [inferred] and replies on `reset/post` |
| Subscribe | `property/get` | Properties: `vn-power`, `vn-replace` |
| Publish | `data/post` | Telemetry |
| Publish | `info/post` | Versions, lock state, Wi-Fi |
| Publish | `function/post`, `reset/post`, `property/post` | Command replies (`{"id":…,"value":…,"remark":…}`) |
| Publish | `ota/post`, `ota/progress` | OTA status |
| Publish | `will/post` | LWT (`offline`) |

There is no `ct/get` string in v1.7. It may exist in other versions.

### 8.3 `data/post` [disassembly, confirmed]

This is a JSON **array**, one object per channel. Floats are written raw with the decimals shown:

```json
[{"sort":1,"inputVoltage":35.2,"InputCurrent":8.87,"gridVoltage":230.5,"gridFreq":50.0,
  "genPower":312.4,"genPowerToDay":1234,"genPowerTotal":123.456,"temperature":41.3,
  "errCode":0,"duration":3600}, ...]
```

| Key | Source | Format |
|---|---|---|
| `sort` | Channel index 1..n | integer |
| `inputVoltage` | PV volts (MCU ÷10) | `%.1f` |
| `InputCurrent` | PV amps (MCU ÷100). The capital "I" is in the firmware | `%.2f` |
| `gridVoltage`, `gridFreq` | Shared values (÷10) | `%.1f` |
| `genPower` | W (÷10) | `%.1f` |
| `genPowerToDay` | **ESP-accumulated** Wh today (§10) | integer |
| `genPowerTotal` | **ESP-accumulated** lifetime kWh (§10) | `%.3f` |
| `temperature` | °C, signed (÷10) | `%.1f` |
| `errCode` | Derived from the warning/error bytes (§11.5) | integer |
| `duration` | Run-time seconds (1 s tick, persisted). Only channel 0's value is meaningful; later channels read past the array (a vendor bug) | integer |

### 8.4 `info/post` [disassembly]

```json
{"netFirmVer":1.7,"appFirmVer":1.7,"wifiSsid":"...","wifiIsNormal":0,"isLock":1,
 "board":[{"name":"net","chip":"ESP32C3","hdVer":2.0},
          {"name":"app","chip":"WL3210C8L7","hdVer":2.0}]}
```

`isLock` is `1` when the inverter is **grid-connected** (info byte 2 = 0): despite its name, the vendor's "lock" means connected [confirmed on hardware]. `appFirmVer` and the app board's `hdVer` are the MCU's software and hardware bytes ÷10. `wifiIsNormal` is always 0.

### 8.5 Commands [disassembly]

Payload: `{"id":"<name>","value":<number or string>}`.

| Topic | `id` | Action | UART1 frame sent |
|---|---|---|---|
| `function/get` | `inverter-lock` | value≠0 **connects** the output to the grid (app "grid-connected switch" on); 0 disconnects it | `04 03 01 00 00` / `04 03 01 01 00` |
| `function/get` | `vn-restart` | Restart the inverter MCU | `04 03 03 01 00` |
| `property/get` | `vn-power` | Power limit; the value is passed through unscaled (assumed W) | `2A 03 81 <u16 LE>` |
| `property/get` | `vn-replace` | Re-pair or replace an inverter | `2A 03 FE 02 02` |
| `reset/get` | `inverter-reset` | Reset the ESP's energy counters [inferred] | (no UART) |

## 9. OTA via MQTT [disassembly, confirmed]

Topic `ota/get`, payload:

```json
{"type":1,"ver":9.9,"url":"http://host/file.bin","md5":"<32 hex>"}
```

| `type` | Name | Target | MD5 checked? |
|---|---|---|---|
| **1** | **NET** | **The ESP32-C3 itself**: written with `esp_ota_*` to the next OTA slot | **No** |
| 2 | APP | Inverter MCU image, written to `app_cd` and then sent over UART1 | Yes, after writing |
| 3 | APP2 | Second MCU image, written to `app_cd2` | Yes, after writing |

The NET path is the ESP-IDF "native OTA" example flow:

- The URL **must start with `http`**. `https://` is rejected (`URI ERROR!`).
- The server must send `Content-Length`; the download is aborted if the received length differs.
- The new image's app descriptor is read and compared **only** against the version of an image that previously failed to boot. There is no project-name or version-ordering check.
- The image is written to the spare slot **as it downloads** (sequential writes); all checks happen after writing.
- `esp_ota_end()` validates the image: magic byte, chip ID, chip revision, segment checksum and appended SHA-256. These detect a corrupt or truncated file but say nothing about who built it.
- If `esp_ota_end()` succeeds, the boot partition is switched **immediately** and the device restarts.
- **The `md5` field is not checked for type 1.** It is parsed from hex into a buffer, but the only comparison against that buffer is in the type 2/3 path. There, the data is read back from `app_cd`/`app_cd2`, hashed and compared (`md5 check fail` on mismatch). This was also observed on an earlier firmware version, where an update with an incorrect MD5 was accepted; it hasn't been tested on v1.7.
- `ver` is parsed (×10) but not used to gate the update.
- A failed validation leaves the device on its current firmware; the boot partition is only switched after `esp_ota_end()` passes.

Only the spare app slot is written. The partition table, `ptFact`, `app_cd*` and NVS are untouched. **This is how ESPHome was installed with no serial access.** See [FLASH.md](FLASH.md).

## 10. Energy accounting [disassembly]

- The MCU reports a per-channel **u32 Wh counter that restarts when the MCU wakes up** (each morning).
- The ESP adds each increase (`counter - previous`, or `counter` if the counter dropped) to `genPowerToDay` (Wh) and to `genPowerTotal[i] += delta / 1000.0` (kWh).
- The lifetime totals and the run-time counter are persisted in NVS `RECORD_SPACE/record_key`, a 24-byte blob:

| Offset | Type | Field |
|---|---|---|
| 0x00 | float[4] | Lifetime kWh per channel |
| 0x10 | u32 | Run time in seconds (1 s tick) |
| 0x14 | u16 | Magic `0x5A10` |

## 11. UART1: inverter MCU protocol

### 11.1 Framing [disassembly, confirmed]

```
FA | cmd | len | data[len] | cks | FB
cks = ~(cmd ^ len ^ data...)                 (8-bit)
escape: inside the frame, FA/FB/FC are sent as FC, (byte & 0x0F); the receiver restores them with |0xF0
```

Multi-byte values are little-endian. The ESP polls; the MCU replies with the same `cmd`.

### 11.2 Commands

| Cmd | Direction | Request data | Reply / meaning | Stock trigger | Example frame | |
|---|---|---|---|---|---|---|
| `01` | ESP→MCU | `00` | 6 bytes: proto, rated W/100, **disconnected flag** (0 = grid-connected), chip code, hw×10, sw×10 | Boot and wake, up to 30 retries | `FA 01 01 00 FF FB` | confirmed |
| `03` | ESP→MCU | `01` on / `00` off | Echo; enters or leaves debug mode | BLE debugger connects or disconnects | `FA 03 01 01 FC 0C FB` | disassembly |
| `04`/`01` | ESP→MCU | `01 · u16` | Echo. **Grid connection**: 0 = grid-connected (exporting), 1 = output disconnected | `inverter-lock` | `FA 04 03 01 00 00 F9 FB` (connect) / `FA 04 03 01 01 00 F8 FB` (disconnect) | confirmed |
| `04`/`03` | ESP→MCU | `03 · 01 00` | Echo. **Restart the MCU** | `vn-restart` | `FA 04 03 03 01 00 FC 0A FB` | disassembly |
| `10` | ESP→MCU | (none) | **Telemetry** (§11.3) | Every ~10 s unless the MCU is asleep | `FA 10 00 EF FB` | confirmed |
| `20` | both | raw | Debug pass-through to the BLE debugger | Debug mode | | disassembly |
| `2A` | ESP→MCU | `sel · u16` | **Power limit**. sel `0x81` = set (bit 7 = write flag) | `vn-power` | `FA 2A 03 81 58 02 0D FB` (600) | disassembly |
| `2A` special | ESP→MCU | `FE 02 02` / `FF 01 01` | Replace or re-pair | `vn-replace` | | disassembly |
| `2B` | ESP→MCU | `00` read / `01 · v` write | `set · v`: factory-mode flag sync ("Fact Md Wr OK") | BLE cmd 0x12, MQTT task | | disassembly |
| `80` | **MCU→ESP** | `flags · v` | Sleep (`81 01`) or wake (`81 xx`). **The ESP must echo the frame back as an ack**; on sleep it stops polling | MCU at dusk and dawn | `FA 80 02 81 01 FD FB` | disassembly |

The app's **"grid-connected switch"** is `inverter-lock`, which maps to `04`/`01`. Its state is read back from byte 2 of the `01` reply [confirmed on hardware]:

| | Grid-connected | Disconnected |
|---|---|---|
| UART1 `04 01` value | 0 | 1 |
| Info reply byte 2 | 0 | non-zero |
| Cloud `inverter-lock` / `isLock` | 1 | 0 |

### 11.3 Telemetry reply (`10`) [confirmed]

```
gridV u16 (÷10 V) · gridHz u16 (÷10) · N u8 · N × 15-byte channel block
channel: id u8 · power u16 (÷10 W) · pvV u16 (÷10) · pvI u16 (÷100 A) · temp s16 (÷10 °C)
         · energy u32 (Wh since MCU wake) · warn u8 · err u8
```

A `VN4T16EU` reports N = 4.

### 11.4 Chip codes (info byte 3)

| Code | Name |
|---|---|
| 0x00 | N32G030 |
| 0x01, 0x20 | WL3210C8L7 |
| 0x02 | N32G455 |
| 0x10 | ESP32S3 |
| 0x11 | ESP32C3 |
| 0x12 | ESB32Mini-H-1 |
| 0x13 | ESP32C2 |

The unit seen in the field reported: WL3210C8L7, protocol v11, 1600 W, hw 2.0, sw 1.7.

### 11.5 `errCode`

`err` ≠ 0 → `err ≤ 0x7F ? err : err − 0x76`
otherwise `warn` ≠ 0 → `warn ≤ 0x7F ? warn + 100 : warn − 0x12`
otherwise 0.

### 11.6 Receive modes

The UART1 receive handler has three modes:

- **2**: normal binary protocol.
- **1**: MCU firmware-transfer replies (`C`/ACK/`[BOOT:OK]`/`[ERR:`).
- **0**: debug. Text replies starting `\nRSP#` are forwarded to the BLE debugger.

## 12. BLE [disassembly]

- **Advertised name:** `EW_MiroInv`, with a device-information service and a custom service.
- **Commands seen in the handler:**
  - `ES_CMD` (Wi-Fi setup), `SCAN=1/0`, `FACTRST`.
  - `Set URI:%s` and `Set ACC:%s, %s` (broker and credentials).
  - `Start Conn`, `Clear`.
  - A binary frame protocol (`A0 … `) whose command 0x12 drives UART1 cmd `2B`.
- **Debug bridge:** the device scans as a BLE *central* for a peer named `EW-DBGerRx`. If it finds one, it connects, sends UART1 `03 01`, and relays the MCU's text replies to it. Anything that advertises that name nearby gets a raw line to the inverter MCU.

### 12.1 GATT layout [disassembly]

| Service / characteristic | UUID | Properties | Use |
|---|---|---|---|
| Device information | 0x180A | | Manufacturer name etc. (`ble_dis.c`) |
| EW service | **0xFFF0** | | `ble_ew_svc.c` |
| Notify | **0xFFF1** | notify | All replies from the device. Only sent once the client has enabled notifications |
| Write | **0xFFF2** | write without response | All commands and data to the device |

No characteristic sets an encryption, authentication or authorisation flag, so no pairing is needed. The write handler reads the first mbuf of a write only, so keep each write within one mbuf (≤ ~180 bytes is safe).

Every write to 0xFFF2 goes to a dispatcher (`0x4200f4f6`) that offers it, in this order, to:

1. the firmware loader (§12.2);
2. the `ES…` binary command handler;
3. the app protocol handler (Wi-Fi setup, Set URI/ACC, …).

The exact frames of 2 and 3 were not fully decoded.

### 12.2 BLE firmware update (YMODEM) [disassembly, confirmed]

| Step | Client → device (0xFFF2) | Device → client (0xFFF1) |
|---|---|---|
| Enter loader | ASCII `[DOWNLOAD:START]` (16 bytes), or the binary form `F2 42 54 01 12 34 31 F5` | `[+OK]` (or `F0 00 01 01 00 F5`), then `[BOOTMODE]`. Logs "OTA Mode" and starts `load_bin_task` |
| Receiver ready | | `C` (0x43) about every 1.5 s while idle. The task stops after ~5 s with nothing received ("Tout,Stop") |
| Header block | `SOH 00 FF` + 128 bytes: `<name>\0<size-in-ASCII> ` padded with 0 + CRC | ACK `06` (NAK `15` on error). Name must be **`NET`** (the ESP32 itself), `APP` or `APP2` (the inverter MCUs; staged in `app_cd`/`app_cd2`), otherwise "Error file name!!" |
| Data blocks | `STX seq ~seq` + 1024 bytes + CRC (or `SOH` + 128 bytes) | ACK, or NAK on a bad complement, CRC ("CRC") or sequence ("Repeat"/"Index") error |
| End of file | `EOT` (one byte) | ACK. The block counter is reset to 0 |
| End of batch | Empty header block: `SOH 00 FF` + 128 zero bytes + CRC | "file done!". For `NET`: `esp_ota_end()` → `esp_ota_set_boot_partition()` → restart |

Details that matter for an implementation:

- **CRC** is computed with the ROM `crc16_be` routine started from 0xFFFF and inverted, which is CRC-16/XMODEM (polynomial 0x1021, initial value 0). It's sent **big-endian** after the data.
- **Fragmentation.** A block may be split across several writes; the device appends until it holds block length + 5 bytes. **A write of exactly one byte is treated as a control byte** (`EOT` = 0x04, `CAN` = 0x18), so a fragment must never be one byte long.
- **Sequence numbers.** The firmware keeps a 16-bit block count but compares only its low byte with `seq`, so `seq` wraps 255 → 0 normally.
- **Cancel.** `CAN` (0x18) aborts. The "CA" log line belongs to this byte and is **not** a certificate upload.
- **Checks.** Each block's CRC, the declared size, and `esp_ota_end()`'s image validation (magic byte, chip ID, revision, checksum, SHA-256). There's **no signature and no MD5**.
- **Write target.** For `NET`, only the spare app slot is written; `ptFact`, NVS and the partition table are untouched, as with the MQTT path.

`tools/ble_ota.py` implements this with `bleak` and has installed ESPHome successfully on hardware running stock v1.7. `tools/make_test_flash.py` builds a stock-like test image for a dev board so the path can be rehearsed safely.

### 12.3 When the loader is reachable [disassembly]

| Condition | Behaviour |
|---|---|
| Boot | BLE is started unconditionally during app init, whether or not Wi-Fi is configured. Advertising begins immediately |
| Advertising | Connectable, general-discoverable, 400 ms interval (`0x280` × 0.625 ms), duration **forever** (`BLE_HS_FOREVER`). Name `EW_MiroInv` |
| After a disconnect / advertising end | Advertising is restarted by the GAP event handler |
| While a client is connected | Not advertising: one peripheral connection at a time. A phone with the Easy PV app open (or a stale connection) hides the device |
| Debug-central mode | If the device has connected to an `EW-DBGerRx` peer, it drops the peripheral link and sets "SLAVE is disabled", so it stops advertising until it is restarted |
| Scan mode (`SCAN=1`) | Scanning is off by default and can be enabled from the app. Advertising is stopped while it scans |
| Loader session | Starts on `[DOWNLOAD:START]`. The loader task exits after ~5 s without data, after which `[DOWNLOAD:START]` must be sent again |
| Inverter MCU asleep | When the MCU signals sleep (no PV), the ESP32 changes its clock/power configuration (not fully decoded). Whether BLE keeps advertising then wasn't determined, and the comms module may lose power entirely with no PV. Do updates in daylight |

There is no button, timer, pairing or "setup window" gating the loader. A stock v1.7 unit that is powered and not already connected to a phone accepts it.

## 13. Findings worth reporting to the vendor

1. MQTT TLS doesn't verify the server, so a DNS redirect fully impersonates the cloud.
2. OTA over plain HTTP with no signature, and for the ESP32's own image not even the supplied MD5 is checked: whoever controls the broker and HTTP server can replace the firmware (demonstrated: this is how ESPHome was installed).
3. Fallback credentials are compiled in and shared by every unit.
4. **BLE firmware update with no pairing or authentication**: anyone within radio range can install arbitrary firmware (§12.2).
5. Unauthenticated factory protocol on UART0 and an unauthenticated BLE debug bridge (`EW-DBGerRx`).
6. No Secure Boot signature on the image.
