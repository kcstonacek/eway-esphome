# ESPHome firmware for Eway / EasyCharging / Marsrock micro-inverters

This replaces the manufacturer's firmware on the inverter's ESP32-C3 Wi-Fi/BLE comms module with **ESPHome**. You get fully local control in Home Assistant, with no cloud and no MQTT redirection needed afterwards. It can optionally keep reporting to the vendor cloud so the Easy PV app keeps working.

It complements the [ha-eway-solar](https://github.com/Dreadmond/ha-eway-solar) integration, which reads the inverter by redirecting its MQTT. This project goes one step further and installs new firmware over the air, with no serial port and no opening of the case: either over **Bluetooth** with a laptop next to the inverter, or by using the MQTT redirect **once**.

|||
|-|-|
|Tested on|`VN4T16EU` (4 × 400 W, 1600 W), stock comms firmware **v1.7** (`MicroInv\_Model2`)|
|Should apply to|Other `VN2T…`/`VN4T…` units running the same firmware (the defaults reference `VN2T10EU`)|
|Status|Installed over the air (by BLE and by MQTT redirect) and running. Telemetry (4 channels), energy, the grid-connected switch, diagnostics and the vendor-cloud connection are working. The power-limit units and app control through the relay still need checking|

## What's here

|Path|What|
|-|-|
|`eway-inverter.yaml`|ESPHome configuration|
|`microinv\_proto.h`|Protocol code: UART framing, telemetry/info parsing, factory-data parsing, energy accounting, vendor JSON|
|`tools/ble\_ota.py`|**Recommended install route.** Installs firmware over BLE using the stock firmware's YMODEM loader; no broker, DNS or network changes needed|
|`tools/push\_ota.py`|Serves the image over HTTP and publishes the stock OTA command (MQTT route)|
|`tools/mosquitto.conf`|Broker config to stand in for the vendor cloud (MQTT route)|
|`tools/make\_test\_flash.py`|Builds a stock-like 4 MB flash image for a spare ESP32-C3 dev board, to rehearse an install safely|
|`docs/FLASH.md`|**How to install**: build the image, then flash it over Bluetooth or via the MQTT redirect|
|`docs/FIRMWARE.md`|**How the stock firmware works**: hardware, UART protocols, MQTT, OTA, BLE, factory data, all reference tables|

## What ESPHome gives you

* **Per channel (×4):** power, PV voltage, PV current, temperature, energy today (Wh), lifetime energy (kWh), error code.
* **Whole unit:**

  * AC power, grid voltage and frequency.
  * **Energy today** and **Energy total**, ready for the Energy dashboard.
  * Lifetime totals continue from the stock firmware's saved record.
* **Controls:**

  * **Grid connected** switch: the app's "grid-connected switch", i.e. the cloud's `inverter-lock`.
  * **Power limit** (0–1600 W).
  * Restart the inverter MCU, ESP32 restart, request MCU info.
  * **Reset energy today** and **Reset energy total** buttons (the stock firmware's saved record is never touched).
* **Diagnostics:**

  * MCU chip and versions, rated power, link state, asleep state.
  * IP address, SSID, MAC address.
  * The partition table and app slot size.
  * Factory data: model, device ID, cloud broker, username and password.
  * Stock lifetime energy and run time.
* **Vendor cloud MQTT** switch (optional, off by default). It reconnects to the real cloud with the unit's own credentials from the factory partition and publishes the stock `info/post` and `data/post` messages, so the Easy PV app keeps working. It also accepts the app's lock, restart and power-limit commands.

## What's missing

* **CT clamp features found on other similar models.** These features were not part of the OTA binary, so they are not included.
* **Dynamic PV sensors.** If your unit has fewer than 4 PV inputs, manually remove the related sensors in the ESPHome YAML (or just accept 0s).
* **Future updates.** This firmware does not implement firmware updates from the manufacturer: it ignores the cloud's `ota/get` command and has no BLE loader. You should be able to go back to the stock firmware by uploading the original image through ESPHome's own OTA, but this hasn't been tested.
* **Local MQTT.** The ESPHome replacement firmware mimics the behaviour of the original firmware, sending MQTT to the cloud. It doesn't give a direct option to repoint this at a different MQTT server. Instead, the intention is to use the native ESPHome API to collect stats, with the option to disconnect the cloud.

## What we learned

**Architecture.** The ESP32-C3 measures nothing itself. It talks to the inverter's control MCU (a WL3210C8L7 on the tested unit) over **UART1: GPIO6 TX, GPIO7 RX, 115200 8N1**. The protocol uses framed, escaped packets:

```
FA cmd len data… \~xor FB
```

It polls telemetry (`0x10`) every \~10 s, and the MCU announces when it sleeps and wakes (`0x80`, which must be acknowledged). The full command set is in [FIRMWARE.md](docs/FIRMWARE.md#11-uart1-inverter-mcu-protocol).

**The grid-connected switch** is UART1 command `04 01 <u16>`, where **0 means grid-connected** and 1 means the output is disconnected. Its state is byte 2 of the `0x01` info reply (0 = connected). Confusingly, the vendor's cloud calls this `inverter-lock`, and `isLock = 1` means *connected*.

**Factory data (`ptFact`)** lives in partition `fact\_if` (type 0x41) at `0x3FE000`, with a primary and a backup copy and a 16-bit checksum. It holds the model, device ID, broker URI and the **per-device MQTT username and password**. Firmware defaults that every unit shares are only used if this partition is blank or corrupt.

**Cloud MQTT:**

* Client ID `<model>/<deviceId>`; topics `/<model>/<deviceId>/{data,info,…}/post` and `…/{info,ota,function,reset,property}/get`.
* **No CA certificate is configured**, so a DNS redirect fully impersonates the cloud.

**OTA:**

* `ota/get` with `type:1` makes the ESP32 download a new app image over **plain HTTP** and boot it. The supplied MD5 is **not checked** for this type; only the image's own checksum/SHA-256 is validated.
* There's no signature, no version check and no project-name check.
* **BLE has the same capability**: the stock firmware accepts a YMODEM firmware upload on characteristic 0xFFF2 with no pairing, and it advertises continuously (see `tools/ble\_ota.py`).
* Either route only writes the spare app slot, so the factory data survives.

**Energy:**

* The MCU's counter is Wh since it last woke up.
* The stock firmware (and now ESPHome) adds up the increases into a daily total and a lifetime total.
* The stock firmware stores the lifetime total in NVS `RECORD\_SPACE/record\_key`; ESPHome takes over from it on first boot.

**Other interfaces:**

* **UART0** (GPIO21 TX / GPIO20 RX) has an unauthenticated factory protocol that can read and write the broker, credentials and Wi-Fi settings.
* **BLE** exposes a setup service (`EW\_MiroInv`, 0xFFF0) that includes the firmware loader above. The device will also connect to any BLE peer advertising as `EW-DBGerRx` and relay the MCU's UART to it.

## Quick start

See [**docs/FLASH.md**](docs/FLASH.md). In short:

1. Build `eway-inverter.yaml` in ESPHome and download the **OTA** image (not the factory image). It must stay under the 1,536 KB app slot.
2. **Over Bluetooth (recommended):** in daylight, with the Easy PV app closed, run `tools/ble\_ota.py --scan` and then `tools/ble\_ota.py --address <addr> <image>.ota.bin` from a laptop or Raspberry Pi within a few metres of the inverter.
3. **Or over MQTT:** run Mosquitto with TLS on 8883, DNAT or DNS-override `inverter-mqtt-en.easycharging-tech.com` to the Mosquitto instance, power-cycle the inverter, read its client ID from the broker log, and run `tools/push\_ota.py` with the image.
4. The inverter reboots into ESPHome and joins your Wi-Fi. Adopt it in Home Assistant. Future updates go through ESPHome as normal; the OTA image must remain under 1,536 KB.

## Cautions

* **Test the image on a spare ESP32-C3 dev board first** (`tools/make\_test\_flash.py` builds a stock-like image for one). I'm not responsible for bricking your unit. If it doesn't boot on the inverter, you'll need serial access to recover. The MCU should continue to operate, but there is a risk that your network reporting is bricked in this process.
* **Never erase flash or write a factory image** unless you have a full backup (which would be difficult to obtain, given most of these inverters are sealed in epoxy). `fact\_if` holds the unit's identity and cloud credentials.
* **Grid compliance:** neither the stock comms firmware nor this project touches the inverter's grid-protection settings, which stay on the MCU. Use the power-limit and grid switch features in line with your local rules.
* **Credentials:** the built image contains your Wi-Fi password and API key in plain text, because ESPHome compiles them in, so don't share it. The diagnostics show the unit's cloud password to anyone with access to the device in Home Assistant. Recommend removing these sensors after testing.

## Security notes for the vendor

* They know what they did, and we're thankful for those missteps so we're not locked into another cloud solution. (The details are in [FIRMWARE.md §13](docs/FIRMWARE.md#13-findings-worth-reporting-to-the-vendor).)

## Method

The findings come from static analysis of the stock v1.7 application image, captured from an OTA upgrade from https://file.easycharging-tech.com/2024/08/12/d453df35496444ff886196e3e6a20457.bin: the image structure, strings, and a RISC-V disassembly with cross-references. ESPHome running on hardware then confirmed them. [FIRMWARE.md](docs/FIRMWARE.md) marks each finding as *confirmed*, *disassembly* or *inferred*. Credits to Claude. I only noticed the device was sending in the clear to request an OTA firmware file, which I gave to Claude to disassemble.

## Todo

Capture binaries from OTA for other models, for additional features. The easiest way to do this is to not update to the latest version straight away: redirect (DNAT) ports 80 and 443 from your inverter to a local web server instance, then try a factory OTA. This should allow you to capture the location of the upgrade file.

## Licence

Do what you want.

