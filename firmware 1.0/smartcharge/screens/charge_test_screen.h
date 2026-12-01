#pragma once

#include "lvgl.h"

typedef enum {
    CHARGE_SCREEN_PAYMENT = 0,
    CHARGE_SCREEN_CHARGING,
    CHARGE_SCREEN_DONE,
} charge_screen_mode_t;

void charge_test_screen_create(void);
void charge_test_screen_set_mode(charge_screen_mode_t mode);
void charge_test_screen_set_power(float I, float V, float P);
void charge_test_screen_set_energy(float energy_Wh, float target_Wh);
void charge_test_screen_set_charging(int money, float target_Wh);
void charge_test_screen_set_done(void);
void charge_test_screen_set_wifi(bool connected);
void charge_test_screen_set_setup(const char *ssid,const char *setup_password);

void charge_test_screen_set_station(const char *code);
bool charge_test_screen_set_qr(const char *payload);
void charge_test_screen_set_server_connected(bool connected);
void charge_test_screen_end_setup(void);
