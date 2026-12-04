// MedAlert pill box - ESP32 firmware
//
// At dose time the server publishes command/dose. The box blinks and buzzes until the patient
// presses Taken, then opens the lid of each compartment in turn, shows how many pills to take,
// and waits for Taken again. On event/status it sends "started" once when that first press
// stops the alarm, then ONE final status when the dose ends: taken, or missed with a reason.
//
// MQTT (contract: Backend repo docs/mqtt-spec.md, owned by Martin). Every topic starts with
// medalert/<BOX_ID>/ (BOX_ID in secrets.h, also our client id). Every message we send has "sentAt".
//   sub command/dose         {"eventId":101,"scheduledAt":"...Z","deadlineAt":"...Z",
//                             "actions":[{"compartment":3,"quantity":2}]}   compartment 1-6 = A-F
//   sub command/dose/cancel  {"eventId":101,"reason":"missed"}   ends that dose if it is running
//   sub command/lids         {"action":"open"|"close","compartments":[1,3,5],"sentAt":"...Z"}  Ignored during
//                            a dose, in manual mode, and when sentAt is over LIDS_MAX_AGE_S old or the clock
//                            is unknown: the broker still delivers lid commands queued while we were offline.
//   pub event/status         {"eventId":101,"status":"started"}   patient pressed Taken to stop the alarm
//                            {"eventId":101,"status":"taken"} or {"eventId":101,"status":"missed","reason":...}
//                            reason: "timeout"   = safe window ran out while the box waited,
//                                    "late"      = command arrived after deadlineAt, no lid opened
//                                    "power"     = the box was off when the window ran out
//                                    "cancelled" = command/dose/cancel arrived
//   pub state/online         retained: {"online":true} on connect, {"online":false} as Last Will
//   pub state/fault          retained: {"active":true,"since":"...Z"} Failed button pressed: motors off,
//                                    lids are opened by hand, reminders/LCD/buzzer/Taken keep working.
//                            {"active":false}  Failed button held 3 s: motors back on.
//                            Sent again on every connect, so the broker always holds the current value.
//   sub dev/taken            any payload = a Taken press (test only)
//   sub dev/motion           "open rest close sweepMs returnMs settleMs [closeMs [stayOpen 0|1]]",
//                            e.g. "172 65 31 500 500 200 500 1"; sweepMs = open sweep, closeMs defaults to sweepMs
//                            (test only, back to the LID_* / *_MS defaults on restart)
//   The retained `schedule` topic is not subscribed: the box has no use for it yet.
//
// Serial test protocol (USB, 115200 baud, one command per line):
//   PC -> ESP32:  PING                                         -> PONG
//   PC -> ESP32:  DISPENSE <eventid> <compartment> <quantity>  -> OK <eventid> when the lid opens
//                                                              or ERR <eventid> <reason>
//   On boot the ESP32 prints READY. Lines starting with "# " are log lines; skip them.
//   ERR reasons: bad_command, unknown_command, too_long, bad_compartment,
//                bad_quantity, not_wired, busy
//
// Broker login lives in include/secrets.h (git-ignored, copy secrets.example.h).
// Wi-Fi comes from the app over Bluetooth (see "Wi-Fi setup" below) and is kept in flash.

#include <Arduino.h>
#include <WiFi.h>
#include <time.h>
#include <LiquidCrystal.h>
#include <ESP32Servo.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <Wire.h>
#include <esp_sntp.h>
#include "mqtt_client.h"
#include <NimBLEDevice.h>
#include "secrets.h"
#include "ca_cert.h"

// ---------------- Logging ----------------
#define LOG(...) do { Serial.print("# "); Serial.printf(__VA_ARGS__); Serial.println(); } while (0)

// ---------------- Pins ----------------
LiquidCrystal lcd(19, 23, 18, 32, 33, 25); // RS, E, D4, D5, D6, D7

const int R = 14, G = 26, B = 27, BUZ = 4;
const int TAKEN_BUTTON = 34;  // input only, needs an external pull-up; pressed = LOW
const int FAILED_BUTTON = 35; // same: input only, external 10k pull-up to 3.3 V; pressed = LOW
// RTC: DS3231, I2C address 0x68, on 3V3 (fine for this chip). 21/22, the usual I2C pins, drive servos D and E.
// 15 and 5 are strapping pins, but both want to be high at boot, which the I2C pull-ups give them.
const int RTC_SDA = 15, RTC_SCL = 5;
const uint8_t RTC_ADDR = 0x68;

// Compartments A-F are numbered 1-6. -1 = servo not wired yet.
const int NUM_COMPARTMENTS = 6;
// 2 is a strapping pin, but a servo input doesn't pull it high, so boot is fine.
// It also drives the on-board LED, which will glow faintly; 5 and 15 were avoided
// because they pulse at boot and would twitch the servo.
// Wired pins: A = 13, B = 16, C = 17, D = 21, E = 22, F = 2. All six connected.
const int SERVO_PINS[NUM_COMPARTMENTS] = {13, 16, 17, 21, 22, 2};

// PWM channels (kept away from the ones ESP32Servo uses)
const int CH_R = 10, CH_G = 11, CH_B = 12, CH_BUZ = 14;

// ---------------- Tuning ----------------
// Angles from Svilen's model; tune on the real box, stay short of any hard stop.
// The servo only flicks: open -> straight back to rest lets the lid pop open, and on Taken
// a short turn past rest (LID_CLOSE) pulls the string to close it, then back to rest.
// Current values were tuned live on the box with the demo's sliders; keep demo_server.py's MOTION the same.
const int LID_REST = 65;
const int LID_OPEN = 172;
const int LID_CLOSE = 31;        // below rest: pulls the string the other way to shut the lid
const int SWEEP_MS = 500;        // slow sweep, so the lid isn't slammed
const int RETURN_MS = 500;       // sweep back to rest after opening (a straight jump was too violent)
const int SETTLE_MS = 200;       // push a little longer, then release even if it stalled
const int MAX_QUANTITY = 10;     // also in kiosk.py, kiosk/index.html, fake_esp32.py
const uint32_t FIX_HOLD_MS = 3000;  // hold Failed this long (in manual mode) to turn the motors back on
const long LIDS_MAX_AGE_S = 30;     // older command/lids = queued while offline; dropped, so no lid opens by itself

