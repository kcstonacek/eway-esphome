#!/usr/bin/env python3
"""Update the ESP32-C3 comms module of an Eway / EasyCharging micro-inverter over BLE,
using the stock firmware's (v1.7, "MicroInv_Model2") built-in YMODEM loader.

Protocol (from disassembly of the stock firmware; see docs/FIRMWARE.md, "BLE firmware update"):
  * GATT service 0xFFF0. Write (without response) to 0xFFF2; replies are notifications on 0xFFF1.
    No pairing or encryption is required.
  * Write "[DOWNLOAD:START]" -> device notifies "[+OK]" then "[BOOTMODE]" and starts its loader.
  * The loader is a YMODEM receiver: it notifies 'C' (0x43) while idle and gives up after ~5 s of
    silence. Blocks are SOH(128)/STX(1024) + seq + ~seq + data + CRC-16/XMODEM (big-endian),
    answered with ACK (0x06) or NAK (0x15). A block may be split across several BLE writes, but a
    write of exactly ONE byte is treated as a control byte (EOT/CAN), so fragments are never 1 byte.
  * Block 0 carries "<name>\\0<size> ". Name "NET" = the ESP32 itself (esp_ota_begin on the spare app
    slot); "APP"/"APP2" = images for the inverter's own MCUs (refused unless --allow-mcu-image).
  * EOT (ACKed) followed by an empty block 0 ends the batch; for NET the device then runs
    esp_ota_end(), switches the boot partition and restarts (the BLE link drops).
  * Integrity: per-block CRC, file size and esp_ota_end() image validation. No signature.

Confirmed working on hardware running stock v1.7. Rehearse on a test ESP32-C3 first if you can (see make_test_flash.py).
The unit must be powered (daylight), within BLE range, and not connected to a phone; see docs/FLASH.md.

Settings (optional, same BLE link, applied before the image is sent; stock firmware only):
  * The stock app protocol is used: A0 cmd len payload ~sum B0, replies A1 ... B0 on 0xFFF1.
  * --mqtt-uri (cmd 0x04) and --mqtt-user/--mqtt-password (cmd 0x05) rewrite the ptFact factory record
    (primary and backup copy) and restart the MQTT client. They persist across reboots and ESPHome's
    vendor-cloud relay reads the same record, so they carry over after flashing ESPHome.
  * --wifi-ssid/--wifi-password (cmd 0x03) do what the app's Wi-Fi setup does: SSID, password, connect,
    then poll the state (0 not started, 1 not connected/retrying, 2 connected). ESPHome ignores these;
    it uses the Wi-Fi from its own YAML.
  * --read-settings prints model, device id, MQTT URI/user/password and Wi-Fi SSID/state.

Requirements: pip install bleak
Examples:
  ble_ota.py --scan
  ble_ota.py --address AA:BB:CC:DD:EE:FF eway-inverter-firmware.ota.bin
  ble_ota.py --read-settings
  ble_ota.py --mqtt-uri mqtt://192.168.1.10:1883 --mqtt-user inverter --mqtt-password secret
  ble_ota.py --wifi-ssid MyNet --wifi-password 'pa55word' eway-inverter-firmware.ota.bin
"""
import argparse, asyncio, struct, sys

SVC_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
ADV_NAME = "EW_MiroInv"

SOH, STX, EOT, ACK, NAK, CAN, CRC_C = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18, 0x43
START_CMD = b"[DOWNLOAD:START]"


def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def make_block(seq: int, payload: bytes, size: int, pad: int) -> bytes:
    data = payload.ljust(size, bytes([pad]))
    head = SOH if size == 128 else STX
    return bytes([head, seq & 0xFF, 0xFF - (seq & 0xFF)]) + data + struct.pack(">H", crc16_xmodem(data))


def fragments(block: bytes, chunk: int):
    """Split a block into BLE writes; never emit a 1-byte fragment (it would be read as EOT/CAN)."""
    out, i = [], 0
    while i < len(block):
        n = min(chunk, len(block) - i)
        if len(block) - (i + n) == 1:      # would leave a single trailing byte
            n -= 1
        out.append(block[i:i + n])
        i += n
    return out


def check_net_image(data: bytes):
    if len(data) < 0x40 or data[0] != 0xE9:
        sys.exit("Not an ESP app image (first byte != 0xE9). Use the OTA/app image, not a factory image.")
    chip = struct.unpack("<H", data[12:14])[0]
    if chip != 5:
        sys.exit(f"Image is for chip id {chip}, expected 5 (ESP32-C3).")
    if data[0x20:0x24] != bytes.fromhex("3254cdab"):
        print("warning: no app descriptor at 0x20")
    proj = data[0x50:0x70].split(b"\0")[0].decode(errors="replace")
    ver = data[0x30:0x50].split(b"\0")[0].decode(errors="replace")
    print(f"image: {len(data)} bytes, project '{proj}', version '{ver}'")


