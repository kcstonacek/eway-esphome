#!/usr/bin/env python3
"""Push an app image (e.g. ESPHome firmware.bin) to the MicroInv comms module using the
stock firmware's own OTA command, so only the spare OTA app slot is written.

How the stock firmware (v1.7) handles it, from the disassembly:
  topic    /<model>/<deviceId>/ota/get        (model/deviceId = the device's MQTT client id)
  payload  {"type":1,"ver":<n>,"url":"http://...","md5":"<32 hex>"}
           type 1 = "NET" = the ESP32 itself (esp_ota_begin on the next OTA slot)
           type 2/3 = inverter MCU images (do NOT use)
  url      must start with "http://" (https:// is rejected with "URI ERROR!")
  md5      of the whole file; checked after download, before switching boot partition

Requirements: pip install paho-mqtt
Usage:
  push_ota.py --broker 192.168.1.10 --port 8883 --tls --client-id VN2T10EU-C621201/XXXXXXXXXXXX \
              --http-ip 192.168.1.10 firmware.bin
"""
import argparse, hashlib, http.server, json, os, socketserver, ssl, struct, threading, time
import paho.mqtt.client as mqtt

STOCK_SIZE = 1238544  # size of the stock app image: guaranteed to fit the OTA slot


def check_image(path):
    d = open(path, "rb").read()
    if d[0] != 0xE9:
        raise SystemExit("Not an ESP app image (first byte != 0xE9). Use firmware.bin, not factory.bin.")
    chip_id = struct.unpack("<H", d[12:14])[0]
    if chip_id != 5:
        raise SystemExit(f"Image is for chip id {chip_id}, expected 5 (ESP32-C3).")
    if d[0x20:0x24] != bytes.fromhex("3254cdab"):
        raise SystemExit("No app descriptor at 0x20; the stock OTA reads the version from it.")
    proj = d[0x50:0x70].split(b"\0")[0].decode(errors="replace")
    ver = d[0x30:0x50].split(b"\0")[0].decode(errors="replace")
    print(f"image: {len(d)} bytes, project '{proj}', version '{ver}'")
    if len(d) > STOCK_SIZE:
        print(f"WARNING: larger than the stock image ({STOCK_SIZE} bytes). It may not fit the OTA slot; "
              "the stock code will fail esp_ota_write and keep running the old firmware.")
    return d


def serve(path, ip, port):
    directory, name = os.path.split(os.path.abspath(path))

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=directory, **k)

        def log_message(self, fmt, *args):
            print("http:", fmt % args)

    srv = socketserver.ThreadingTCPServer((ip, port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://{ip}:{port}/{name}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--broker", required=True)
    ap.add_argument("--port", type=int, default=8883)
    ap.add_argument("--tls", action="store_true", help="connect to the broker over TLS (no verification)")
    ap.add_argument("--user"); ap.add_argument("--password")
    ap.add_argument("--client-id", required=True, help="device MQTT client id, '<model>/<deviceId>'")
    ap.add_argument("--http-ip", required=True, help="IP of this machine as reachable from the device")
    ap.add_argument("--http-port", type=int, default=8070)
    ap.add_argument("--ver", type=float, default=9.9, help="version number sent in the command")
    a = ap.parse_args()

    data = check_image(a.image)
    md5 = hashlib.md5(data).hexdigest()
    url = serve(a.image, a.http_ip, a.http_port)
    model, dev = a.client_id.split("/", 1)
    topic = f"/{model}/{dev}/ota/get"
    payload = json.dumps({"type": 1, "ver": a.ver, "url": url, "md5": md5})

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="microinv-ota-pusher")
    if a.user:
        c.username_pw_set(a.user, a.password)
    if a.tls:
        c.tls_set(cert_reqs=ssl.CERT_NONE)
        c.tls_insecure_set(True)
    c.on_message = lambda cl, u, m: print(f"mqtt {m.topic}: {m.payload[:200]!r}")
    c.connect(a.broker, a.port)
    c.subscribe(f"/{model}/{dev}/#")
    c.loop_start()
    print(f"publish {topic}: {payload}")
    c.publish(topic, payload, qos=1)
    print("Serving the image. Watch for the download in the http log and for ota/progress messages.")
    print("Ctrl-C when the device has rebooted into ESPHome (it will show up in Home Assistant).")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    c.loop_stop()


if __name__ == "__main__":
    main()