// ---------------- Doses ----------------
struct Action { int compartment, quantity; };
struct Dose {
  long eventid;
  bool fromMqtt;            // only MQTT doses report on event/status
  time_t deadline;          // 0 = no late check
  int count;
  Action actions[NUM_COMPARTMENTS];
  bool taken[NUM_COMPARTMENTS];   // per action, filled in as the patient presses Taken
};

QueueHandle_t doseQueue;    // MQTT task and serial -> loop()
Dose cur;
int curStep = -1;           // index into cur.actions of the open lid, -1 = idle
bool ringing = false;       // dose received, alarm on, no lid opened yet (MQTT doses only)

// Last 16 handled eventids, kept in flash so a re-sent command after a restart doesn't open a lid again.
long seenIds[16];
int seenCount = 0;

Servo servos[NUM_COMPARTMENTS];
int lidPos[NUM_COMPARTMENTS];

// Manual mode: the lid mechanism failed, so no servo moves; the patient opens lids by hand.
// Kept in flash, so a fault that resets the ESP32 doesn't quietly switch the motors back on.
volatile bool manualMode = false;
time_t faultSince = 0;              // when manual mode started (kept in flash); 0 = not known yet
volatile bool sendFault = false;    // state/fault must go out (press, hold, or a new connection)
Preferences prefs;

esp_mqtt_client_handle_t mqtt = nullptr;
#define TOPIC(t) "medalert/" BOX_ID "/" t
#define T_DOSE TOPIC("command/dose")
#define T_CANCEL TOPIC("command/dose/cancel")
#define T_LIDS TOPIC("command/lids")
#define T_STATUS TOPIC("event/status")
#define T_ONLINE TOPIC("state/online")
#define T_FAULT TOPIC("state/fault")
#define T_DEV_TAKEN TOPIC("dev/taken")
#define T_DEV_MOTION TOPIC("dev/motion")
volatile long cancelReq = 0;        // eventId from command/dose/cancel, handled in loop()
// shortcut: dev/taken acts as a remote Taken press for testing; the spec says only test builds may
// subscribe (the broker ACL should block dev/ in production), or anyone could mark a dose as taken.
volatile bool remoteTaken = false;   // set by the MQTT task, handled in loop()
// The whole lid motion; dev/motion can change it (same shortcut as above).
// stayOpen: after opening the horn stays at `open` instead of returning to rest (resets to false on restart).
// sweepMs = open sweep, closeMs = close sweep (pull and back to rest).
struct Motion { int open, rest, close, sweepMs, returnMs, settleMs, closeMs; bool stayOpen; };
Motion motion = {LID_OPEN, LID_REST, LID_CLOSE, SWEEP_MS, RETURN_MS, SETTLE_MS, SWEEP_MS, false};
Motion newMotion;                     // written by the MQTT task, copied in loop() so a move never sees half of it
volatile bool motionPending = false;
// command/lids open / close: bit i = compartment i+1. Set by the MQTT task, cleared by loop() after the moves.
volatile uint8_t lidOpenReq = 0, lidCloseReq = 0;

// Same limits as demo_server.py. rest < open keeps the open turn going the right way; close can be on
// either side of rest (whichever way the string needs pulling).
bool motionOk(const Motion &m) {
  return 0 <= m.close && m.close <= 180 && m.rest < m.open && m.open <= 180   // servo range; mind the lid's hard stop when tuning
      && 50 <= m.sweepMs && m.sweepMs <= 3000 && 50 <= m.returnMs && m.returnMs <= 3000
      && 50 <= m.closeMs && m.closeMs <= 3000
      && 0 <= m.settleMs && m.settleMs <= 1000;
}

const size_t MAX_LINE_LEN = 64;
char lineBuf[MAX_LINE_LEN + 1];
size_t lineLen = 0;
bool lineOverflow = false;

// ---------------- Hardware helpers ----------------
void setColor(int r, int g, int b) {   // 0-255
  ledcWrite(CH_R, r);
  ledcWrite(CH_G, g);
  ledcWrite(CH_B, b);
}

void beep(int ms) {
  ledcWriteTone(CH_BUZ, 2000);
  delay(ms);
  ledcWriteTone(CH_BUZ, 0);
}

void showStatus(const char *line1, const char *line2) {
  lcd.clear();
  lcd.setCursor(0, 0); lcd.print(line1);
  lcd.setCursor(0, 1); lcd.print(line2);
}

// Sweep one lid slowly to `to`, then stop the pulses so the servo goes limp
// (no holding current, and a hand on the lid can't fight it).
// limp=false keeps it powered for a move that follows straight away: going limp in between
// lets the string drag the horn off, and the next move then snaps it back (the jerk).
void moveLid(int idx, int to, bool limp, int sweepMs) {
  int from = lidPos[idx];
  int steps = abs(to - from);
  for (int i = 1; i <= steps; i++) {
    servos[idx].write(from + (to > from ? i : -i));
    delay(sweepMs / steps);
  }
  servos[idx].write(to);
  delay(motion.settleMs);
  if (limp) servos[idx].release();
  lidPos[idx] = to;
}

// Pop a lid open. Normally the horn goes back to rest (the lid stays popped open by itself);
// with motion.stayOpen it stays at `open`, limp. closeLid() sweeps from wherever it is.
void openLid(int idx) {
  if (motion.stayOpen) { moveLid(idx, motion.open, true, motion.sweepMs); return; }
  moveLid(idx, motion.open, false, motion.sweepMs);
  moveLid(idx, motion.rest, true, motion.returnMs);   // back quickly
}


