"""Send a test dose to the pill box over MQTT, with a button.

Publishes command/dose like the server does and shows what the box answers on
event/status and state/# (see the Backend's docs/mqtt-spec.md). "Taken" publishes dev/taken, which the
firmware treats as a press of the physical Taken button (test hook). Broker login and CA come from the firmware's
include/secrets.h and include/ca_cert.h, so no password lives in this file.

    pip install paho-mqtt
    python tools/send_test_dose.py
"""
import json
import queue
import time
import tkinter as tk
from datetime import datetime, timedelta, timezone

from broker import connect, prefix

P = prefix()  # medalert/<BOX_ID>/

events = queue.Queue()  # MQTT thread -> Tk thread


def on_connect(client, userdata, flags, reason, props):
    events.put(f"connected ({reason})")
    client.subscribe([(P + "event/status", 1), (P + "state/#", 1)])


def on_message(client, userdata, msg):
    events.put(f"<- {msg.topic}  {msg.payload.decode(errors='replace')}")


client, host = connect("test", on_connect, on_message)


def send(actions):
    now = datetime.now(timezone.utc)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    dose = {
        "eventId": int(time.time()),  # unique number; the box ignores an eventId it has seen
        "scheduledAt": iso(now),
        "deadlineAt": iso(now + timedelta(minutes=30)),
        "actions": actions,
        "sentAt": iso(now),
    }
    client.publish(P + "command/dose", json.dumps(dose), qos=1)
    log(f"-> {P}command/dose  {json.dumps(dose)}")


def log(line):
    out.insert("end", f"{datetime.now():%H:%M:%S}  {line}\n")
    out.see("end")


def poll():
    while not events.empty():
        log(events.get())
    root.after(200, poll)


root = tk.Tk()
root.title("MedAlert test dose")
row = tk.Frame(root)
row.pack(padx=10, pady=10, anchor="w")
boxes = []  # (checked, pills) per compartment A-F
for letter in "ABCDEF":
    checked = tk.BooleanVar(value=letter == "A")
    tk.Checkbutton(row, text=letter, variable=checked).pack(side="left")
    pills = tk.Spinbox(row, from_=1, to=10, width=3)
    pills.pack(side="left", padx=(0, 10))
    boxes.append((checked, pills))


def send_checked():
    # Lids open in the order A-F, one per Taken press.
    actions = [{"compartment": i + 1, "quantity": int(p.get())} for i, (c, p) in enumerate(boxes) if c.get()]
    if actions:
        send(actions)
    else:
        log("tick at least one box")


tk.Button(row, text="Send test dose", command=send_checked).pack(side="left", padx=(6, 0))
tk.Button(row, text="Taken", bg="#c8f0c8",
          command=lambda: (client.publish(P + "dev/taken", "{}", qos=0), log(f"-> {P}dev/taken"))
          ).pack(side="left", padx=(8, 0))
tk.Button(row, text="Clear log", command=lambda: out.delete("1.0", "end")).pack(side="left", padx=(8, 0))
out = tk.Text(root, width=110, height=18, font=("Consolas", 9))
out.pack(padx=10, pady=(0, 10), fill="both", expand=True)
log(f"connecting to {host} ...")
poll()
root.mainloop()
client.loop_stop()
