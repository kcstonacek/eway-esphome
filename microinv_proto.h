// microinv_proto.h
// Serial protocol between the ESP32-C3 comms module and the inverter control MCU
// (UART1: TX=GPIO6, RX=GPIO7, 115200 8N1), as recovered from MicroInv_Model2 v1.7.
//
// Wire frame:  FA | cmd | len | data[len] | cks | FB
//   cks       = ~(cmd ^ len ^ data[0] ^ ... ^ data[len-1])   (8-bit)
//   escaping  = any 0xFA/0xFB/0xFC between the start and end bytes is sent as FC, (byte & 0x0F)
//
// This file has no ESPHome dependencies so the codec can be unit-tested on a PC.
#pragma once
#include <cstdint>
#include <initializer_list>
#include <cstddef>
#include <vector>
#include <string>
#include <cstring>
#include <cstdio>
#include <cstdlib>
#include <cmath>
#include <algorithm>

namespace microinv {

// ---- Commands (ESP -> MCU unless noted) ---------------------------------------
enum : uint8_t {
  CMD_INFO        = 0x01,  // req: [00]           rsp: [proto, ratedW/100, disconnected, chip, hwVer, swVer]
  CMD_DEBUG       = 0x03,  // req: [on/off]       rsp: echo of on/off
  CMD_CONTROL     = 0x04,  // req: [sub, u16 val] rsp: [sub, u16 val] (echo)
  CMD_TELEMETRY   = 0x10,  // req: []             rsp: see Telemetry below
  CMD_RAW         = 0x20,  // debug pass-through reply (BLE debugger)
  CMD_POWER_LIMIT = 0x2A,  // req: [sel(|0x80 = flag), u16 val]  rsp: passed to callback
  CMD_FACT_MODE   = 0x2B,  // req: [00] read | [01, v] write      rsp: [set, v]
  CMD_MCU_EVENT   = 0x80,  // MCU -> ESP: [flags, v]; ESP must echo it back as an ack
};

// CMD_CONTROL sub-commands
enum : uint8_t {
  CTRL_GRID = 0x01,    // val 0 = grid-connected (exporting), 1 = output disconnected (app "grid-connected switch")
  CTRL_RESTART = 0x03, // val 1 = restart              (cloud "vn-restart")
};

inline uint8_t checksum(const uint8_t *p, size_t n) {
  uint8_t x = 0;
  for (size_t i = 0; i < n; i++) x ^= p[i];
  return static_cast<uint8_t>(~x);
}

// Build an escaped frame ready to write to the UART.
inline std::vector<uint8_t> encode(uint8_t cmd, const uint8_t *data, uint8_t len) {
  std::vector<uint8_t> raw;
  raw.reserve(len + 3);
  raw.push_back(cmd);
  raw.push_back(len);
  for (uint8_t i = 0; i < len; i++) raw.push_back(data[i]);
  raw.push_back(checksum(raw.data(), raw.size()));
  std::vector<uint8_t> out;
  out.reserve(raw.size() * 2 + 2);
  out.push_back(0xFA);
  for (uint8_t b : raw) {
    if (b >= 0xFA && b <= 0xFC) { out.push_back(0xFC); out.push_back(b & 0x0F); }
    else out.push_back(b);
  }
  out.push_back(0xFB);
  return out;
}

inline std::vector<uint8_t> encode(uint8_t cmd, std::initializer_list<uint8_t> d) {
  std::vector<uint8_t> v(d);
  return encode(cmd, v.data(), static_cast<uint8_t>(v.size()));
}

// Streaming decoder: feed bytes, get complete, checksum-verified frames (cmd,len,data... without cks).
class Decoder {
 public:
  // Returns true when a valid frame is available in frame().
  bool feed(uint8_t b) {
    if (b == 0xFA) { buf_.clear(); in_ = true; esc_ = false; return false; }
    if (!in_) return false;
    if (b == 0xFB) {
      in_ = false;
      if (buf_.size() < 3) return false;
      uint8_t len = buf_[1];
      if (buf_.size() != static_cast<size_t>(len) + 3) return false;
      if (checksum(buf_.data(), buf_.size() - 1) != buf_.back()) return false;
      frame_.assign(buf_.begin(), buf_.end() - 1);
      return true;
    }
    if (esc_) { buf_.push_back(0xF0 | (b & 0x0F)); esc_ = false; }
    else if (b == 0xFC) esc_ = true;
    else buf_.push_back(b);
    if (buf_.size() > 255) { in_ = false; buf_.clear(); }
    return false;
  }
  const std::vector<uint8_t> &frame() const { return frame_; }

