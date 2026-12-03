"""MQTT connection for the laptop tools. Login and CA come from the firmware's
include/secrets.h and include/ca_cert.h, so no password lives in tools/."""
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlparse

import paho.mqtt.client as mqtt

INCLUDE = Path(__file__).resolve().parent.parent / "include"


def _define(text, name):
    m = re.search(rf'#define\s+{name}\s+"([^"]*)"', text)
    if not m:
        raise SystemExit(f"{name} not found in include/secrets.h")
    return m.group(1)


def prefix():
    """Topic root of the box, e.g. "medalert/pillbox1/" (BOX_ID in secrets.h, see mqtt-spec.md)."""
    return f'medalert/{_define((INCLUDE / "secrets.h").read_text(encoding="utf-8"), "BOX_ID")}/'


def connect(name, on_connect, on_message):
    """Start a background MQTT client; returns (client, broker host)."""
    secrets = (INCLUDE / "secrets.h").read_text(encoding="utf-8")
    uri = urlparse(_define(secrets, "MQTT_URI"))  # mqtts://host:8883
    ca_pem = re.search(r'R"PEM\((.*?)\)PEM"', (INCLUDE / "ca_cert.h").read_text(encoding="utf-8"), re.S).group(1)
    # Own client id, so the box's persistent session (client id = BOX_ID) is never kicked off.
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"medalert-{name}-{int(time.time())}")
    client.username_pw_set(_define(secrets, "MQTT_USER"), _define(secrets, "MQTT_PASSWORD"))
    client.tls_set_context(ssl.create_default_context(cadata=ca_pem))
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(uri.hostname, uri.port or 8883)
    client.loop_start()
    return client, uri.hostname
