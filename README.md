# MedAlert ESP32 Firmware

Firmware for the **MedAlert smart pill box**: an ESP32 with six servo-driven
compartment lids, a 16×2 LCD, an RGB LED, a buzzer and two buttons. At dose time
the box rings until the patient presses **Taken**, then opens each compartment in
turn, shows how many pills to take, and reports the result to the backend over MQTT.

Related repositories:
[Backend](https://github.com/MedAlert0/Backend) ·
[Mobile app](https://github.com/MedAlert0/MobileApp)

---

## Contents

- [Features](#features)
- [Hardware](#hardware)
- [Wiring](#wiring)
- [Getting started](#getting-started)
- [How a dose works](#how-a-dose-works)
- [Fault / manual mode](#fault--manual-mode)
- [MQTT interface](#mqtt-interface)
- [Serial test protocol](#serial-test-protocol)
- [Lid tuning](#lid-tuning)
- [Test and demo tools](#test-and-demo-tools)
- [Project structure](#project-structure)
- [License](#license)

---

## Features

- **Dose alarm:** blinking LED and buzzer until the patient presses *Taken*.
- **Guided dispensing:** opens one compartment at a time and shows the
  compartment letter (A–F) and the number of pills on the LCD.
- **Safe window:** a dose that is not finished before its deadline is closed
  and reported as missed.
- **Survives power cuts:** the running dose, manual mode and the last 16
  handled event ids are kept in flash, so the box resumes after a restart and
  never opens a lid twice for the same dose.
- **Keeps time without Wi-Fi:** a DS3231 real-time clock (coin cell) holds the
  time across power cuts; NTP corrects it whenever Wi-Fi is up.
- **Manual mode:** if the lid mechanism fails, the *Failed* button turns the
  motors off and the box keeps reminding the patient by hand.
- **Secure MQTT:** TLS to the EMQX Cloud broker with a persistent session, so
  commands sent while the box was offline are delivered when it reconnects.
- **Non-blocking loop:** buttons, MQTT and the deadline keep working while the
  alarm rings; MQTT runs in its own task and only queues work for `loop()`.

## Hardware

| Part | Notes |
| --- | --- |
| ESP32 DevKit (`esp32dev`) | |
| 6 × hobby servo (SG90 or similar) | One per compartment lid, pulse range 500–2400 µs |
| 16×2 character LCD (HD44780) | 4-bit mode |
| RGB LED (common cathode) | With series resistors |
| Passive buzzer | |
| 2 × push button | *Taken* and *Failed*, each with an external 10 kΩ pull-up to 3.3 V |
| DS3231 RTC module | I²C, address `0x68`, powered from 3.3 V, with coin cell |
| 5 V supply | Sized for the servos; servos are moved one at a time to limit the current spike |

## Wiring

| Function | GPIO |
| --- | --- |
| Servo A / B / C | 13 / 16 / 17 |
| Servo D / E / F | 21 / 22 / 2 |
| LCD RS, E | 19, 23 |
| LCD D4, D5, D6, D7 | 18, 32, 33, 25 |
| LED red / green / blue | 14 / 26 / 27 |
| Buzzer | 4 |
| *Taken* button | 34 (input only, pressed = LOW) |
| *Failed* button | 35 (input only, pressed = LOW) |
| RTC SDA / SCL | 15 / 5 |

Notes:

- GPIO 34 and 35 have no internal pull-ups, so the external pull-ups are required.
- GPIO 21/22 (the usual I²C pins) drive servos D and E, so the RTC uses 15/5.
  Both are strapping pins that must be high at boot, which the I²C pull-ups provide.
- GPIO 2 (servo F) also drives the on-board LED, which glows faintly; that is expected.
- Pins are defined at the top of [`src/main.cpp`](src/main.cpp). Set a servo pin
  to `-1` if that servo is not wired.

## Getting started

### Prerequisites

- [VS Code](https://code.visualstudio.com/) with the
  [PlatformIO](https://platformio.org/install/ide?install=vscode) extension
  (or the PlatformIO CLI)
- A USB cable to the ESP32
- The MQTT broker login (ask the team; it is never committed)

### 1. Clone

```bash
git clone https://github.com/MedAlert0/ESP32.git
cd ESP32
```

### 2. Add your secrets

Copy the example and fill in your Wi-Fi and broker login:

```bash
cp include/secrets.example.h include/secrets.h
```

```c
#define WIFI_SSID      "your-hotspot-name"
#define WIFI_PASSWORD  "your-hotspot-password"

#define MQTT_URI       "mqtts://<broker-host>:8883"
#define MQTT_USER      "..."
#define MQTT_PASSWORD  "..."
#define MQTT_CLIENT_ID "medalert-box-01"   // fixed and unique per box
```

`include/secrets.h` is git-ignored: **never commit it**. The broker's CA
certificate is in [`include/ca_cert.h`](include/ca_cert.h).

The ESP32 only supports **2.4 GHz** Wi-Fi.

### 3. Build, upload, monitor

```bash
pio run                      # build
pio run -t upload            # flash over USB
pio device monitor           # serial monitor at 115200 baud
```

Or use the PlatformIO toolbar in VS Code (✓ Build, → Upload, 🔌 Monitor).
Libraries (`LiquidCrystal`, `ESP32Servo`, `ArduinoJson` 7) are installed
automatically from [`platformio.ini`](platformio.ini).

On boot the box homes all lids, reads the time from the RTC, connects to
Wi-Fi and MQTT, and prints `READY` on the serial port.

## How a dose works

1. The backend publishes a dose with its compartments, pill counts and deadline.
2. The box **rings**: the LED blinks, the buzzer beeps and the LCD says what to do.
3. The first **Taken** press stops the alarm, opens the first compartment and
   reports `started`.
4. The LCD shows the compartment letter and how many pills to take. The next
   **Taken** press closes that lid and opens the next one.
5. After the last compartment the box reports the dose as **taken**.

If the deadline passes first, the open lid is closed and the dose is reported
as not taken, with a reason:

| Reason | Meaning |
| --- | --- |
| `timeout` | The safe window ran out while the box waited for *Taken* |
| `late` | The command arrived after the deadline; no lid was opened |
| `power` | The box was off when the window ran out |

Repeated dose commands (QoS 1 can deliver a message twice) are ignored: the box
remembers the last 16 event ids, also across restarts.

## Fault / manual mode

The *Failed* button means **the box** needs attention (for example a jammed lid);
it never changes a dose's result.

- **Press:** the motors turn off (manual mode) and the box publishes a retained
  "problem" state. Reminders, the LCD, the buzzer and the *Taken* button keep
  working, so the patient opens the lids by hand. A running dose carries on.
- **Hold for 3 seconds (while in manual mode):** the motors turn back on and the
  box publishes "fixed".

Manual mode is stored in flash, so a reset never quietly turns the motors back on.

## MQTT interface

The box connects over TLS (port 8883) with a fixed client id and a persistent
session. Every message it publishes includes `"deviceName":"esp"`.

| Topic | Direction | QoS | Payload |
| --- | --- | --- | --- |
| `pills/intake` | server → box | 1 | `{"eventid":101,"timestamp":"2026-11-10T08:00:00Z","safeTimeframeMinutes":30,"actions":[{"compartment":3,"quantity":2}]}` |
| `pills/status` | box → server | 1 | `{"eventid":101,"status":"started","timestamp":"…"}` on the first press, then one summary: `status` `taken` / `partial` / `failed` with per-compartment `results` |
| `pills/system/status` | box → server | 1, retained | `{"online":true}` on connect; `{"online":false}` as Last Will; `{"status":"problem"}` / `{"status":"fixed"}` for manual mode |
| `pills/open` | server → box | 0 | `{"compartments":[1,3,5]}`: open these lids |
| `pills/close` | server → box | 0 | Same payload: close these lids |
| `pills/test/taken` | test tools → box | 0 | Any payload: acts as a *Taken* press |
| `pills/test/motion` | test tools → box | 1 | `"open rest close sweepMs returnMs settleMs"`, e.g. `"172 65 31 500 500 200"` |

- Compartments are numbered **1–6 = A–F**; `quantity` is 1–10.
- Times are ISO 8601 UTC.
- `pills/open` / `pills/close` are ignored during a dose and in manual mode.
  QoS 0 means stale lid commands are not delivered after a reconnect.

> **Note:** the backend's current contract,
> [`docs/mqtt-spec.md`](https://github.com/MedAlert0/Backend/blob/main/docs/mqtt-spec.md)
> in the Backend repository, uses per-box topics under `medalert/<boxId>/…`
> (`command/dose`, `event/status`, `state/online`, `state/fault`, …). This
> firmware still uses the `pills/…` topics above; the two have to be aligned
> before the box works with the deployed backend.

> **Security:** `pills/test/*` lets anyone with the broker login mark a dose as
> taken or move the lids. Remove these subscriptions (or block them in the broker
> ACL) for a real product.

## Serial test protocol

For bench testing without a broker. Connect at **115200 baud** and send one
command per line:

| Send | Reply |
| --- | --- |
| `PING` | `PONG` |
| `DISPENSE <eventid> <compartment> <quantity>` | `OK <eventid>` when the lid opens, or `ERR <eventid> <reason>` |

Error reasons: `bad_command`, `unknown_command`, `too_long`, `bad_compartment`,
`bad_quantity`, `not_wired`, `busy`.

The box prints `READY` after boot. Lines starting with `# ` are log output and
can be skipped by scripts.

## Lid tuning

Each lid is opened by a short servo flick and closed by a turn past rest that
pulls a string. The defaults in `src/main.cpp` were tuned on the real box:

| Constant | Default | Meaning |
| --- | --- | --- |
| `LID_REST` | 65° | Resting position |
| `LID_OPEN` | 172° | Flick to pop the lid open |
| `LID_CLOSE` | 31° | Pull the string the other way to shut the lid |
| `SWEEP_MS` | 500 | Duration of the opening sweep |
| `RETURN_MS` | 500 | Sweep back to rest after opening |
| `SETTLE_MS` | 200 | Extra push before the servo is released |

After every move the servo is released (no holding current), so a hand on the
lid cannot fight it. To try other values without reflashing, publish them on
`pills/test/motion` (they reset on restart), or use the sliders on the demo
presenter page. Keep `MOTION` in `tools/demo_server.py` in sync with these values.

## Test and demo tools

The Python tools in [`tools/`](tools) read the broker login from
`include/secrets.h` and the CA from `include/ca_cert.h`, so no password lives in
`tools/`. They use their own client ids, so they never take over the box's session.

```bash
pip install paho-mqtt
```

| Tool | What it does |
| --- | --- |
| `python tools/send_test_dose.py` | Small window that sends a test dose like the server does, shows what the box answers, and has a remote *Taken* button |
| `python tools/demo_server.py` | Presentation demo: people scan a QR code and trigger a dose from their own phone. Phone page on `:8000`, presenter page on <http://localhost:8001> (QR code, on/off, *Taken*, live lid tuning, log). If `cloudflared` is on `PATH` or next to the script, a public `trycloudflare.com` link is created automatically; otherwise the QR only works on the same Wi-Fi. |
| `python tools/test_demo_server.py` | Self-check of the demo server's access rules, with a fake broker (nothing reaches the box) |

Demo access is limited to people in the room: the QR code holds a code that
changes every 30 seconds, and a scan gives the phone a short session
(2 minutes by default). One dose runs at a time.

## Project structure

```
ESP32/
├── platformio.ini             # Board, framework, libraries
├── src/
│   └── main.cpp               # The firmware
├── include/
│   ├── secrets.example.h      # Template for secrets.h (Wi-Fi + broker login)
│   ├── secrets.h              # Your copy, git-ignored
│   └── ca_cert.h              # Broker CA certificate
└── tools/
    ├── broker.py              # Shared MQTT connection for the tools
    ├── send_test_dose.py      # Tkinter test sender
    ├── demo_server.py         # QR-code presentation demo
    ├── demo_pages/            # HTML for the demo (phone, presenter, scan)
    └── test_demo_server.py    # Demo server self-check
```

## License

[MIT](LICENSE) © 2026 MedAlert0