 private:
  std::vector<uint8_t> buf_, frame_;
  bool in_ = false, esc_ = false;
};

inline uint16_t u16le(const uint8_t *p) { return p[0] | (p[1] << 8); }
inline uint32_t u32le(const uint8_t *p) { return p[0] | (p[1] << 8) | (p[2] << 16) | ((uint32_t) p[3] << 24); }

// ---- Telemetry (reply to CMD_TELEMETRY) -----------------------------------------
// data: gridV u16 (x0.1 V) | gridF u16 (x0.1 Hz) | n u8 | n x Channel(15 bytes)
struct Channel {
  uint8_t status;      // bits 0-2 run state, bit 3 grid-connection conditions met, bit 4 outputting
  float power_w;       // u16 x0.1 W
  float pv_voltage;    // u16 x0.1 V
  float pv_current;    // u16 x0.01 A
  float temperature;   // s16 x0.1 degC
  uint32_t energy_today_raw;  // u32, sent to the cloud unscaled as "genPowerToDay" (probably Wh)
  uint8_t warn;
  uint8_t err;
};
struct Telemetry {
  float grid_voltage = 0, grid_freq = 0;
  uint8_t n = 0;
  Channel ch[4]{};
};

inline bool parse_telemetry(const std::vector<uint8_t> &f, Telemetry &t) {
  if (f.size() < 2 || f[0] != CMD_TELEMETRY) return false;
  const uint8_t *d = f.data() + 2;
  size_t len = f[1];
  if (len < 5) return false;
  t.grid_voltage = u16le(d) / 10.0f;
  t.grid_freq = u16le(d + 2) / 10.0f;
  t.n = d[4];
  size_t off = 5;
  for (uint8_t i = 0; i < t.n && i < 4; i++) {
    if (off + 15 > len) return false;
    const uint8_t *c = d + off;
    t.ch[i].status = c[0];
    t.ch[i].power_w = u16le(c + 1) / 10.0f;
    t.ch[i].pv_voltage = u16le(c + 3) / 10.0f;
    t.ch[i].pv_current = u16le(c + 5) / 100.0f;
    t.ch[i].temperature = static_cast<int16_t>(u16le(c + 7)) / 10.0f;
    t.ch[i].energy_today_raw = u32le(c + 9);
    t.ch[i].warn = c[13];
    t.ch[i].err = c[14];
    off += 15;
  }
  return true;
}

// ---- Device info (reply to CMD_INFO) ----------------------------------------------
// Byte 2 is 0 while grid-connected and non-zero while the output is disconnected (confirmed on hardware).
// The stock firmware reports cloud "isLock" = 1 (the vendor's word for grid-connected) when it is 0.
// hw/sw are versions x10 (stock reports them to the cloud as hw/10.0, sw/10.0).
struct Info { uint8_t proto, type, hw, sw; uint16_t rated_w; bool grid_connected; };
inline bool parse_info(const std::vector<uint8_t> &f, Info &i) {
  if (f.size() < 8 || f[0] != CMD_INFO || f[1] != 6) return false;
  const uint8_t *d = f.data() + 2;
  i.proto = d[0]; i.rated_w = d[1] * 100; i.grid_connected = d[2] == 0; i.type = d[3]; i.hw = d[4]; i.sw = d[5];
  return true;
}

// Last info reply, kept for the vendor info/post message.
inline Info &last_info_ref() { static Info i{}; return i; }
inline bool &last_info_flag() { static bool b = false; return b; }
inline void set_last_info(const Info &i) { last_info_ref() = i; last_info_flag() = true; }
inline const Info &last_info() { return last_info_ref(); }
inline bool last_info_valid() { return last_info_flag(); }

// Chip code (info byte 3) -> name, as the stock firmware maps it.
inline const char *chip_name(uint8_t c) {
  switch (c) {
    case 0x00: return "N32G030";
    case 0x01: case 0x20: return "WL3210C8L7";
    case 0x02: return "N32G455";
    case 0x10: return "ESP32S3";
    case 0x11: return "ESP32C3";
    case 0x12: return "ESB32Mini-H-1";
    case 0x13: return "ESP32C2";
    default: return "unknown";
  }
}

// Channel status byte (same byte the stock app's BLE self-test decodes).
inline uint8_t run_state(uint8_t status) { return status & 0x07; }
inline bool conditions_met(uint8_t status) { return status & 0x08; }
inline bool outputting(uint8_t status) { return status & 0x10; }
// Summary enum for Home Assistant. The vendor's names for run states 0-7 and for the
// individual warning/error numbers are not recoverable, so only the known bits are named.
inline const char *channel_status(const Channel &c) {
  if (c.err) return "Fault";
  if (c.warn) return "Warning";
  if (outputting(c.status)) return "Outputting";
  if (conditions_met(c.status)) return "Ready";
  return "Waiting for grid";
}

// Stock cloud error code from a channel's warning/error bytes.
inline int err_code(uint8_t warn, uint8_t err) {
  if (err) return err <= 0x7F ? err : err - 0x76;
  if (warn) return warn <= 0x7F ? warn + 100 : warn - 0x12;
  return 0;
}

// ---- Request builders ---------------------------------------------------------------
inline std::vector<uint8_t> req_info()      { return encode(CMD_INFO, {0x00}); }
inline std::vector<uint8_t> req_telemetry() { return encode(CMD_TELEMETRY, nullptr, 0); }
// Connect (value 0) or disconnect (value 1) the inverter output. Cloud "inverter-lock" = 1 maps to connect.
inline std::vector<uint8_t> req_grid(bool connected) { return encode(CMD_CONTROL, {CTRL_GRID, (uint8_t) (connected ? 0 : 1), 0x00}); }
inline std::vector<uint8_t> req_restart()   { return encode(CMD_CONTROL, {CTRL_RESTART, 0x01, 0x00}); }
// Stock firmware's "vn-power" handler always sends selector 0x81 (0x01 with bit 7 set), value = requested
// power. What bit 7 means is unknown: it may be "write" (vs read) or "save to the MCU's flash". A
// different selector can be passed to experiment (e.g. 0x01).
inline std::vector<uint8_t> req_power_limit(uint16_t value, uint8_t selector = 0x81) {
  return encode(CMD_POWER_LIMIT, {selector, (uint8_t) (value & 0xFF), (uint8_t) (value >> 8)});
}
inline std::vector<uint8_t> ack_mcu_event(uint8_t flags, uint8_t v) { return encode(CMD_MCU_EVENT, {flags, v}); }

// ---- Factory data ("ptFact") --------------------------------------------------------
// Partition type 0x41 subtype 0x00: primary copy at offset 0, backup ("ptFactBK") at 0x1000.
// 0xEA bytes; u16 at 0xE8 = -(sum of bytes 0..0xE7) & 0xFFFF. (Types 0x40/00 and 0x40/01 are
// staging areas for the inverter MCU firmware images, not configuration.)
constexpr uint8_t FACT_PART_TYPE = 0x41, FACT_PART_SUBTYPE = 0x00;
constexpr size_t FACT_LEN = 0xEA, FACT_BACKUP_OFFSET = 0x1000;

struct FactoryInfo {
  bool valid = false;
  std::string source = "none";   // "primary", "backup" or "none"
  std::string model, device_id, uri, username, password;
};

inline std::string fixed_str(const uint8_t *p, size_t max) {
  size_t n = 0;
  while (n < max && p[n] && p[n] != 0xFF) n++;
  return std::string(reinterpret_cast<const char *>(p), n);
}

inline bool fact_checksum_ok(const uint8_t *b) {
  uint16_t s = 0;
  for (size_t i = 0; i < 0xE8; i++) s = static_cast<uint16_t>(s + b[i]);
  return static_cast<uint16_t>(-s) == static_cast<uint16_t>(b[0xE8] | (b[0xE9] << 8));
}

inline bool parse_factory(const uint8_t *b, size_t n, FactoryInfo &f) {
  if (n < FACT_LEN || !fact_checksum_ok(b)) return false;
  f.model = fixed_str(b + 0x00, 0x14);
  f.device_id = fixed_str(b + 0x14, 0x12);
  f.uri = fixed_str(b + 0x26, 0x80);
  f.username = fixed_str(b + 0xA6, 0x21);
  f.password = fixed_str(b + 0xC7, 0x21);
  f.valid = true;
  return true;
}

// "mqtts://host:port" -> host, port, tls
inline bool parse_uri(const std::string &uri, std::string &host, uint16_t &port, bool &tls) {
  size_t p = uri.find("://");
  if (p == std::string::npos) return false;
  std::string scheme = uri.substr(0, p), rest = uri.substr(p + 3);
  tls = (scheme == "mqtts" || scheme == "ssl" || scheme == "wss");
  size_t slash = rest.find('/');
  if (slash != std::string::npos) rest = rest.substr(0, slash);
  size_t colon = rest.rfind(':');
  if (colon != std::string::npos) {
    host = rest.substr(0, colon);
    port = static_cast<uint16_t>(atoi(rest.c_str() + colon + 1));
  } else {
    host = rest;
    port = tls ? 8883 : 1883;
  }
  return !host.empty() && port != 0;
}

// ---- Stock energy record (NVS namespace "RECORD_SPACE", key "record_key", 24-byte blob) ----
// float lifetime_kwh[4]; uint32 run_seconds (1 s tick); uint16 magic 0x5A10; pad.
constexpr uint16_t RECORD_MAGIC = 0x5A10;
struct StockRecord { bool valid = false; float kwh[4]{}; uint32_t run_seconds = 0; };
inline bool parse_record(const uint8_t *b, size_t n, StockRecord &r) {
  if (n < 0x16) return false;
  if ((b[0x14] | (b[0x15] << 8)) != RECORD_MAGIC) return false;
  for (int i = 0; i < 4; i++) {
    float v; memcpy(&v, b + i * 4, 4);
    r.kwh[i] = std::isfinite(v) && v >= 0 ? v : 0;
  }
  r.run_seconds = u32le(b + 0x10);
  r.valid = true;
  return true;
}

// ---- Energy accounting (same method as the stock firmware) ---------------------------
// The MCU's per-channel u32 counter is Wh since it woke up; the stock firmware adds the
// increase between polls to "today" (Wh) and to a lifetime total (kWh).
struct EnergyStore {
  uint32_t magic = 0;           // ENERGY_MAGIC once initialised
  float total_kwh[4]{};
  float today_wh[4]{};
  uint32_t run_seconds = 0;
  uint16_t day = 0xFFFF;        // year*366+day_of_year (mod 65536) of "today"
};
constexpr uint32_t ENERGY_MAGIC = 0x4D49450Au;

inline EnergyStore &energy() { static EnergyStore e; return e; }

struct EnergyTracker {
  uint32_t last[4]{};
  bool have_last[4]{};
  void update(const Telemetry &t, EnergyStore &s) {
    for (int i = 0; i < t.n && i < 4; i++) {
      uint32_t c = t.ch[i].energy_today_raw;
      uint32_t delta = 0;
      if (have_last[i]) delta = c >= last[i] ? c - last[i] : c;   // counter reset (MCU woke) -> count from 0
      last[i] = c; have_last[i] = true;
      if (delta > 100000) delta = 0;                                 // ignore garbage jumps (>100 kWh)
      s.today_wh[i] += delta;
      s.total_kwh[i] += delta / 1000.0f;
    }
  }
  // MCU woke up: its counters restart from 0, so count the first reading in full.
  void reset_after_sleep() { for (int i = 0; i < 4; i++) { last[i] = 0; have_last[i] = true; } }
};
inline EnergyTracker &tracker() { static EnergyTracker t; return t; }

// ---- Vendor cloud JSON (formats copied from stock firmware v1.7) ------------------------
inline void jnum(std::string &o, const char *key, double v, int decimals, bool comma = true) {
  char b[48];
  if (decimals < 0) snprintf(b, sizeof(b), "\"%s\":%.0f", key, v);
  else snprintf(b, sizeof(b), "\"%s\":%.*f", key, decimals, v);
  o += b; if (comma) o += ',';
}
inline void jstr(std::string &o, const char *key, const std::string &v, bool comma = true) {
  o += '"'; o += key; o += "\":\"";
  for (char c : v) { if (c == '"' || c == '\\') o += '\\'; if ((unsigned char) c >= 0x20) o += c; }
  o += '"'; if (comma) o += ',';
}

// topic /<model>/<deviceId>/data/post : one object per channel
inline std::string build_data_post(const Telemetry &t, const EnergyStore &s) {
  std::string o = "[";
  for (int i = 0; i < t.n && i < 4; i++) {
    const Channel &c = t.ch[i];
    if (i) o += ',';
    o += '{';
    jnum(o, "sort", i + 1, -1);
    jnum(o, "inputVoltage", c.pv_voltage, 1);
    jnum(o, "InputCurrent", c.pv_current, 2);
    jnum(o, "gridVoltage", t.grid_voltage, 1);
    jnum(o, "gridFreq", t.grid_freq, 1);
    jnum(o, "genPower", c.power_w, 1);
    jnum(o, "genPowerToDay", std::floor(s.today_wh[i]), -1);
    jnum(o, "genPowerTotal", s.total_kwh[i], 3);
    jnum(o, "temperature", c.temperature, 1);
    jnum(o, "errCode", err_code(c.warn, c.err), -1);
    jnum(o, "duration", s.run_seconds, -1, false);
    o += '}';
  }
  o += ']';
  return o;
}

// topic /<model>/<deviceId>/info/post
inline std::string build_info_post(const std::string &ssid, const Info &inf, bool info_valid) {
  std::string o = "{";
  jnum(o, "netFirmVer", 1.7, 1);
  if (info_valid) jnum(o, "appFirmVer", inf.sw / 10.0, 1); else o += "\"appFirmVer\":null,";
  jstr(o, "wifiSsid", ssid);
  jnum(o, "wifiIsNormal", 0, -1);
  jnum(o, "isLock", info_valid && inf.grid_connected ? 1 : 0, -1);   // vendor "lock" = grid-connected
  o += "\"board\":[{";
  jstr(o, "name", "net"); jstr(o, "chip", "ESP32C3"); jnum(o, "hdVer", 2.0, 1, false);
  o += "},{";
  jstr(o, "name", "app");
  if (info_valid) { jstr(o, "chip", chip_name(inf.type)); jnum(o, "hdVer", inf.hw / 10.0, 1, false); }
  else o += "\"chip\":null,\"hdVer\":null";
  o += "}]}";
  return o;
}

// Commands from the vendor app: {"id":"inverter-lock","value":1}, {"id":"vn-restart",...},
// {"id":"vn-power","value":800}. Minimal parser for exactly this shape.
inline bool parse_vendor_cmd(const std::string &js, std::string &id, double &value) {
  size_t k = js.find("\"id\"");
  if (k == std::string::npos) return false;
  size_t q1 = js.find('"', js.find(':', k) + 1);
  size_t q2 = q1 == std::string::npos ? q1 : js.find('"', q1 + 1);
  if (q2 == std::string::npos) return false;
  id = js.substr(q1 + 1, q2 - q1 - 1);
  value = 0;
  size_t v = js.find("\"value\"");
  if (v != std::string::npos) {
    size_t c = js.find(':', v);
    if (c != std::string::npos) {
      const char *p = js.c_str() + c + 1;
      while (*p == ' ' || *p == '"') p++;
      value = atof(p);
    }
  }
  return true;
}

// ---- Microgrid frequency response (power-frequency droop) -----------------------------
// A Victron Multi/Quattro raises the AC frequency (towards ~53 Hz) when it wants AC-coupled PV
// to back off. Curve (defaults in brackets):
//   f <  f_start (50.2)            : p_max (full power; anything under 50 Hz included)
//   f == f_start                   : p_max - step_w (200 W) immediately
//   f_start .. f_min (52.8)        : falls from (p_max - step_w) to p_min (100 W) along
//                                    (1 - x)^shape, x = position in the band. shape > 1 drops
//                                    fast at first (2 = quadratic); shape = 1 is linear
//   f_min .. f_off (53.0)          : p_min
//   f >= f_off                     : 0 (the caller disconnects the output)
struct DroopCurve { float f_start, f_min, f_off, step_w, p_min, shape; };
inline float droop_limit(float f, float p_max, const DroopCurve &c) {
  if (!std::isfinite(f) || !(c.f_min > c.f_start) || !(c.f_off >= c.f_min)) return p_max;
  constexpr float eps = 0.005f;   // frequency arrives in 0.1 Hz steps; avoid float edge effects
  if (f < c.f_start - eps) return p_max;
  if (f >= c.f_off - eps) return 0.0f;
  const float p_min = std::min(c.p_min, p_max);
  if (f >= c.f_min - eps) return p_min;
  const float p1 = std::max(p_max - c.step_w, p_min);
  const float x = (f - c.f_start) / (c.f_min - c.f_start);
  return p_min + (p1 - p_min) * std::pow(1.0f - x, c.shape > 0 ? c.shape : 1.0f);
}

// Decide whether a new power-limit value is worth sending. Avoids a UART write every second for
// tiny changes (the MCU may store the limit in its own flash). Always sends the first value,
// 0 W, and a return to full power.
struct LimitState { int last_sent = -1; };
inline LimitState &limit_state() { static LimitState s; return s; }
inline bool limit_should_send(int target, int p_max, int min_step) {
  const int last = limit_state().last_sent;
  if (last < 0) return true;
  if (target == last) return false;
  if (target == 0 || target >= p_max) return true;
  return std::abs(target - last) >= min_step;
}
inline void limit_mark_sent(int w) { limit_state().last_sent = w; }

// Single decoder instance (ESPHome declares globals before includes, so a custom-typed
// `globals:` entry can't see this namespace; use this accessor instead).
inline Decoder &decoder() { static Decoder d; return d; }

// Write a frame to any ESPHome UART component (UARTComponent::write_array takes ptr+len).
// id(uart_inv) yields a pointer to the component; the reference overload is for tests.
template<typename U> inline void send(U *uart, const std::vector<uint8_t> &f) {
  uart->write_array(f.data(), f.size());
}
template<typename U> inline void send(U &uart, const std::vector<uint8_t> &f) {
  uart.write_array(f.data(), f.size());
}

}  // namespace microinv

