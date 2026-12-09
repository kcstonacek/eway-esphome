# Installing ESPHome on the inverter's comms module, over the air

This guide replaces the stock firmware on the inverter's ESP32-C3 with ESPHome, without opening the case or touching a serial port. The stock firmware (v1.7) has two built-in update paths, and either one works:

| | **Method A: Bluetooth (recommended)** | **Method B: MQTT redirect** |
|---|---|---|
| How | `tools/ble_ota.py` sends the image to the stock BLE loader ([FIRMWARE.md §12.2](FIRMWARE.md#122-ble-firmware-update-ymodem-disassembly-confirmed)) | Fake the vendor broker and send the stock `ota/get` command ([FIRMWARE.md §9](FIRMWARE.md#9-ota-via-mqtt-disassembly-confirmed)) |
| Needs | A laptop or Raspberry Pi with Bluetooth, within a few metres of the inverter | Mosquitto with TLS, a local DNS override, an HTTP server |
| Network changes | None | DNS override for the vendor hostname |
| Status | Confirmed working on hardware | Confirmed working on a `VN4T16EU` |

Both paths write only to the spare app slot. The partition table, the factory data (`ptFact`) and the energy record survive.

> **Risk.** If the new image doesn't boot and the stock bootloader has no rollback, the module stays dead until you can reach its UART0 pins. Before flashing your inverter, rehearse with the exact same `.ota.bin` on a cheap ESP32-C3 dev board. `tools/make_test_flash.py` builds a stock-like image for one, so you can practise the whole BLE procedure too.

---

## 1. Build the ESPHome image

1. Copy `eway-inverter.yaml` and `microinv_proto.h` into your ESPHome config folder. For the Home Assistant add-on that's `/config/esphome/`. Use Samba, the File editor or Studio Code Server, because the ESPHome dashboard can't create `.h` files.
2. Add these to `secrets.yaml`: `wifi_ssid`, `wifi_password`, `ap_password` and `api_encryption_key` (generate the key with ESPHome's "new device" wizard, or `openssl rand -base64 32`).
3. In the ESPHome dashboard, choose **Install → Manual download → OTA format**. You get `<name>-firmware.ota.bin`, the **app image**.
   - **Never use `firmware.factory.bin`**: it contains a bootloader and partition table at offset 0 and neither stock updater expects it.
4. Check the size:
   - It must fit the device's OTA slot. Units seen so far have **1536 KB** slots (`ota_0` and `ota_1`).
   - If you're unsure about your model, anything ≤ **1,238,544 bytes** (the size of the stock image, which is known to fit) is safe.
   - The full config builds to about 1.07 MB.

You can sanity-check the image with esptool:

```
esptool.py --chip esp32c3 image_info firmware.ota.bin
```

Look for chip ID 5 (ESP32-C3), minimum revision v0.3, a valid checksum and hash, and an app descriptor.

> ESPHome's own build output ("smallest app partition 0x1c0000, 41% free") refers to **ESPHome's** default partition table, not the inverter's. Ignore it for this purpose.

> The `.ota.bin` contains your Wi-Fi password and API key in plain text. Don't share it, and delete it once installed.

---

## 2. Method A: Bluetooth

### 2.1 Get the inverter into a state that accepts the update

The stock firmware starts BLE at every boot and advertises as **`EW_MiroInv`** continuously. There's no button, pairing or time window: a powered stock unit that isn't already busy accepts the loader ([FIRMWARE.md §12.3](FIRMWARE.md#123-when-the-loader-is-reachable-disassembly)). In practice, check these:

| Requirement | How to meet it |
|---|---|
| **It's powered** | Work in daylight while the panels are producing. At night the inverter MCU sleeps, and the comms module may be unpowered. Pick a time with a few hours of sun left so it can't drop out mid-transfer |
| **It's still on stock firmware** | `ble_ota.py --scan` should list `EW_MiroInv`. Nothing listed (in range, in daylight) may mean ESPHome or other firmware is already installed. If it's ESPHome, update through ESPHome instead |
| **No one else is connected** | The unit accepts one BLE connection and **stops advertising while a client is connected**. Close the Easy PV app, turn Bluetooth off on any phone used to set it up, and wait a minute |
| **It isn't stuck in another BLE mode** | If anyone has used the vendor's debug tool (`EW-DBGerRx`) or enabled scanning from the app, the unit may have stopped advertising. Restarting it clears this (see below) |
| **You're in range** | BLE from the comms module is weak and often behind metal. Get within a few metres with line of sight if possible: take a laptop onto the roof or into the roof space, or leave a Raspberry Pi there on a power bank and SSH in. A USB Bluetooth adapter with an external antenna helps. Aim for an RSSI better than about −85 dBm in the scan |
| **It has been restarted recently** (if the above don't help) | A restart clears stale connections and special modes. Options, least to most disruptive: wait for the next morning (the unit restarts after the overnight shutdown if it loses power); switch the inverter's AC isolator off for a minute and back on. Whether that also restarts the comms module depends on how it's powered, which hasn't been confirmed |

### 2.2 Run the update

```bash
pip install bleak
python3 tools/ble_ota.py --scan                 # note the address and RSSI
python3 tools/ble_ota.py --address <addr> <name>-firmware.ota.bin
```

On macOS the address is a UUID, not a MAC address. Leaving out `--address` picks the first `EW_MiroInv` found, which is only safe if you have a single inverter in range.

The script does the following:

1. Checks the image (ESP32-C3, app image).
2. Connects and subscribes to notifications on 0xFFF1.
3. Sends `[DOWNLOAD:START]`. The device answers `[+OK]` and `[BOOTMODE]`.
4. Waits for the loader's `C`, then sends the YMODEM header block (`NET`, size) and the image in 1 KB blocks. Each block is split into BLE writes of ≤ 180 bytes and acknowledged by the device.
5. Sends `EOT` and an empty header block. The device validates the image, switches its boot slot and restarts. The BLE link drops at this point; that's expected.

A ~1 MB image takes a few minutes over BLE. Don't move the laptop away while it runs. If the transfer stalls for more than about 5 s, the device's loader gives up; just run the script again.

The unit then boots ESPHome, joins your Wi-Fi, and appears in Home Assistant.

### 2.3 BLE troubleshooting

| Symptom | Check |
|---|---|
| `EW_MiroInv` not found | Daylight and producing? Phone app closed? In range? Already on ESPHome? See §2.1 |
| Connects, but no `[+OK]` / no `C` | Notifications not enabled (the script does this first), or a different firmware version. Run `--scan` and check that service 0xFFF0 is present |
| Repeated NAKs or timeouts | Weak signal. Move closer, or use a smaller write size with `--chunk 100` |
| Script finished but the unit still shows stock behaviour | The image failed validation (wrong chip, truncated, too large) and the old firmware kept running. Check with `esptool.py image_info` |

---

### 2.4 Changing MQTT and Wi-Fi settings over BLE (optional)

While the stock firmware is still installed, the same script can change the unit's settings over the same unpaired BLE link. It uses the commands the Easy PV app uses. Settings are applied before any image is sent, and can also be changed on their own:

```bash
python3 tools/ble_ota.py --read-settings                       # shows model, device ID, MQTT URI/user/password, Wi-Fi
python3 tools/ble_ota.py --mqtt-uri mqtt://192.168.1.10:1883 --mqtt-user inverter --mqtt-password secret
python3 tools/ble_ota.py --wifi-ssid MyNet --wifi-password 'pa55word'
python3 tools/ble_ota.py --mqtt-uri mqtt://192.168.1.10:1883 <name>-firmware.ota.bin   # settings, then flash
```

| Option | What the stock firmware does | Survives ESPHome? |
|---|---|---|
| `--mqtt-uri` | Writes `ptFact + 0x26`, rewrites both ptFact copies with a new checksum and restarts its MQTT client | **Yes**: ESPHome's vendor-cloud relay reads ptFact |
| `--mqtt-user` + `--mqtt-password` | Same, at `+0xA6` / `+0xC7`. Both are set together, each 1–32 bytes | **Yes** |
| `--wifi-ssid` + `--wifi-password` | Same sequence as the app's setup: SSID, password, connect. The script then polls until the state is "connected" | No: ESPHome uses the Wi-Fi in its YAML |

Notes:
- The URI must start with `mqtt://` or `mqtts://` and be at most 127 bytes. The firmware doesn't check the length, so the script does.
- **Read and save the original values first** (`--read-settings`) if you might want to go back to the vendor cloud. Writing ptFact replaces the factory values; the firmware's built-in defaults are only a fallback.
- Pointing the stock firmware at your own broker this way is an alternative to the DNS redirect in Method B (§3.2).

## 3. Method B: MQTT redirect

### 3.1 Run a broker that pretends to be the vendor cloud

The stock firmware sets no CA certificate, so it accepts any TLS certificate ([FIRMWARE.md §8.1](FIRMWARE.md#81-connection-disassembly-confirmed)). This is the same technique ha-eway-solar already uses.

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout server.key -out server.crt \
  -subj "/CN=inverter-mqtt-en.easycharging-tech.com"
```

Mosquitto config (`tools/mosquitto.conf`):

```conf
per_listener_settings true
listener 8883
certfile /etc/mosquitto/certs/server.crt
keyfile  /etc/mosquitto/certs/server.key
allow_anonymous true          # the inverter sends a username/password; accept anything
listener 1883
allow_anonymous true
log_type all
connection_messages true
```

### 3.2 Redirect DNS and let the inverter connect

1. Add a local DNS override so `inverter-mqtt-en.easycharging-tech.com` resolves to your broker's IP (OPNsense, Pi-hole, AdGuard Home, OpenWRT, …).
2. Power-cycle the inverter, or wait for it to reconnect.
   Alternatively, while BLE is in range, skip the DNS override and set the broker directly with `ble_ota.py --mqtt-uri` (§2.4).
3. In the Mosquitto log, find the connection. The **client ID is `<model>/<deviceId>`**:

   ```
   New client connected from 192.168.x.y:port as VN4T16EU-xxxxxxxx/yyyyyyyy (p2, c0, k60, u'...').
   ```

4. Optionally confirm the topics with `mosquitto_sub -v -t '#'`. You should see `/<model>/<deviceId>/data/post` arriving.

### 3.3 Push the update

#### With the script

```bash
pip install paho-mqtt
python3 tools/push_ota.py \
  --broker <broker-ip> --port 8883 --tls \
  --client-id '<model>/<deviceId>' \
  --http-ip <ip-of-this-machine-reachable-from-the-inverter> \
  <name>-firmware.ota.bin
```

The script does the following:

1. Checks the image (magic byte, chip ID, app descriptor, size).
2. Computes its MD5. The stock updater doesn't check it for this update type, but sending the correct value costs nothing.
3. Serves the file over plain HTTP, with `Content-Length`, on port 8070.
4. Publishes this to `/<model>/<deviceId>/ota/get`:

   ```json
   {"type":1,"ver":9.9,"url":"http://<ip>:8070/<file>","md5":"<md5>"}
   ```

5. Prints everything the device publishes back, including `ota/progress` and `ota/post`.

#### By hand

```bash
md5sum firmware.ota.bin
python3 -m http.server 8070            # in the folder holding the .bin
mosquitto_pub -h <broker> -p 1883 -t '/<model>/<deviceId>/ota/get' \
  -m '{"type":1,"ver":9.9,"url":"http://<ip>:8070/firmware.ota.bin","md5":"<md5>"}'
```

#### Rules the stock updater enforces

| Rule | Why |
|---|---|
| `type` must be `1` | 2 and 3 send the file to the **inverter's MCU** instead. Don't. |
| Image must pass `esp_ota_end()` | Magic byte, chip ID (ESP32-C3), chip revision, checksum and SHA-256 are validated after the download; the boot slot only switches if they pass |
| URL must be `http://` | `https://` is rejected with `URI ERROR!` |
| Server must send `Content-Length` | The download is compared with it and aborted on mismatch |
| `md5` field | Required in the JSON, but **not checked** for type 1 on v1.7 (the stock code only compares it for MCU images, types 2/3). Send the real MD5 anyway |
| `ver` | Parsed but not checked; any number works |

Serve the `.ota.bin` on your LAN only, and stop the server when you're done.

#### MQTT troubleshooting

| Symptom | Check |
|---|---|
| No connection in the Mosquitto log | Is the override served by the DNS server the inverter got from DHCP? Has the inverter reconnected since the change (power-cycle it)? |
| TLS handshake error in the log | Unexpected for v1.7; capture it and open an issue |
| `URI ERROR!` / nothing downloads | URL not `http://`, wrong IP or port, or a firewall between the inverter and the HTTP server |
| Download happens but no reboot | Truncated download (no `Content-Length`), the image failed `esp_ota_end()` validation, or it's too large for the slot |

---

## 4. After ESPHome is running

1. The inverter reboots into ESPHome and joins your Wi-Fi. Home Assistant discovers it; adopt it with the API encryption key.
2. If you used Method B, **remove the DNS override** if you want ESPHome's optional "Vendor cloud MQTT" switch to reach the real cloud. It uses the per-device credentials from `ptFact`, so the Easy PV app keeps working.
3. **Update through ESPHome** (dashboard → Install → Wirelessly). It uses the same two stock app slots. Check the **Partition table** and **App slot size** diagnostic sensors for headroom.
4. ESPHome doesn't run the stock BLE loader or respond to `ota/get`, so neither install path works again once ESPHome is installed.
5. **Never** use "erase device" or a factory image over serial unless you have a full flash backup. `fact_if` (`ptFact`) holds the unit's identity and cloud credentials and can't be recreated.

| Symptom | Check |
|---|---|
| Reboots back into stock firmware | The image failed validation or didn't boot. Test it on a dev board; check the minimum chip revision |
| ESPHome boots but MCU data is missing | UART1 is GPIO6 TX / GPIO7 RX at 115200 8N1; check the `MCU link` sensor and the logs |