def app_frame(cmd: int, payload: bytes = b"") -> bytes:
    """Stock app protocol frame: A0 cmd len payload cks B0, cks = ~(sum of all preceding bytes)."""
    head = bytes([0xA0, cmd, len(payload)]) + payload
    return head + bytes([~sum(head) & 0xFF, 0xB0])


class Link:
    """Byte-stream view of the notify characteristic plus a write function."""

    def __init__(self, write):
        self._write = write
        self.rx = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.text = bytearray()
        self._frame = bytearray()

    def on_notify(self, data: bytes):
        if self._frame or (len(data) > 1 and data[0] == 0xA1):   # app-protocol reply, may span notifies
            self._frame += data
            if len(self._frame) >= 3 and len(self._frame) >= self._frame[2] + 5:
                f, self._frame = bytes(self._frame), bytearray()
                if f[-1] != 0xB0:
                    print(f"  warning: malformed reply {f.hex(' ')}")
                elif ~sum(f[:-2]) & 0xFF != f[-2]:
                    print(f"  warning: checksum mismatch in reply {f.hex(' ')}")
                self.frames.put_nowait((f[1], f[3:3 + f[2]]))
        elif len(data) == 1:               # ACK / NAK / 'C' / CAN arrive as single bytes
            self.rx.put_nowait(data[0])
        else:
            self.text += data
            print(f"  device: {data!r}")

    async def request(self, cmd: int, payload: bytes = b"", sub=None, timeout=5.0):
        """Send an app-protocol frame and return the payload of the matching reply (or None)."""
        while not self.frames.empty():
            self.frames.get_nowait()
        await self.write(app_frame(cmd, payload))
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while (left := end - loop.time()) > 0:
            try:
                rcmd, data = await asyncio.wait_for(self.frames.get(), left)
            except asyncio.TimeoutError:
                break
            if rcmd == cmd and (sub is None or (data and data[0] == sub)):
                return data
        return None

    async def write(self, b: bytes):
        await self._write(b)

    async def expect(self, wanted, timeout):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            left = end - loop.time()
            if left <= 0:
                return None
            try:
                b = await asyncio.wait_for(self.rx.get(), left)
            except asyncio.TimeoutError:
                return None
            if b in wanted:
                return b
            if b == CAN:
                raise RuntimeError("device cancelled the transfer (CAN)")


async def ymodem_send(link: Link, name: str, data: bytes, chunk: int, pad: int, retries: int = 10,
                      progress=print):
    async def send_block(block):
        for attempt in range(retries):
            for frag in fragments(block, chunk):
                await link.write(frag)
            r = await link.expect({ACK, NAK}, 10)
            if r == ACK:
                return
            progress(f"  {'NAK' if r == NAK else 'timeout'} on block {block[1]}, retry {attempt + 1}")
        raise RuntimeError(f"block {block[1]} failed after {retries} attempts")

    progress("waiting for receiver ('C') ...")
    if await link.expect({CRC_C}, 10) is None:
        raise RuntimeError("no 'C' from device; loader not running?")

    header = name.encode() + b"\0" + str(len(data)).encode() + b" "
    await send_block(make_block(0, header, 128, 0x00))
    await link.expect({CRC_C}, 2)                     # standard YMODEM; device may also just wait

    seq, total = 1, len(data)
    for off in range(0, total, 1024):
        await send_block(make_block(seq, data[off:off + 1024], 1024, pad))
        seq = (seq + 1) & 0xFF
        sent = min(off + 1024, total)
        progress(f"  {sent}/{total} bytes ({100 * sent // total}%)")

    for attempt in range(retries):
        await link.write(bytes([EOT]))
        r = await link.expect({ACK, NAK}, 10)
        if r == ACK:
            break
    else:
        raise RuntimeError("EOT not acknowledged")
    await link.expect({CRC_C}, 2)
    # Empty block 0 ends the batch: device finalises (esp_ota_end, set boot partition, restart).
    final = make_block(0, b"", 128, 0x00)
    for attempt in range(retries):
        for frag in fragments(final, chunk):
            await link.write(frag)
        r = await link.expect({ACK, NAK}, 15)
        if r == ACK:
            progress("final block acknowledged")
            return
        if r is None:
            progress("no final ACK (normal if the device finalised and rebooted)")
            return
        progress(f"  NAK on final block, retry {attempt + 1}")
    raise RuntimeError("final block failed")


