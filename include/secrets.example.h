#pragma once
// Copy this file to secrets.h (git-ignored) and fill in the real values.
// Broker login: ask Martin. Never commit secrets.h.
#define WIFI_SSID      "your-hotspot-name"
#define WIFI_PASSWORD  "your-hotspot-password"

#define MQTT_URI       "mqtts://jdc0d88f.ala.eu-central-1.emqxsl.com:8883"
#define MQTT_USER      "ask-martin"
#define MQTT_PASSWORD  "ask-martin"
// Box id: MQTT client id and topic root (medalert/<BOX_ID>/...). Fixed and unique per box,
// so the broker keeps our session while we are offline.
#define BOX_ID         "pillbox1"