// Debounced press of the Taken button (true once per press).
bool takenPressed() {
  static int last = HIGH;
  static uint32_t lastChange = 0;
  int now = digitalRead(TAKEN_BUTTON);
  if (now != last && millis() - lastChange > 50) {
    lastChange = millis();
    last = now;
    return now == LOW;
  }
  return false;
}

// Failed button: a press switches to manual mode; in manual mode, holding it FIX_HOLD_MS
// switches back. Only a press that starts in manual mode counts, so the press that entered
// manual mode can't leave it again by being held.
void enterManual();
void leaveManual();
void pollFailedButton() {
  static int last = HIGH;
  static uint32_t lastChange = 0, downAt = 0;
  static bool holding = false;
  int now = digitalRead(FAILED_BUTTON);
  if (now != last && millis() - lastChange > 50) {
    lastChange = millis();
    last = now;
    if (now == LOW && !manualMode) enterManual();
    else if (now == LOW) { downAt = millis(); holding = true; }
    else holding = false;
  }
  if (holding && millis() - downAt >= FIX_HOLD_MS) { holding = false; leaveManual(); }
}

// ---------------- Time ----------------
bool timeValid() { return time(nullptr) > 1700000000; }  // NTP has synced

void isoAt(time_t when, char *out, size_t len) {
  struct tm t;
  gmtime_r(&when, &t);
  strftime(out, len, "%Y-%m-%dT%H:%M:%SZ", &t);
}

void isoNow(char *out, size_t len) { isoAt(time(nullptr), out, len); }

// ---------------- RTC ----------------
// The ESP32 forgets the time on every power cut; the RTC has a coin cell and keeps counting.
// At boot we copy RTC -> ESP32 clock; whenever NTP syncs we copy ESP32 clock -> RTC (fixes drift).
// The RTC stores each number as BCD: 0x59 means 59 (one hex digit per decimal digit).
uint8_t bcdToDec(uint8_t b) { return (b >> 4) * 10 + (b & 0x0F); }
uint8_t decToBcd(uint8_t d) { return ((d / 10) << 4) | (d % 10); }

// True if the RTC answered with a real time (not "never set" / dead battery).
bool rtcToSystem() {
  Wire.beginTransmission(RTC_ADDR);
  Wire.write(0);                                  // start reading at register 0 (seconds)
  if (Wire.endTransmission() != 0 || Wire.requestFrom(RTC_ADDR, (uint8_t)7) != 7) return false;
  uint8_t r[7];
  for (int i = 0; i < 7; i++) r[i] = Wire.read();
  struct tm t = {};
  t.tm_sec = bcdToDec(r[0] & 0x7F);               // bit 7 = "clock halted" on a DS1307
  t.tm_min = bcdToDec(r[1]);
  t.tm_hour = bcdToDec(r[2] & 0x3F);              // we always write 24-hour mode
  t.tm_mday = bcdToDec(r[4]);                     // r[3] = weekday, not needed
  t.tm_mon = bcdToDec(r[5] & 0x1F) - 1;           // bit 7 = century flag on a DS3231
  t.tm_year = bcdToDec(r[6]) + 100;               // RTC year 26 = 2026; tm_year counts from 1900
  time_t now = mktime(&t);                        // UTC, like parseIso
  if (now < 1700000000) return false;             // same test as timeValid()
  struct timeval tv = {now, 0};
  settimeofday(&tv, nullptr);
  return true;
}

void systemToRtc() {
  time_t now = time(nullptr);
  struct tm t;
  gmtime_r(&now, &t);
  Wire.beginTransmission(RTC_ADDR);
  Wire.write(0);                                  // start writing at register 0
  Wire.write(decToBcd(t.tm_sec));                 // also clears the DS1307 "halted" bit
  Wire.write(decToBcd(t.tm_min));
  Wire.write(decToBcd(t.tm_hour));
  Wire.write(decToBcd(t.tm_wday + 1));
  Wire.write(decToBcd(t.tm_mday));
  Wire.write(decToBcd(t.tm_mon + 1));
  Wire.write(decToBcd(t.tm_year - 100));
  if (Wire.endTransmission() == 0) LOG("rtc set from ntp");
  else LOG("rtc write failed");
}

// NTP calls this from its own task (about once an hour); loop() does the I2C write.
volatile bool ntpSynced = false;
void onNtpSync(struct timeval *) { ntpSynced = true; }

// "2026-11-10T08:00:00Z" -> epoch seconds (TZ is UTC, set by configTime). 0 if unparseable.
time_t parseIso(const char *s) {
  struct tm t = {};
  if (s == nullptr || sscanf(s, "%d-%d-%dT%d:%d:%d", &t.tm_year, &t.tm_mon, &t.tm_mday,
                             &t.tm_hour, &t.tm_min, &t.tm_sec) != 6) return 0;
  t.tm_year -= 1900;
  t.tm_mon -= 1;
  return mktime(&t);
}

// ---------------- MQTT ----------------
// "started" once per dose (first Taken press), then "taken" or "missed" (with reason) when it ends.
void publishStatus(long eventId, const char *status, const char *reason) {
  if (mqtt == nullptr) { LOG("no mqtt, %s for %ld not sent", status, eventId); return; }
  char ts[25], msg[160];
  isoNow(ts, sizeof(ts));
  if (reason) snprintf(msg, sizeof(msg), "{\"eventId\":%ld,\"status\":\"%s\",\"reason\":\"%s\",\"sentAt\":\"%s\"}",
                       eventId, status, reason, ts);
  else snprintf(msg, sizeof(msg), "{\"eventId\":%ld,\"status\":\"%s\",\"sentAt\":\"%s\"}", eventId, status, ts);
  // shortcut: esp-mqtt drops a stored QoS 1 message after ~30 s offline; the backend then marks the dose missed itself.
  esp_mqtt_client_enqueue(mqtt, T_STATUS, msg, 0, 1, 0, true);
  LOG("pub " T_STATUS " %s", msg);
}

