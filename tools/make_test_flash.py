#!/usr/bin/env python3
"""Build a full 4 MB flash image for a spare ESP32-C3 dev board that mimics a stock Eway comms
module, so the stock firmware (and the BLE / MQTT update paths) can be tested without risking
a real inverter.

Layout (copied from a VN4T16EU running stock v1.7):
  0x000000  bootloader            (any ESP-IDF 5.x ESP32-C3 bootloader, DIO 80 MHz, partition table at 0x8000)
  0x008000  partition table       (generated here, with MD5 entry)
  0x009000  nvs       16K         blank -> firmware initialises it (no Wi-Fi configured, so BLE setup mode)
  0x00D000  otadata    8K         blank -> bootloader boots ota_0
  0x00F000  phy_init   4K         blank (stock firmware uses built-in PHY init data)
  0x010000  ota_0   1536K         <- stock app image (MicroInv_Model2 v1.7)
  0x190000  ota_1   1536K         blank (target of the next OTA)
  0x310000  app_cd    64K         type 0x40/0x00 (inverter MCU image staging), blank
  0x320000  app_cd2   64K         type 0x40/0x01, blank
  0x3FE000  fact_if    8K         type 0x41/0x00 "ptFact": generated identity + broker, primary and backup copy

The stock firmware regenerates ptFact with built-in defaults if the checksum is bad, so the values
only need to be plausible. Use a broker you control (e.g. the DNS-overridden Mosquitto).

Usage:
  make_test_flash.py --app stock_v1.7.bin --bootloader bootloader.bin -o test_full.bin \\
      --model VN4T16EU-TEST001 --device-id TEST00000001 \\
      --uri mqtts://inverter-mqtt-en.easycharging-tech.com:8883 --user test --password test
  esptool.py --chip esp32c3 -p PORT erase_flash
  esptool.py --chip esp32c3 -p PORT write_flash 0 test_full.bin
"""
import argparse, hashlib, struct, sys

FLASH_SIZE = 4 * 1024 * 1024
PARTS = [  # label, type, subtype, offset, size
    ("nvs",      0x01, 0x02, 0x009000, 0x004000),
    ("otadata",  0x01, 0x00, 0x00D000, 0x002000),
    ("phy_init", 0x01, 0x01, 0x00F000, 0x001000),
    ("ota_0",    0x00, 0x10, 0x010000, 0x180000),
    ("ota_1",    0x00, 0x11, 0x190000, 0x180000),
    ("app_cd",   0x40, 0x00, 0x310000, 0x010000),
    ("app_cd2",  0x40, 0x01, 0x320000, 0x010000),
    ("fact_if",  0x41, 0x00, 0x3FE000, 0x002000),
]
FACT_LEN, FACT_BACKUP = 0xEA, 0x1000


def partition_table() -> bytes:
    rows = b"".join(b"\xAA\x50" + struct.pack("<BBII", t, s, o, z) + l.encode().ljust(16, b"\0") + b"\0" * 4
                    for l, t, s, o, z in PARTS)
    md5_row = b"\xEB\xEB" + b"\xFF" * 14 + hashlib.md5(rows).digest()
    return (rows + md5_row).ljust(0xC00, b"\xFF")


def put(buf: bytearray, off: int, s: str, maxlen: int, field: str):
    b = s.encode()
    if len(b) >= maxlen:
        sys.exit(f"{field} too long ({len(b)} bytes, max {maxlen - 1})")
    buf[off:off + len(b)] = b


def ptfact(model, device_id, uri, user, password) -> bytes:
    b = bytearray(FACT_LEN)
    put(b, 0x00, model, 0x14, "model")
    put(b, 0x14, device_id, 0x12, "device id")
    put(b, 0x26, uri, 0x80, "uri")
    put(b, 0xA6, user, 0x21, "username")
    put(b, 0xC7, password, 0x21, "password")
    s = sum(b[:0xE8]) & 0xFFFF
    b[0xE8:0xEA] = struct.pack("<H", (-s) & 0xFFFF)
    return bytes(b)


def check_image(data: bytes, what: str, max_size: int):
    if data[:1] != b"\xE9":
        sys.exit(f"{what}: not an ESP image (first byte != 0xE9)")
    if struct.unpack("<H", data[12:14])[0] != 5:
        sys.exit(f"{what}: not an ESP32-C3 image")
    if len(data) > max_size:
        sys.exit(f"{what}: {len(data)} bytes does not fit {max_size}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", required=True, help="stock application image (e.g. MicroInv_Model2 v1.7)")
    ap.add_argument("--bootloader", required=True, help="ESP32-C3 bootloader.bin (ESP-IDF 5.x, DIO)")
    ap.add_argument("-o", "--out", default="test_full.bin")
    ap.add_argument("--model", default="VN4T16EU-TEST001")
    ap.add_argument("--device-id", default="TEST00000001")
    ap.add_argument("--uri", default="mqtts://inverter-mqtt-en.easycharging-tech.com:8883")
    ap.add_argument("--user", default="test")
    ap.add_argument("--password", default="test")
    a = ap.parse_args()

    boot = open(a.bootloader, "rb").read()
    app = open(a.app, "rb").read()
    check_image(boot, "bootloader", 0x8000)
    check_image(app, "app", 0x180000)
    if boot[2] != 0x02:
        print("warning: bootloader header flash mode is not DIO", file=sys.stderr)

    img = bytearray(b"\xFF" * FLASH_SIZE)
    img[0:len(boot)] = boot
    img[0x8000:0x8000 + 0xC00] = partition_table()
    img[0x10000:0x10000 + len(app)] = app
    fact = ptfact(a.model, a.device_id, a.uri, a.user, a.password)
    img[0x3FE000:0x3FE000 + FACT_LEN] = fact
    img[0x3FE000 + FACT_BACKUP:0x3FE000 + FACT_BACKUP + FACT_LEN] = fact
    open(a.out, "wb").write(img)

    print(f"wrote {a.out} ({len(img)} bytes)")
    print(f"  bootloader {len(boot)} B @0x0, partition table @0x8000, app {len(app)} B @0x10000 (ota_0),"
          f" ptFact x2 @0x3FE000/0x3FF000")
    print(f"  ptFact: model={a.model} id={a.device_id} uri={a.uri} user={a.user}")
    print(f"  MQTT client id will be '{a.model}/{a.device_id}'; topics '/{a.model}/{a.device_id}/...'")
    print("flash with: esptool.py --chip esp32c3 -p PORT erase_flash && "
          f"esptool.py --chip esp32c3 -p PORT write_flash 0 {a.out}")


if __name__ == "__main__":
    main()
