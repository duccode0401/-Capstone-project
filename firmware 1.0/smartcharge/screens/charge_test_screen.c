#include "charge_test_screen.h"
#include "src/libs/qrcode/qrcodegen.h"

#include <stdio.h>
#include <string.h>

static lv_obj_t *wifi_label;
static lv_obj_t *charge_label;
static lv_obj_t *voltage_value;
static lv_obj_t *current_value;
static lv_obj_t *power_value;
static lv_obj_t *station_label;
static lv_obj_t *qr_page;
static lv_obj_t *qr_label;
static lv_obj_t *qr_status;
// Fits between the title and status text on the 320x240 LCD.
enum { QR_FRAME_MAX = 172, QR_QUIET_MODULES = 4 };

static lv_obj_t *qr_frame;
static lv_obj_t *qr;
static lv_obj_t *energy_label;
static lv_obj_t *setup_page;
static lv_obj_t *setup_text;
static char station_code[16];
static bool demo_qr;
static bool wifi_connected;
static bool server_connected;

static lv_obj_t *make_label(lv_obj_t *parent, const char *text, const lv_font_t *font,
                            lv_color_t color, lv_align_t align, int x, int y)
{
    lv_obj_t *label = lv_label_create(parent);
    lv_label_set_text(label, text);
    lv_obj_set_style_text_font(label, font, 0);
    lv_obj_set_style_text_color(label, color, 0);
    lv_obj_align(label, align, x, y);
    return label;
}

static lv_obj_t *make_metric_card(lv_obj_t *parent, int x, const char *title,
                                  const char *initial, const char *unit,
                                  lv_color_t accent, lv_obj_t **value_out)
{
    lv_obj_t *card = lv_obj_create(parent);
    lv_obj_set_size(card, 96, 91);
    lv_obj_set_pos(card, x, 108);
    lv_obj_set_style_bg_color(card, lv_color_hex(0x18283D), 0);
    lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(card, 1, 0);
    lv_obj_set_style_border_color(card, lv_color_hex(0x35516D), 0);
    lv_obj_set_style_radius(card, 10, 0);
    lv_obj_set_style_pad_all(card, 0, 0);
    lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

    make_label(card, title, &lv_font_montserrat_12, lv_color_hex(0xD6E4F2),
               LV_ALIGN_TOP_MID, 0, 9);
    *value_out = make_label(card, initial, &lv_font_montserrat_20, accent,
                            LV_ALIGN_CENTER, 0, 3);
    make_label(card, unit, &lv_font_montserrat_12, lv_color_hex(0xC0D0E2),
               LV_ALIGN_BOTTOM_MID, 0, -7);
    return card;
}