// Retained, so a restarted backend still sees the current state. Runs in loop() (it writes flash).
void publishFault() {
  char ts[25], since[25], msg[112];
  isoNow(ts, sizeof(ts));
  if (manualMode) {
    // Pressed while the clock was unknown: `since` becomes the first moment the clock is known.
    if (faultSince == 0) { faultSince = time(nullptr); prefs.putLong64("faultSince", faultSince); }
    isoAt(faultSince, since, sizeof(since));
    snprintf(msg, sizeof(msg), "{\"active\":true,\"since\":\"%s\",\"sentAt\":\"%s\"}", since, ts);
  } else {
    snprintf(msg, sizeof(msg), "{\"active\":false,\"sentAt\":\"%s\"}", ts);
  }
  esp_mqtt_client_enqueue(mqtt, T_FAULT, msg, 0, 1, 1, true);
  LOG("pub " T_FAULT " %s", msg);
}

// Runs in the MQTT task: validate and queue only, loop() moves the servos.
void handleDispenseJson(const char *data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len)) { LOG("dispense: bad json"); return; }

  Dose d = {};
  d.fromMqtt = true;
  if (!doc["eventId"].is<long>()) { LOG("dispense: no numeric eventId"); return; }
  d.eventid = doc["eventId"];

  JsonArray actions = doc["actions"];
  if (actions.isNull() || actions.size() < 1 || actions.size() > NUM_COMPARTMENTS) {
    LOG("dispense %ld: bad actions", d.eventid); return;
  }
  for (JsonObject a : actions) {
    int comp = a["compartment"] | 0;
    int qty = a["quantity"] | 0;
    if (comp < 1 || comp > NUM_COMPARTMENTS || SERVO_PINS[comp - 1] < 0) {
      LOG("dispense %ld: bad compartment %d", d.eventid, comp); return;
    }
    if (qty < 1 || qty > MAX_QUANTITY) {
      LOG("dispense %ld: bad quantity %d", d.eventid, qty); return;
    }
    d.actions[d.count++] = {comp, qty};
  }

  d.deadline = parseIso(doc["deadlineAt"].as<const char *>());
  if (d.deadline == 0) { LOG("dispense %ld: bad deadlineAt", d.eventid); return; }

  if (xQueueSend(doseQueue, &d, 0) != pdTRUE) LOG("dispense %ld: queue full", d.eventid);
}

// [1,3,5] -> bitmask, 0 if anything is wrong.
uint8_t parseCompartments(JsonArray comps) {
  if (comps.isNull() || comps.size() < 1) return 0;
  uint8_t mask = 0;
  for (JsonVariant v : comps) {
    int c = v | 0;
    if (c < 1 || c > NUM_COMPARTMENTS || SERVO_PINS[c - 1] < 0) return 0;
    mask |= 1 << (c - 1);
  }
  return mask;
}

// {"action":"open","compartments":[1,3,5]}. Runs in the MQTT task; refused while the previous
// request is still being moved.
void handleLids(const char *data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len)) { LOG("lids: bad json"); return; }
  const char *action = doc["action"] | "";
  bool open = strcmp(action, "open") == 0;
  if (!open && strcmp(action, "close") != 0) { LOG("lids: bad action '%s'", action); return; }
  // EMQX queues even QoS 0 messages for our persistent session, so a reconnect delivers every lid command
  // sent while we were away. Unknown clock = can't tell old from new, so refuse rather than risk a move.
  if (!timeValid()) { LOG("lids: clock unknown, refused"); return; }
  time_t sent = parseIso(doc["sentAt"].as<const char *>());
  long age = (long)(time(nullptr) - sent);
  if (sent == 0 || age > LIDS_MAX_AGE_S || age < -LIDS_MAX_AGE_S) { LOG("lids: stale or no sentAt (age %ld s), refused", age); return; }
  uint8_t mask = parseCompartments(doc["compartments"]);
  if (mask == 0) LOG("lids: bad compartments");
  else if (lidOpenReq || lidCloseReq) LOG("lids: busy, refused");
  else if (open) lidOpenReq = mask;
  else lidCloseReq = mask;
}

// {"eventId":101,"reason":"missed"}: loop() ends that dose if it is the one running.
void handleCancel(const char *data, int len) {
  JsonDocument doc;
  if (deserializeJson(doc, data, len) || !doc["eventId"].is<long>()) { LOG("cancel: bad payload"); return; }
  cancelReq = doc["eventId"];
}

bool topicIs(esp_mqtt_event_handle_t e, const char *t) {
  return e->topic_len == (int)strlen(t) && strncmp(e->topic, t, e->topic_len) == 0;
}

void onMqttEvent(void *, esp_event_base_t, int32_t id, void *data) {
  esp_mqtt_event_handle_t e = (esp_mqtt_event_handle_t)data;
  switch ((esp_mqtt_event_id_t)id) {
    case MQTT_EVENT_CONNECTED: {
      LOG("mqtt connected (session present: %d)", e->session_present);
      char ts[25], msg[64];
      isoNow(ts, sizeof(ts));
      snprintf(msg, sizeof(msg), "{\"online\":true,\"sentAt\":\"%s\"}", ts);
      esp_mqtt_client_publish(mqtt, T_ONLINE, msg, 0, 1, 1);
      sendFault = true;   // loop() re-publishes the fault state, so the retained value is always current
      esp_mqtt_client_subscribe(mqtt, T_DOSE, 1);
      esp_mqtt_client_subscribe(mqtt, T_CANCEL, 1);
      esp_mqtt_client_subscribe(mqtt, T_LIDS, 0);         // QoS 0: no stale moves after a reconnect
      esp_mqtt_client_subscribe(mqtt, T_DEV_TAKEN, 0);    // QoS 0: no stale presses after a reconnect
      esp_mqtt_client_subscribe(mqtt, T_DEV_MOTION, 1);
      break;
    }
    case MQTT_EVENT_DISCONNECTED:
      LOG("mqtt disconnected");
      break;
    case MQTT_EVENT_DATA:
      if (topicIs(e, T_DOSE)) {
        if (e->data_len != e->total_data_len) LOG("dispense: message too big, dropped");
        else handleDispenseJson(e->data, e->data_len);
      } else if (topicIs(e, T_CANCEL)) {
        handleCancel(e->data, e->data_len);
      } else if (topicIs(e, T_LIDS)) {
        handleLids(e->data, e->data_len);
      } else if (topicIs(e, T_DEV_TAKEN)) {
        remoteTaken = true;
      } else if (topicIs(e, T_DEV_MOTION)) {
        char buf[48] = {};   // payload is not null-terminated
        memcpy(buf, e->data, e->data_len < 47 ? e->data_len : 47);
        Motion m;
        int stay = 0;   // 7th and 8th numbers are optional, so the old 6-number message still works
        int n = sscanf(buf, "%d %d %d %d %d %d %d %d", &m.open, &m.rest, &m.close,
                       &m.sweepMs, &m.returnMs, &m.settleMs, &m.closeMs, &stay);
        if (n == 6) m.closeMs = m.sweepMs;
        if (!motionPending && n >= 6 && (stay == 0 || stay == 1) && motionOk(m)) {
          m.stayOpen = stay == 1;
          newMotion = m;
          motionPending = true;
        } else LOG("motion '%s' refused", buf);
      }
      break;
    case MQTT_EVENT_ERROR:
      LOG("mqtt error");
      break;
    default:
      break;
  }
}

