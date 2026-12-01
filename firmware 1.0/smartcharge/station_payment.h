#pragma once

#include <stdbool.h>
#include "mqtt_client.h"
#include "power_meter.h"

void station_payment_init(void);
void station_payment_mqtt_event(esp_mqtt_event_handle_t event);
void station_payment_tick(esp_mqtt_client_handle_t client, const power_meter_t *meter);
bool station_payment_charging(void);
double station_payment_energy(void);
double station_payment_lifetime_energy(void);
void station_payment_check_connection(void);