WIFI_STATES = {0: "not started", 1: "not connected / retrying", 2: "connected (got IP)"}


def _str(b: bytes) -> str:
    return b.split(b"\0")[0].decode(errors="replace")


async def read_settings(link: Link):
    """Print what the stock firmware reports over BLE (includes the MQTT password)."""
    model = await link.request(0x00, b"\x00", sub=0)
    devid = await link.request(0x01, b"\x00", sub=0)
    uri = await link.request(0x04, b"\x00", sub=0)
    acc = await link.request(0x05, b"\x00", sub=0)
    ssid = await link.request(0x03, b"\x04", sub=4)
    state = await link.request(0x03, b"\x00", sub=0)
    print("current settings:")
    print(f"  model:      {_str(model[1:]) if model else '(no reply)'}")
    print(f"  device id:  {_str(devid[1:]) if devid else '(no reply)'}")
    print(f"  MQTT URI:   {_str(uri[1:]) if uri else '(no reply)'}")
    if acc and len(acc) >= 2:
        ul = acc[1]
        user = _str(acc[2:2 + ul])
        pl = acc[2 + ul] if len(acc) > 2 + ul else 0
        pw = _str(acc[3 + ul:3 + ul + pl])
        print(f"  MQTT user:  {user}\n  MQTT pass:  {pw}")
    else:
        print("  MQTT user/pass: (no reply)")
    print(f"  Wi-Fi SSID: {_str(ssid[1:]) if ssid else '(no reply)'}")
    if state and len(state) >= 2:
        print(f"  Wi-Fi:      {WIFI_STATES.get(state[1], state[1])}")


async def set_mqtt(link: Link, uri, user, password):
    """Cmd 0x04/0x05 rewrite ptFact (primary and backup copy) in flash and restart the MQTT client."""
    if uri is not None:
        r = await link.request(0x04, b"\x01" + uri.encode(), sub=1)
        print(f"MQTT URI {'set' if r is not None and _str(r[1:]) == uri else 'NOT confirmed'}: {uri}")
    if user is not None:
        u, p = user.encode(), password.encode()
        r = await link.request(0x05, bytes([1, len(u)]) + u + bytes([len(p)]) + p, sub=1)
        print(f"MQTT user/password {'set' if r is not None else 'NOT confirmed'} (user '{user}')")


async def set_wifi(link: Link, ssid, password, wait=30.0):
    """Same sequence as the app: SSID, password, then 'connect'; then poll the connection state."""
    if await link.request(0x03, b"\x01" + ssid.encode(), sub=1) is None:
        print("warning: no reply to Wi-Fi SSID write")
    if await link.request(0x03, b"\x02" + password.encode(), sub=2) is None:
        print("warning: no reply to Wi-Fi password write")
    await link.request(0x03, b"\x03\x01", sub=3, timeout=3)
    print(f"Wi-Fi: connecting to '{ssid}' ...")
    loop = asyncio.get_running_loop()
    end, st = loop.time() + wait, None
    while loop.time() < end:
        await asyncio.sleep(2)
        r = await link.request(0x03, b"\x00", sub=0, timeout=3)
        if r and len(r) >= 2:
            st = r[1]
            if st == 2:
                break
    print(f"Wi-Fi state: {WIFI_STATES.get(st, st) if st is not None else 'no reply'}")
    return st == 2


def check_settings_args(a):
    if (a.wifi_ssid is None) != (a.wifi_password is None):
        sys.exit("--wifi-ssid and --wifi-password go together (use --wifi-password '' for an open network)")
    if a.wifi_ssid is not None and not (1 <= len(a.wifi_ssid.encode()) <= 32 and len(a.wifi_password.encode()) <= 63):
        sys.exit("Wi-Fi SSID must be 1-32 bytes and the password at most 63 bytes")
    if (a.mqtt_user is None) != (a.mqtt_password is None):
        sys.exit("--mqtt-user and --mqtt-password go together (the device sets both in one command)")
    if a.mqtt_user is not None and not (1 <= len(a.mqtt_user.encode()) <= 32 and 1 <= len(a.mqtt_password.encode()) <= 32):
        sys.exit("MQTT user and password must each be 1-32 bytes (the firmware rejects empty values)")
    if a.mqtt_uri is not None:
        if not 1 <= len(a.mqtt_uri.encode()) <= 127:
            sys.exit("MQTT URI must be 1-127 bytes (the firmware does not check; longer would overrun ptFact)")
        if not a.mqtt_uri.startswith(("mqtt://", "mqtts://")):
            sys.exit("MQTT URI must start with mqtt:// or mqtts://")