void startMqtt() {
  esp_mqtt_client_config_t cfg = {};
  cfg.uri = MQTT_URI;
  cfg.client_id = BOX_ID;
  cfg.username = MQTT_USER;
  cfg.password = MQTT_PASSWORD;
  cfg.cert_pem = CA_CERT;
  cfg.disable_clean_session = 1;          // broker keeps commands sent while we're offline
  cfg.keepalive = 30;
  cfg.lwt_topic = T_ONLINE;
  cfg.lwt_msg = "{\"online\":false}";
  cfg.lwt_qos = 1;
  cfg.lwt_retain = 1;
  mqtt = esp_mqtt_client_init(&cfg);
  esp_mqtt_client_register_event(mqtt, MQTT_EVENT_ANY, onMqttEvent, nullptr);
  esp_mqtt_client_start(mqtt);            // reconnects by itself from here on
}

// ---------------- Wi-Fi setup over Bluetooth ----------------
// Runs instead of normal start-up when no Wi-Fi is saved, or when Taken is held at power-on.
// The box advertises as "MedAlert-<BOX_ID>" with SETUP_SERVICE. The app writes
// {"ssid":"...","pass":"..."} to SETUP_WIFI and watches SETUP_STATUS:
//   idle -> connecting -> ok     (saved; the box restarts into normal mode, which also frees Bluetooth's RAM)
//                      -> failed (bad JSON, wrong password or network not found; the app may try again)
// shortcut: the password crosses Bluetooth unencrypted and any phone nearby can connect while setup mode
// runs; upgrade to a pairing PIN shown on the LCD (or Espressif's provisioning protocol) before real users.
#define SETUP_SERVICE "4d454400-0001-4c1e-9e5a-6d6564616c72"
#define SETUP_WIFI    "4d454400-0002-4c1e-9e5a-6d6564616c72"
#define SETUP_STATUS  "4d454400-0003-4c1e-9e5a-6d6564616c72"
const uint32_t SETUP_CONNECT_MS = 15000;     // how long one Wi-Fi attempt may take
const uint32_t SETUP_TIMEOUT_MS = 300000;    // Taken-held setup gives up after 5 min and keeps the old Wi-Fi

NimBLECharacteristic *setupStatus;
char setupBuf[160];                  // the JSON the app wrote; copied in the Bluetooth task
volatile bool setupReceived = false; // set by the Bluetooth task, cleared once the attempt is over

class SetupWifiWrite : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *c, NimBLEConnInfo &) override {
    if (setupReceived) return;       // still trying the previous one
    NimBLEAttValue v = c->getValue();
    size_t n = v.length() < sizeof(setupBuf) - 1 ? v.length() : sizeof(setupBuf) - 1;
    memcpy(setupBuf, v.data(), n);
    setupBuf[n] = '\0';
    setupReceived = true;
  }
};

// Phone connect/disconnect, shown on the LCD so setup can be followed without a serial cable.
// Set by the Bluetooth task, shown by the setup loop. 1 = connected, 2 = disconnected (reason in bleReason).
volatile int bleEvent = 0;
volatile int bleReason = 0;   // NimBLE code: 0x213 = phone hung up, 0x208 = link timed out, 0x23e = connect failed

class SetupServerEvents : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *, NimBLEConnInfo &) override { bleEvent = 1; }
  void onDisconnect(NimBLEServer *, NimBLEConnInfo &, int reason) override { bleReason = reason; bleEvent = 2; }
};

void setSetupStatus(const char *s) {
  setupStatus->setValue(s);
  setupStatus->notify();
  LOG("wifi setup: %s", s);
}