// ---- On-device only: cancel bootloader rollback ------------------------------------
// Marks the running ESPHome image as valid so a stock bootloader built with app-rollback
// enabled does not revert to the vendor firmware on the next reset. Harmless otherwise.
#ifdef ESP_PLATFORM
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "nvs.h"
#include "esp_log.h"
#include "esphome/core/preferences.h"
inline void microinv_mark_app_valid() {
  esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
  ESP_LOGI("microinv", "mark app valid: %s", esp_err_to_name(err));
}

namespace microinv {

// Read ptFact (primary, then backup). Read-only: nothing here writes to flash.
inline FactoryInfo &factory() { static FactoryInfo f; return f; }
inline bool read_factory(FactoryInfo &f) {
  const esp_partition_t *p = esp_partition_find_first((esp_partition_type_t) FACT_PART_TYPE,
                                                      (esp_partition_subtype_t) FACT_PART_SUBTYPE, nullptr);
  if (p == nullptr) { ESP_LOGW("microinv", "ptFact partition (0x41/0x00) not found"); return false; }
  uint8_t buf[FACT_LEN];
  const size_t offs[2] = {0, FACT_BACKUP_OFFSET};
  const char *names[2] = {"primary", "backup"};
  for (int k = 0; k < 2; k++) {
    if (offs[k] + FACT_LEN > p->size) continue;
    if (esp_partition_read(p, offs[k], buf, FACT_LEN) == ESP_OK && parse_factory(buf, FACT_LEN, f)) {
      f.source = names[k];
      ESP_LOGI("microinv", "ptFact (%s): model=%s id=%s uri=%s", names[k], f.model.c_str(), f.device_id.c_str(), f.uri.c_str());
      return true;
    }
  }
  ESP_LOGW("microinv", "ptFact checksum invalid in both copies");
  return false;
}

inline StockRecord &stock_record() { static StockRecord r; return r; }
inline bool read_stock_record(StockRecord &r) {
  nvs_handle_t h;
  if (nvs_open("RECORD_SPACE", NVS_READONLY, &h) != ESP_OK) return false;
  uint8_t buf[24] = {0};
  size_t len = sizeof(buf);
  esp_err_t err = nvs_get_blob(h, "record_key", buf, &len);
  nvs_close(h);
  return err == ESP_OK && parse_record(buf, len, r);
}

// Energy totals persisted in ESPHome's own preferences (NVS namespace "esphome").
// First boot after replacing the stock firmware: seeded from the stock RECORD_SPACE totals.
inline esphome::ESPPreferenceObject &energy_pref() {
  static esphome::ESPPreferenceObject p = esphome::global_preferences->make_preference<EnergyStore>(ENERGY_MAGIC);
  return p;
}
inline void load_energy() {
  EnergyStore s;
  if (energy_pref().load(&s) && s.magic == ENERGY_MAGIC) { energy() = s; return; }
  EnergyStore n;
  n.magic = ENERGY_MAGIC;
  const StockRecord &r = stock_record();
  if (r.valid) {
    for (int i = 0; i < 4; i++) n.total_kwh[i] = r.kwh[i];
    n.run_seconds = r.run_seconds;
    ESP_LOGI("microinv", "energy totals seeded from stock record");
  }
  energy() = n;
}
inline void save_energy() { energy().magic = ENERGY_MAGIC; energy_pref().save(&energy()); }

// Compact partition table: "nvs 9000/24K, ota_0* 20000/1792K, ..." (* = running)
inline std::string partition_summary(uint32_t &ota_slot_bytes) {
  std::string out;
  ota_slot_bytes = 0;
  const esp_partition_t *running = esp_ota_get_running_partition();
  esp_partition_iterator_t it = esp_partition_find(ESP_PARTITION_TYPE_ANY, ESP_PARTITION_SUBTYPE_ANY, nullptr);
  while (it != nullptr) {
    const esp_partition_t *p = esp_partition_get(it);
    char b[64];
    snprintf(b, sizeof(b), "%s%s%s %lx/%luK", out.empty() ? "" : ", ", p->label, p == running ? "*" : "",
             (unsigned long) p->address, (unsigned long) (p->size / 1024));
    out += b;
    if (p == running) ota_slot_bytes = p->size;
    it = esp_partition_next(it);
  }
  esp_partition_iterator_release(it);
  return out;
}

}  // namespace microinv
#endif
