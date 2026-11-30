#pragma once

#include "mqtt_client.h"

/* ===== WIFI ===== */
void wifi_init_sta(void);

/* ===== MQTT ===== */
void mqtt_app_start(void);

esp_mqtt_client_handle_t wifi_mqtt_get_client(void);