// Never returns: restarts once the new Wi-Fi works (or after the timeout, if old Wi-Fi exists).
void runWifiSetup(bool haveOldWifi) {
  setColor(80, 0, 80);   // purple = setup mode
  showStatus("Wi-Fi setup", "Open the app");
  NimBLEDevice::init("MedAlert-" BOX_ID);
  NimBLEServer *server = NimBLEDevice::createServer();
  server->setCallbacks(new SetupServerEvents());
  NimBLEService *svc = server->createService(SETUP_SERVICE);
  svc->createCharacteristic(SETUP_WIFI, NIMBLE_PROPERTY::WRITE)->setCallbacks(new SetupWifiWrite());
  setupStatus = svc->createCharacteristic(SETUP_STATUS, NIMBLE_PROPERTY::READ | NIMBLE_PROPERTY::NOTIFY);
  setupStatus->setValue("idle");
  svc->start();
  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->addServiceUUID(SETUP_SERVICE);
  adv->enableScanResponse(true);     // 128-bit UUID + name don't fit in one 31-byte packet
  adv->setName("MedAlert-" BOX_ID);
  adv->start();                      // the server advertises again by itself after a disconnect
  LOG("wifi setup: advertising as MedAlert-" BOX_ID);

  // No WiFi.mode() here: Wi-Fi stays off (radio free for Bluetooth) until there is something to try; WiFi.begin() turns it on.
  uint32_t start = millis();
  while (true) {
    if (haveOldWifi && millis() - start > SETUP_TIMEOUT_MS) { LOG("wifi setup: timeout, keeping old wifi"); ESP.restart(); }
    if (bleEvent) {
      char l2[17];
      if (bleEvent == 1) snprintf(l2, sizeof(l2), "Phone connected");
      else snprintf(l2, sizeof(l2), "BT lost 0x%X", bleReason);
      LOG("wifi setup: %s", l2);
      showStatus("Wi-Fi setup", l2);
      bleEvent = 0;
    }
    if (!setupReceived) { delay(50); continue; }

    JsonDocument doc;
    const char *ssid = nullptr, *pass = nullptr;
    if (!deserializeJson(doc, setupBuf)) { ssid = doc["ssid"]; pass = doc["pass"] | ""; }
    // Wi-Fi limits: SSID 1-32 bytes, WPA2 password 8-63 (empty = open network)
    size_t pl = pass ? strlen(pass) : 0;
    if (ssid == nullptr || strlen(ssid) < 1 || strlen(ssid) > 32 || (pl > 0 && pl < 8) || pl > 63) {
      setSetupStatus("failed");
      setupReceived = false;
      continue;
    }

    setSetupStatus("connecting");
    showStatus("Wi-Fi setup", "Connecting...");
    WiFi.begin(ssid, pass);
    uint32_t t = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t < SETUP_CONNECT_MS) delay(100);
    if (WiFi.status() == WL_CONNECTED) {
      prefs.putString("wifiSsid", ssid);
      prefs.putString("wifiPass", pass);
      setSetupStatus("ok");
      setColor(0, 255, 0);
      showStatus("Wi-Fi saved", "Restarting...");
      delay(1500);                   // let the "ok" notification reach the phone
      ESP.restart();
    }
    // 1 = network not found, 4 = refused (usually wrong password), 6 = still trying when time ran out
    LOG("wifi setup: wifi status %d after %lu ms", WiFi.status(), millis() - t);
    WiFi.disconnect();
    setSetupStatus("failed");
    showStatus("Wi-Fi failed", "Try again in app");
    setupReceived = false;
  }
}

// ---------------- Dose flow (loop task) ----------------
bool alreadySeen(long id) {
  for (int i = 0; i < seenCount && i < 16; i++) if (seenIds[i] == id) return true;
  seenIds[seenCount++ % 16] = id;
  prefs.putBytes("seen", seenIds, sizeof(seenIds));
  prefs.putInt("seenCount", seenCount);
  return false;
}

// The running dose lives in flash too, so a power cut mid-dose can carry on after the restart.
// Written once per dose start and once per Taken press: a few times a day, far below flash wear limits.
void saveDose() {
  prefs.putBytes("dose", &cur, sizeof(cur));
  prefs.putInt("step", curStep);
  prefs.putBool("ringing", ringing);
}

void clearDose() { prefs.remove("dose"); }

// Called at boot. True if a dose was running when the power went.
bool restoreDose() {
  // A size mismatch means the Dose struct changed in a firmware update: the bytes are garbage, drop them.
  if (prefs.getBytesLength("dose") != sizeof(cur)) { clearDose(); return false; }
  prefs.getBytes("dose", &cur, sizeof(cur));
  curStep = prefs.getInt("step", -1);
  if (curStep < 0 || curStep >= cur.count) { curStep = -1; clearDose(); return false; }
  ringing = prefs.getBool("ringing", false);
  return true;
}

void showIdle() {
  if (manualMode) {
    setColor(40, 0, 0);    // dim red while the motors are off
    showStatus("MedAlert", "Manual: lids off");
  } else {
    setColor(0, 0, 0);
    showStatus("MedAlert", "Ready");
  }
}

// What the patient sees while a lid waits for Taken.
void showPrompt() {
  Action a = cur.actions[curStep];
  char l1[17];
  snprintf(l1, sizeof(l1), "Box %c: %d pill%s", 'A' + a.compartment - 1, a.quantity,
           a.quantity == 1 ? "" : "s");
  showStatus(l1, manualMode ? "Open+press Taken" : "Then press Taken");
  setColor(0, 0, 255);   // blue = waiting for the patient
}

// While ringing: the LCD says what to do, ringTick() blinks the LED and buzzer.
void showRinging() { showStatus("Time for pills", "Press Taken"); }

// Called every loop while ringing; no delay(), so buttons, MQTT and the deadline keep working.
void ringTick() {
  static bool was = false;
  bool on = (millis() / 500) % 2;   // 0.5 s on, 0.5 s off
  if (on == was) return;
  was = on;
  setColor(0, 0, on ? 255 : 0);    // blinking blue = waiting for the patient
  ledcWriteTone(CH_BUZ, on ? 2000 : 0);
}

void stopRinging() {
  ringing = false;
  ledcWriteTone(CH_BUZ, 0);
}

void openCurrentLid() {
  Action a = cur.actions[curStep];
  showPrompt();
  beep(150);
  if (manualMode) return;   // the patient opens it by hand
  openLid(a.compartment - 1);
}

// Pull the string to shut the lid, then back to rest.
void closeLid(int idx) {
  if (manualMode) return;   // the patient closes it by hand
  moveLid(idx, motion.close, false, motion.closeMs);
  moveLid(idx, motion.rest, true, motion.closeMs);
}

// Send every servo to rest, one at a time (current spike). Position is unknown here
// (boot, or lids moved by hand in manual mode), so no slow sweep.
void homeServos() {
  for (int i = 0; i < NUM_COMPARTMENTS; i++) {
    lidPos[i] = LID_REST;
    if (SERVO_PINS[i] < 0) continue;
    servos[i].write(LID_REST);
    delay(SWEEP_MS);
    servos[i].release();
  }
}