void charge_test_screen_create(void)
{
    lv_obj_t *root = lv_screen_active();
    lv_obj_set_style_bg_color(root, lv_color_hex(0x070D17), 0);
    lv_obj_set_style_bg_opa(root, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(root, 0, 0);
    lv_obj_clear_flag(root, LV_OBJ_FLAG_SCROLLABLE);

    make_label(root, "SMARTCHARGE", &lv_font_montserrat_16,
               lv_color_hex(0xFFFFFF), LV_ALIGN_TOP_LEFT, 14, 9);
    wifi_label = make_label(root, "WIFI OFF", &lv_font_montserrat_12,
                            lv_color_hex(0xFFD166), LV_ALIGN_TOP_RIGHT, -14, 11);

    lv_obj_t *status = lv_obj_create(root);
    lv_obj_set_size(status, 292, 43);
    lv_obj_set_pos(status, 14, 42);
    lv_obj_set_style_bg_color(status, lv_color_hex(0x1B2A3D), 0);
    lv_obj_set_style_bg_opa(status, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(status, 0, 0);
    lv_obj_set_style_radius(status, 9, 0);
    lv_obj_set_style_pad_all(status, 0, 0);
    lv_obj_clear_flag(status, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *dot = lv_obj_create(status);
    lv_obj_set_size(dot, 10, 10);
    lv_obj_align(dot, LV_ALIGN_LEFT_MID, 14, 0);
    lv_obj_set_style_bg_color(dot, lv_color_hex(0x8492A5), 0);
    lv_obj_set_style_bg_opa(dot, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(dot, 0, 0);
    lv_obj_set_style_radius(dot, LV_RADIUS_CIRCLE, 0);
    lv_obj_clear_flag(dot, LV_OBJ_FLAG_SCROLLABLE);

    charge_label = lv_label_create(status);
    lv_label_set_text(charge_label, "NO CHARGE");
    lv_obj_set_style_text_font(charge_label, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(charge_label, lv_color_hex(0xF1F5FA), 0);
    lv_obj_align(charge_label, LV_ALIGN_LEFT_MID, 35, 0);

    make_metric_card(root, 14, "VOLTAGE", "--.-", "V", lv_color_hex(0x70D7FF), &voltage_value);
    make_metric_card(root, 112, "CURRENT", "--.--", "A", lv_color_hex(0x72F0B8), &current_value);
    make_metric_card(root, 210, "POWER", "---.-", "W", lv_color_hex(0xFFD166), &power_value);

    station_label = make_label(root, "LIVE MONITOR", &lv_font_montserrat_12,
                               lv_color_hex(0xA7B8CC), LV_ALIGN_BOTTOM_LEFT, 14, -8);
    energy_label = make_label(root, "", &lv_font_montserrat_12,
                              lv_color_hex(0xA7B8CC), LV_ALIGN_BOTTOM_RIGHT, -14, -8);

    qr_page = lv_obj_create(root);
    lv_obj_remove_style_all(qr_page);
    lv_obj_set_size(qr_page, 320, 206);
    lv_obj_set_pos(qr_page, 0, 34);
    lv_obj_set_style_bg_color(qr_page, lv_color_hex(0x070D17), 0);
    lv_obj_set_style_bg_opa(qr_page, LV_OPA_COVER, 0);
    lv_obj_clear_flag(qr_page, LV_OBJ_FLAG_SCROLLABLE);
    qr_label = make_label(qr_page, "PAYMENT", &lv_font_montserrat_16,
                          lv_color_hex(0xFFFFFF), LV_ALIGN_TOP_MID, 0, -2);
    qr_status = make_label(qr_page, "Waiting for Wi-Fi setup", &lv_font_montserrat_12,
                           lv_color_hex(0xFFD166), LV_ALIGN_BOTTOM_MID, 0, -1);
    qr_frame = lv_obj_create(qr_page);
    lv_obj_remove_style_all(qr_frame);
    lv_obj_set_size(qr_frame, QR_FRAME_MAX, QR_FRAME_MAX);
    lv_obj_set_style_bg_color(qr_frame, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(qr_frame, LV_OPA_COVER, 0);
    lv_obj_clear_flag(qr_frame, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_align(qr_frame, LV_ALIGN_CENTER, 0, 1);
    qr = lv_qrcode_create(qr_frame);
    lv_qrcode_set_update_mode(qr, LV_QRCODE_UPDATE_MODE_DEFERRED);
    // White frame supplies the quiet zone, outside the QR canvas.
    lv_qrcode_set_quiet_zone(qr, false);
    lv_qrcode_set_dark_color(qr, lv_color_black());
    lv_qrcode_set_light_color(qr, lv_color_white());
    lv_obj_align(qr, LV_ALIGN_CENTER, 0, 0);
    lv_obj_add_flag(qr_frame, LV_OBJ_FLAG_HIDDEN);

    setup_page = lv_obj_create(root);
    lv_obj_remove_style_all(setup_page);
    lv_obj_set_size(setup_page, 320, 206);
    lv_obj_set_pos(setup_page, 0, 34);
    lv_obj_set_style_bg_color(setup_page, lv_color_hex(0x070D17), 0);
    lv_obj_set_style_bg_opa(setup_page, LV_OPA_COVER, 0);
    lv_obj_clear_flag(setup_page, LV_OBJ_FLAG_SCROLLABLE);
    make_label(setup_page, "WI-FI SETUP", &lv_font_montserrat_20,
               lv_color_white(), LV_ALIGN_TOP_MID, 0, 16);
    setup_text = make_label(setup_page, "", &lv_font_montserrat_16,
                            lv_color_hex(0xFFD166), LV_ALIGN_TOP_LEFT, 14, 60);
    make_label(setup_page, "http://192.168.4.1", &lv_font_montserrat_16,
               lv_color_white(), LV_ALIGN_BOTTOM_MID, 0, -25);
    lv_obj_add_flag(setup_page, LV_OBJ_FLAG_HIDDEN);
}

void charge_test_screen_set_station(const char *code)
{
    if (code != station_code) {
        snprintf(station_code, sizeof(station_code), "%s", code);
    }
    lv_label_set_text_fmt(station_label, "LIVE  %s", station_code);
    const char *title = demo_qr ? "DEMO" : "10,000 VND";
    lv_label_set_text_fmt(qr_label, "%s%s%s", station_code, *station_code ? "  |  " : "", title);
    if (lv_obj_has_flag(qr_frame, LV_OBJ_FLAG_HIDDEN)) {
        const char *waiting = "Waiting for Wi-Fi setup";
        if (server_connected) {
            waiting = "Chua tao tru sac tren web";
        } else if (wifi_connected) {
            waiting = "Connecting to server";
        }
        lv_label_set_text(qr_status, *station_code ? "Preparing VietQR" : waiting);
    }
}

bool charge_test_screen_set_qr(const char *payload)
{
    size_t length = strlen(payload);
    int version = qrcodegen_getMinFitVersion(qrcodegen_Ecc_MEDIUM, length);
    if (version <= 0) {
        return false;
    }
    int modules = qrcodegen_version2size(version);
    int full_modules = modules + 2 * QR_QUIET_MODULES;
    int pixels_per_module = QR_FRAME_MAX / full_modules;
    if (pixels_per_module <= 0) {
        return false;
    }
    int frame_size = full_modules * pixels_per_module;
    int symbol_size = modules * pixels_per_module;
    const lv_draw_buf_t *buffer = lv_canvas_get_draw_buf(qr);
    if (!buffer || buffer->header.w != (uint32_t)symbol_size) {
        lv_qrcode_set_size(qr, symbol_size);
        buffer = lv_canvas_get_draw_buf(qr);
    }
    if (!buffer || buffer->header.w != (uint32_t)symbol_size ||
        lv_qrcode_update(qr, payload, length) != LV_RESULT_OK) {
        return false;
    }
    lv_obj_set_size(qr_frame, frame_size, frame_size);
    lv_obj_clear_flag(qr_page, LV_OBJ_FLAG_HIDDEN);
    lv_obj_clear_flag(qr_frame, LV_OBJ_FLAG_HIDDEN);
    demo_qr = strncmp(payload, "SMARTCHARGE DEMO - ", sizeof("SMARTCHARGE DEMO - ") - 1) == 0;
    charge_test_screen_set_station(station_code);
    lv_label_set_text(qr_status, demo_qr ? "Scan test QR - no payment" : "Scan VietQR to pay");
    return true;
}

void charge_test_screen_set_power(float current, float voltage, float power)
{
    char text[20];
    if (voltage >= 0.0f) {
        snprintf(text, sizeof(text), "%.1f", (double)voltage);
        lv_label_set_text(voltage_value, text);
    }
    if (current >= 0.0f) {
        snprintf(text, sizeof(text), "%.2f", (double)current);
        lv_label_set_text(current_value, text);
    }
    if (power >= 0.0f) {
        snprintf(text, sizeof(text), "%.1f", (double)power);
        lv_label_set_text(power_value, text);
    }
}

void charge_test_screen_set_energy(float energy_Wh, float target_Wh)
{
    char text[36];
    snprintf(text, sizeof(text), "%.2f / %.2f Wh", (double)energy_Wh, (double)target_Wh);
    lv_label_set_text(energy_label, text);
}

void charge_test_screen_set_mode(charge_screen_mode_t mode)
{
    if (mode == CHARGE_SCREEN_CHARGING) charge_test_screen_set_charging(0, 0.0f);
    else if (mode == CHARGE_SCREEN_DONE) charge_test_screen_set_done();
    else {
        demo_qr = false;
        lv_obj_add_flag(qr_frame, LV_OBJ_FLAG_HIDDEN);
        lv_obj_clear_flag(qr_page, LV_OBJ_FLAG_HIDDEN);
        charge_test_screen_set_station(station_code);
    }
}

void charge_test_screen_set_charging(int money, float target_Wh)
{
    (void)money;
    lv_obj_add_flag(qr_frame, LV_OBJ_FLAG_HIDDEN);
    lv_obj_add_flag(qr_page, LV_OBJ_FLAG_HIDDEN);
    charge_test_screen_set_energy(0, target_Wh);
    lv_label_set_text(charge_label, "CHARGING");
    lv_obj_set_style_text_color(charge_label, lv_color_hex(0x63D7A4), 0);
}

void charge_test_screen_set_done(void)
{
    lv_obj_add_flag(qr_page, LV_OBJ_FLAG_HIDDEN);
    lv_label_set_text(charge_label, "SESSION ENDED");
    lv_obj_set_style_text_color(charge_label, lv_color_hex(0xF1F5FA), 0);
}

void charge_test_screen_set_wifi(bool connected)
{
    wifi_connected = connected;
    charge_test_screen_set_station(station_code);
    lv_label_set_text(wifi_label, connected ? "WIFI ON" : "WIFI OFF");
    lv_obj_set_style_text_color(wifi_label,
        connected ? lv_color_hex(0x72F0B8) : lv_color_hex(0xFFD166), 0);
}

void charge_test_screen_set_server_connected(bool connected)
{
    server_connected = connected;
    charge_test_screen_set_station(station_code);
}

void charge_test_screen_set_setup(const char *ssid, const char *setup_password)
{
    lv_label_set_text_fmt(setup_text, "SETUP: %s\nPASS: %s", ssid, setup_password);
    lv_obj_clear_flag(setup_page, LV_OBJ_FLAG_HIDDEN);
    lv_obj_move_foreground(setup_page);
}

void charge_test_screen_end_setup(void)
{
    lv_obj_add_flag(setup_page, LV_OBJ_FLAG_HIDDEN);
}