async def scan():
    from bleak import BleakScanner
    devs = await BleakScanner.discover(timeout=8.0, return_adv=True)
    for d, adv in devs.values():
        name = adv.local_name or d.name or ""
        if ADV_NAME in name or SVC_UUID in (adv.service_uuids or []):
            print(f"{d.address}  {name}  RSSI {adv.rssi}")


async def run(a):
    from bleak import BleakClient, BleakScanner
    data, name = None, a.name.upper()
    if a.image:
        data = open(a.image, "rb").read()
        if name == "NET":
            check_net_image(data)
        elif not a.allow_mcu_image:
            sys.exit(f"'{name}' targets the inverter's own MCU; refusing without --allow-mcu-image.")

    address = a.address
    if not address:
        dev = await BleakScanner.find_device_by_filter(
            lambda d, adv: ADV_NAME in (adv.local_name or d.name or ""), timeout=15.0)
        if dev is None:
            sys.exit(f"No '{ADV_NAME}' device found.")
        address = dev.address
    print(f"connecting to {address} ...")
    async with BleakClient(address, timeout=20.0) as client:
        chr_w = client.services.get_characteristic(WRITE_UUID)
        if chr_w is None:
            sys.exit("Characteristic 0xFFF2 not found; is this the stock firmware?")
        chunk = a.chunk or max(20, min(180, chr_w.max_write_without_response_size))
        print(f"write chunk: {chunk} bytes")

        link = Link(lambda b: client.write_gatt_char(WRITE_UUID, b, response=False))
        await client.start_notify(NOTIFY_UUID, lambda _c, d: link.on_notify(bytes(d)))
        await asyncio.sleep(0.5)

        if a.read_settings:
            await read_settings(link)
        if a.mqtt_uri is not None or a.mqtt_user is not None:
            await set_mqtt(link, a.mqtt_uri, a.mqtt_user, a.mqtt_password)
        if a.wifi_ssid is not None:
            await set_wifi(link, a.wifi_ssid, a.wifi_password, a.wifi_wait)
        if data is None:
            if a.mqtt_uri is not None or a.mqtt_user is not None or a.wifi_ssid is not None:
                await read_settings(link)          # read back what the device now holds
            return

        print("sending [DOWNLOAD:START]")
        await link.write(START_CMD)
        await asyncio.sleep(1.0)
        if b"[+OK]" not in link.text and b"BOOTMODE" not in link.text:
            print("note: no [+OK]/[BOOTMODE] text seen yet; continuing if the loader sends 'C'")
        try:
            await ymodem_send(link, name, data, chunk, a.pad)
        except Exception as e:   # noqa: BLE001
            if not client.is_connected and name == "NET":
                print(f"link dropped at the end ({e}); the device has probably rebooted")
            else:
                raise
    print("done. If the image was valid the device rebooted into it.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", nargs="?")
    ap.add_argument("--scan", action="store_true", help="list nearby stock units and exit")
    ap.add_argument("--address", help="BLE address (or macOS UUID); default: first EW_MiroInv found")
    ap.add_argument("--name", default="NET", help="YMODEM file name: NET (ESP32, default), APP, APP2")
    ap.add_argument("--allow-mcu-image", action="store_true", help="permit APP/APP2 (inverter MCU) images")
    ap.add_argument("--chunk", type=int, default=0, help="bytes per BLE write (default: min(MTU-3, 180))")
    ap.add_argument("--pad", type=lambda s: int(s, 0), default=0xFF, help="pad byte for the last block")
    g = ap.add_argument_group("settings (stock firmware only; applied before any image is sent)")
    g.add_argument("--read-settings", action="store_true",
                   help="print model, device id, MQTT URI/user/password and Wi-Fi SSID/state")
    g.add_argument("--mqtt-uri", help="new MQTT broker URI, e.g. mqtt://192.168.1.10:1883 (saved to ptFact)")
    g.add_argument("--mqtt-user", help="new MQTT username (requires --mqtt-password; saved to ptFact)")
    g.add_argument("--mqtt-password", help="new MQTT password (requires --mqtt-user)")
    g.add_argument("--wifi-ssid", help="Wi-Fi network for the stock firmware (requires --wifi-password)")
    g.add_argument("--wifi-password", help="Wi-Fi password ('' for an open network)")
    g.add_argument("--wifi-wait", type=float, default=30.0, help="seconds to wait for Wi-Fi to connect")
    a = ap.parse_args()
    check_settings_args(a)
    settings = a.read_settings or any(v is not None for v in (a.mqtt_uri, a.mqtt_user, a.wifi_ssid))
    if a.scan:
        asyncio.run(scan())
    elif a.image or settings:
        asyncio.run(run(a))
    else:
        ap.error("image and/or a settings option required (or --scan)")


if __name__ == "__main__":
    main()