// Back to what the patient was looking at: the waiting lid, or idle.
void redraw() {
  if (ringing) showRinging();
  else if (curStep >= 0) showPrompt();
  else showIdle();
}

// Failed button: motors off for good (until fixed); a running dose carries on by hand.
void enterManual() {
  manualMode = true;
  prefs.putBool("manual", true);
  faultSince = timeValid() ? time(nullptr) : 0;
  prefs.putLong64("faultSince", faultSince);
  for (int i = 0; i < NUM_COMPARTMENTS; i++) if (SERVO_PINS[i] >= 0) servos[i].release();
  LOG("failed button: manual mode, motors off");
  sendFault = true;
  setColor(255, 0, 0);   // red = problem
  showStatus("Lid problem", "Open by hand");
  beep(600);
  delay(1500);
  redraw();
}

// Failed button held in manual mode: the box was looked at, motors back on.
void leaveManual() {
  manualMode = false;
  prefs.putBool("manual", false);
  faultSince = 0;
  prefs.putLong64("faultSince", 0);
  LOG("failed button held: motors on");
  sendFault = true;
  setColor(0, 255, 0);
  showStatus("Fixed", "Lids automatic");
  beep(100); delay(100); beep(100);
  homeServos();
  redraw();
}

void startDose(const Dose &d) {
  if (d.fromMqtt && alreadySeen(d.eventid)) { LOG("dispense %ld: duplicate, ignored", d.eventid); return; }
  if (d.deadline > 0 && timeValid() && time(nullptr) > d.deadline) {
    LOG("dispense %ld: too late, not opened", d.eventid);
    if (d.fromMqtt) publishStatus(d.eventid, "missed", "late");
    return;
  }
  cur = d;
  curStep = 0;
  // Serial test doses skip the alarm: the PC expects OK as soon as the lid opens.
  ringing = d.fromMqtt;
  saveDose();   // before the lid moves, so a power cut during the move is also covered
  if (ringing) { LOG("dose %ld: ringing until Taken", cur.eventid); showRinging(); return; }
  openCurrentLid();
  Serial.print("OK "); Serial.println(cur.eventid);
}

// First Taken press of an MQTT dose: alarm off, first lid opens, backend hears "started".
void onAcknowledged() {
  stopRinging();
  saveDose();
  openCurrentLid();
  publishStatus(cur.eventid, "started", nullptr);
}

// Dose over: report once, back to idle.
void finishDose(const char *reason) {
  // shortcut: in the first seconds after boot mqtt is still nullptr, so a summary then is only logged
  // and lost; upgrade by keeping the saved dose until the status is enqueued.
  bool allTaken = cur.taken[cur.count - 1];   // the last one is only taken if all before it were
  // A partly taken dose is "missed" too: the spec has no per-compartment detail.
  if (cur.fromMqtt) publishStatus(cur.eventid, allTaken ? "taken" : "missed", allTaken ? nullptr : reason);
  clearDose();
  curStep = -1;
  LOG("dose %ld %s", cur.eventid, allTaken ? "taken" : reason);
  if (allTaken) {
    setColor(0, 255, 0);   // green = done
    showStatus("Thank you!", "Dose taken");
    beep(100); delay(100); beep(100);
  } else {
    setColor(255, 0, 0);   // red = missed
    showStatus("Dose missed", "Caregiver told");
    beep(600);
  }
  delay(1500);
  showIdle();
}

void onTaken() {
  closeLid(cur.actions[curStep].compartment - 1);
  cur.taken[curStep] = true;
  if (++curStep < cur.count) { saveDose(); openCurrentLid(); return; }
  finishDose(nullptr);
}

// Dose ends before everything was taken: close the open lid and report missed.
// Still ringing = no lid was opened, so there is nothing to close.
void abortDose(const char *reason) {
  if (ringing) stopRinging();
  else closeLid(cur.actions[curStep].compartment - 1);
  finishDose(reason);
}

// The check runs every loop, so a deadline that passed more than a minute ago means the box was
// off (or had no clock) at that moment: that's a power problem, not the patient running out of time.
void onTimeout() { abortDose(time(nullptr) - cur.deadline > 60 ? "power" : "timeout"); }

// ---------------- Serial commands ----------------
void replyErr(const char *id, const char *reason) {
  Serial.print("ERR ");
  Serial.print(id);
  Serial.print(' ');
  Serial.println(reason);
}

// Strict int parse: whole token must be a number.
bool parseInt(const char *s, long &out) {
  if (s == nullptr || *s == '\0') return false;
  char *end;
  out = strtol(s, &end, 10);
  return *end == '\0';
}

void handleDispense(char *rest) {
  char *id = strtok(rest, " ");
  char *compStr = strtok(nullptr, " ");
  char *qtyStr = strtok(nullptr, " ");
  char *extra = strtok(nullptr, " ");

  if (id == nullptr) { replyErr("-", "bad_command"); return; }
  long eventid, comp, qty;
  if (!parseInt(id, eventid) || compStr == nullptr || qtyStr == nullptr || extra != nullptr) {
    replyErr(id, "bad_command");
    return;
  }
  if (!parseInt(compStr, comp) || comp < 1 || comp > NUM_COMPARTMENTS) {
    replyErr(id, "bad_compartment");
    return;
  }
  if (!parseInt(qtyStr, qty) || qty < 1 || qty > MAX_QUANTITY) {
    replyErr(id, "bad_quantity");
    return;
  }
  if (SERVO_PINS[comp - 1] < 0) { replyErr(id, "not_wired"); return; }

  Dose d = {};
  d.eventid = eventid;
  d.count = 1;
  d.actions[0] = {(int)comp, (int)qty};
  if (xQueueSend(doseQueue, &d, 0) != pdTRUE) replyErr(id, "busy");
}

void handleLine(char *line) {
  char *cmd = strtok(line, " ");
  if (cmd == nullptr) return;                 // blank line
  char *rest = strtok(nullptr, "");           // everything after the command

  if (strcasecmp(cmd, "PING") == 0) {
    Serial.println("PONG");
  } else if (strcasecmp(cmd, "DISPENSE") == 0) {
    handleDispense(rest);
  } else {
    replyErr("-", "unknown_command");
  }
}

void pollSerial() {
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\r' || ch == '\n') {
      lineBuf[lineLen] = '\0';
      if (lineOverflow) replyErr("-", "too_long");
      else if (lineLen > 0) handleLine(lineBuf);
      lineLen = 0;
      lineOverflow = false;
    } else if (lineLen < MAX_LINE_LEN) {
      lineBuf[lineLen++] = ch;
    } else {
      lineOverflow = true;
    }
  }
}

// ---------------- Setup / loop ----------------
void setup() {
  Serial.begin(115200);
  doseQueue = xQueueCreate(4, sizeof(Dose));

  lcd.begin(16, 2);
  showStatus("MedAlert", "Starting...");

  ledcSetup(CH_R, 5000, 8);   ledcAttachPin(R, CH_R);
  ledcSetup(CH_G, 5000, 8);   ledcAttachPin(G, CH_G);
  ledcSetup(CH_B, 5000, 8);   ledcAttachPin(B, CH_B);
  ledcSetup(CH_BUZ, 2000, 8); ledcAttachPin(BUZ, CH_BUZ);
  pinMode(TAKEN_BUTTON, INPUT);
  pinMode(FAILED_BUTTON, INPUT);

  prefs.begin("medalert", false);
  manualMode = prefs.getBool("manual", false);
  faultSince = prefs.getLong64("faultSince", 0);
  if (manualMode) LOG("manual mode from flash, motors stay off");
  prefs.getBytes("seen", seenIds, sizeof(seenIds));   // leaves the array as is if nothing was saved
  seenCount = prefs.getInt("seenCount", 0);

  for (int i = 0; i < NUM_COMPARTMENTS; i++) {
    if (SERVO_PINS[i] < 0) continue;
    servos[i].attach(SERVO_PINS[i], 500, 2400);
    servos[i].release();   // no pulses until homed (and never in manual mode)
  }
  if (!manualMode) homeServos();

  Wire.begin(RTC_SDA, RTC_SCL);
  if (rtcToSystem()) LOG("time from rtc");
  else LOG("rtc missing or not set, waiting for ntp");

  String ssid = prefs.isKey("wifiSsid") ? prefs.getString("wifiSsid") : "";
  if (ssid.isEmpty() || digitalRead(TAKEN_BUTTON) == LOW) runWifiSetup(!ssid.isEmpty());
  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid.c_str(), prefs.getString("wifiPass").c_str());   // reconnects by itself
  sntp_set_time_sync_notification_cb(onNtpSync);
  configTime(0, 0, "pool.ntp.org");           // UTC; syncs once Wi-Fi is up

  // Resume: no servo move, the lid most likely popped open before the power went.
  // The usual deadline check in loop() ends it once the clock is known.
  if (restoreDose()) {
    LOG("resumed dose %ld at step %d after a restart%s", cur.eventid, curStep, ringing ? " (ringing)" : "");
    if (ringing) showRinging();   // loop() starts the blinking again
    else { showPrompt(); beep(150); }
  } else {
    showIdle();
  }
  Serial.println("READY");
}

void loop() {
  pollSerial();

  if (mqtt == nullptr && WiFi.status() == WL_CONNECTED) {
    LOG("wifi up, ip %s", WiFi.localIP().toString().c_str());
    startMqtt();
  }

  Dose d;
  if (curStep < 0 && xQueueReceive(doseQueue, &d, 0) == pdTRUE) startDose(d);
  if (ntpSynced) { ntpSynced = false; systemToRtc(); }
  pollFailedButton();
  bool pressed = takenPressed();      // read every loop so a button held while idle does not count
  if (motionPending) {
    motion = newMotion;
    motionPending = false;
    LOG("motion now open %d rest %d close %d, open %d return %d settle %d close %d ms, %s", motion.open, motion.rest,
        motion.close, motion.sweepMs, motion.returnMs, motion.settleMs, motion.closeMs,
        motion.stayOpen ? "stays open" : "returns");
  }
  if (lidOpenReq || lidCloseReq) {
    // Not during a dose (it owns its lid) and not in manual mode (motors off).
    if (curStep >= 0 || manualMode) LOG("open/close refused (%s)", manualMode ? "manual mode" : "dose active");
    else for (int i = 0; i < NUM_COMPARTMENTS; i++) {   // one servo at a time
      if (lidOpenReq & (1 << i)) {
        LOG("open lid %c", 'A' + i);
        openLid(i);
      }
      if (lidCloseReq & (1 << i)) { LOG("close lid %c", 'A' + i); closeLid(i); }
    }
    lidOpenReq = 0;
    lidCloseReq = 0;
  }
  // An active fault waits for a known clock, so `since` is a real time.
  if (sendFault && mqtt != nullptr && (!manualMode || faultSince > 0 || timeValid())) {
    sendFault = false;
    publishFault();
  }
  if (cancelReq) {
    long id = cancelReq;
    cancelReq = 0;
    if (curStep >= 0 && cur.fromMqtt && cur.eventid == id) { LOG("dose %ld cancelled by the backend", id); abortDose("cancelled"); }
    else LOG("cancel %ld: not the running dose, ignored", id);
  }
  if (remoteTaken) { remoteTaken = false; pressed = true; LOG("remote taken (dev/taken)"); }
  if (pressed) LOG("taken button pressed (%s)", curStep >= 0 ? "dose active" : "idle, ignored");
  if (curStep >= 0 && pressed) { if (ringing) onAcknowledged(); else onTaken(); }
  else if (curStep >= 0 && cur.deadline > 0 && timeValid() && time(nullptr) > cur.deadline) onTimeout();
  else if (ringing) ringTick();
}
