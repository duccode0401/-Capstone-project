#include "station_payment.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "cJSON.h"
#include "display_lvgl.h"
#include "driver/gpio.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "mbedtls/md.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#define RELAY GPIO_NUM_25
#define DEVICE CONFIG_SC_DEVICE_ID
#ifdef CONFIG_SC_MQTT_PUBLIC
#define ROUTE CONFIG_SC_MQTT_PUBLIC_ALIAS
#define HEARTBEAT "iot/charge_station/test/" ROUTE "/heartbeat"
#else
#define ROUTE DEVICE
#define HEARTBEAT "iot/charge_station/v1/heartbeat"
#endif
#define PAYMENT "iot/charge_station/v1/payment/" ROUTE "/"
#define FW_VERSION "2.10"
#define AMOUNT 10000
#define INBOX_CAPACITY 8
#define COUNTER_MAX 9007199254740991LL
#define COUNTER_BLOCK 1024
#define TARGET_WH (CONFIG_SC_TARGET_MWH / 1000.0)
#define MAX_CHARGE_US (30LL * 60 * 1000000)

typedef enum { IDLE, QR, CHARGING, DONE, ABORTED } phase_t;

typedef struct {
    int64_t web_seq;
    int64_t reserved_seq;
    int64_t qr_expiry;
    phase_t phase;
    char session[9];
    char message_id[26];
    char signature[65];
    char payload[256];
} journal_t;

typedef struct {
    char kind[8];
    char json[1024];
} packet_t;

static const char *TAG = "station_payment";

static QueueHandle_t inbox;
static atomic_bool online;
static nvs_handle_t nvs;
static bool storage_ok;
static bool relay_on;
static unsigned char key[32];
static journal_t journal;
static int64_t seq;
static int64_t last_binding;
static int64_t binding_deadline_us;
static bool assigned;
static int64_t started_us;
static int64_t measured_us;
static double energy_wh;
static int64_t next_report_us;
static uint32_t boot_id;
static char report_id[26];
static char report_json[640];
static int64_t report_expiry;
static const char *report_kind;

static bool persist(void)
{
    storage_ok = storage_ok &&
        nvs_set_blob(nvs, "journal", &journal, sizeof(journal)) == ESP_OK &&
        nvs_commit(nvs) == ESP_OK;
    return storage_ok;
}

static bool valid_route(void)
{
#ifdef CONFIG_SC_MQTT_PUBLIC
    const char *route = ROUTE;
    return strlen(route) == 24 && !strncmp(route, "SC_TEST_", 8) &&
        strspn(route + 8, "0123456789abcdef") == 16;
#else
    return true;
#endif
}

static bool decode_key(void)
{
    const char *hex = CONFIG_SC_PAYMENT_KEY;
    if (!valid_route() || strlen(DEVICE) != 8 || strncmp(DEVICE, "ESP_", 4) ||
        strspn(DEVICE + 4, "0123456789") != 4 || strlen(hex) != 64 ||
        strspn(hex, "0123456789abcdefABCDEF") != 64) {
        return false;
    }
    for (size_t i = 0; i < sizeof(key); i++) {
        char pair[] = {hex[2*i], hex[2*i+1], 0};
        key[i] = (unsigned char)strtoul(pair, NULL, 16);
    }
    return true;
}

void station_payment_init(void)
{
    ESP_ERROR_CHECK(gpio_set_level(RELAY, 0));
    gpio_config_t config = {
        .pin_bit_mask = 1ULL << RELAY,
        .mode = GPIO_MODE_OUTPUT,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&config));
    ESP_ERROR_CHECK(gpio_set_level(RELAY, 0));

    // An NVS failure must never erase the replay journal.
    ESP_ERROR_CHECK(nvs_flash_init());
    inbox = xQueueCreate(INBOX_CAPACITY, sizeof(packet_t));
    boot_id = esp_random();
    if (!inbox || !decode_key() || nvs_open("sc_payment", NVS_READWRITE, &nvs) != ESP_OK) {
        ESP_LOGW(TAG, "Payment unavailable: check device ID, HMAC key and NVS");
        return;
    }
    size_t size = sizeof(journal);
    esp_err_t result = nvs_get_blob(nvs, "journal", &journal, &size);
    if (result != ESP_ERR_NVS_NOT_FOUND &&
        (result != ESP_OK || size != sizeof(journal) || journal.phase > ABORTED)) {
        ESP_LOGE(TAG, "Payment journal unavailable");
        return;
    }
    storage_ok = true;
    seq = journal.reserved_seq;
    if (journal.phase == CHARGING) {
        ESP_LOGW(TAG, "Interrupted session %s; relay remains off", journal.session);
        journal.phase = ABORTED;
        persist();
    }
}

static void reset_report(void)
{
    report_json[0] = '\0';
    next_report_us = 0;
}

static int64_t allocate_sequence(void)
{
    if (seq >= COUNTER_MAX - COUNTER_BLOCK) {
        return 0;
    }
    if (seq == journal.reserved_seq) {
        journal.reserved_seq += COUNTER_BLOCK;
        if (!persist()) {
            return 0;
        }
    }
    return ++seq;
}

static bool same_hex(const char *actual, const char *expected)
{
    if (!actual || strlen(actual) != 64) {
        return false;
    }
    unsigned char difference = 0;
    for (size_t i = 0; i < 64; i++) {
        difference |= (unsigned char)(actual[i] ^ expected[i]);
    }
    return difference == 0;
}

static bool sign(char result[65], const char *canonical)
{
    unsigned char digest[32];
    const mbedtls_md_info_t *md = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    if (!md || mbedtls_md_hmac(md, key, sizeof(key),
            (const unsigned char *)canonical, strlen(canonical), digest)) {
        return false;
    }
    for (size_t i = 0; i < sizeof(digest); i++) {
        snprintf(result + i * 2, 3, "%02x", digest[i]);
    }
    return true;
}

static bool ascii(const char *str, size_t max)
{
    if (!str || strlen(str) > max) {
        return false;
    }
    for (; *str; str++) {
        if (*str < ' ' || *str > '~') {
            return false;
        }
    }
    return true;
}

static const char *field(const cJSON *obj, const char *name, size_t max)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(obj, name);
    return cJSON_IsString(item) && ascii(item->valuestring, max) ? item->valuestring : NULL;
}

static int64_t number(const cJSON *obj, const char *name)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(obj, name);
    if (!cJSON_IsNumber(item) || !isfinite(item->valuedouble) ||
        item->valuedouble < 0 || item->valuedouble > COUNTER_MAX) {
        return -1;
    }
    int64_t integer = (int64_t)item->valuedouble;
    return integer == item->valuedouble ? integer : -1;
}

static bool unique_fields(const cJSON *obj, int expected)
{
    if (!cJSON_IsObject(obj) || cJSON_GetArraySize(obj) != expected) {
        return false;
    }
    for (const cJSON *item = obj->child; item; item = item->next) {
        for (const cJSON *other = item->next; other; other = other->next) {
            if (!strcmp(item->string, other->string)) {
                return false;
            }
        }
    }
    return true;
}

static void message_id(char id[26])
{
    snprintf(id, 26, "%08lx%08lx-%08lx", (unsigned long)boot_id,
             (unsigned long)esp_random(), (unsigned long)esp_random());
}

static bool valid_message_id(const char *id)
{
    return id && strlen(id) == 25 && id[16] == '-' &&
        strspn(id, "0123456789abcdef") == 16 &&
        strspn(id + 17, "0123456789abcdef") == 8;
}

static void send_ack(esp_mqtt_client_handle_t client, const char *kind, const char *reference, bool accepted)
{
    char id[26], signature[65], canonical[240], json[400];
    const char *status = accepted ? "SUCCESS" : "FAILED";
    bool station = !strcmp(kind, "station");
    message_id(id);
    snprintf(canonical, sizeof(canonical), "SC-PAYMENT-1\nack\n2\n%s\n%s\n%s\n%s\n%s\n%s%s",
             id, ROUTE, DEVICE, reference, kind, status, station ? "\n" FW_VERSION : "");
    if (!sign(signature, canonical)) {
        return;
    }
    snprintf(json, sizeof(json),
             "{\"protocol_version\":2,\"message_id\":\"%s\",\"device\":\"%s\",\"logical_device\":\"%s\","
             "\"acked_message_id\":\"%s\",\"acked_type\":\"%s\",\"status\":\"%s\",\"signature\":\"%s\"%s}",
             id, ROUTE, DEVICE, reference, kind, status, signature,
             station ? ",\"firmware_version\":\"" FW_VERSION "\"" : "");
    esp_mqtt_client_enqueue(client, PAYMENT "ack", json, 0, 1, 0, true);
}

static bool safe_meter(const power_meter_t *meter)
{
    return meter && isfinite(meter->Vrms) && isfinite(meter->Irms) && isfinite(meter->P)
        && meter->Vrms >= 0 && meter->Vrms <= 500 && meter->Irms >= 0 && meter->Irms <= 100
        && meter->P >= 0 && meter->P <= 50000;
}

static void finish(phase_t phase)
{
    ESP_ERROR_CHECK(gpio_set_level(RELAY, 0));
    relay_on = false;
    ESP_LOGI(TAG, "%s session %s; relay off", phase == DONE ? "Finished" : "Aborted", journal.session);
    journal.phase = phase;
    persist();
    reset_report();
    display_show_done();
}

static void clear_session(void)
{
    journal.phase = IDLE;
    journal.session[0] = '\0';
    journal.payload[0] = '\0';
    journal.qr_expiry = 0;
    persist();
    energy_wh = 0;
    reset_report();
    display_show_payment();
}

static void process_packet(esp_mqtt_client_handle_t client, const packet_t *packet, int64_t now,
                           const power_meter_t *meter)
{
    const char *kind = packet->kind;
    bool qr = !strcmp(kind, "qr");
    bool start = !strcmp(kind, "start");
    bool binding = !strcmp(kind, "station");
    int expected = qr ? 11 : start ? 10 : binding ? 7 : 8;
    cJSON *obj = cJSON_ParseWithOpts(packet->json, NULL, true);
    if (!unique_fields(obj, expected)) {
        cJSON_Delete(obj);
        return;
    }

    const char *id = field(obj, "message_id", 25);
    const char *device = field(obj, "device", 31);
    const char *logical = field(obj, "logical_device", 8);
    const char *signature = field(obj, "signature", 64);
    if (!valid_message_id(id) || !device || strcmp(device, ROUTE) ||
        !logical || strcmp(logical, DEVICE) || number(obj, "protocol_version") != 2) {
        cJSON_Delete(obj);
        return;
    }

    char canonical[600], digest[65];
    int prefix = snprintf(canonical, sizeof(canonical), "SC-PAYMENT-1\n%s\n2\n%s\n%s\n%s",
                          kind, id, device, logical);
    char *fields = canonical + prefix;
    size_t space = sizeof(canonical) - (size_t)prefix;
    int64_t expires = number(obj, "expires_at");
    int64_t command_seq = number(obj, "seq");
    int64_t binding_flag = number(obj, "assigned");
    const char *session = field(obj, "session_id", 8);
    const char *memo = field(obj, "payment_content", 25);
    const char *payload = field(obj, "qr_payload", sizeof(journal.payload) - 1);
    const char *reference = field(obj, "acked_message_id", 25);
    const char *acked_type = field(obj, "acked_type", 5);
    const char *status = field(obj, "status", 7);
    int written = -1;

    if (binding && expires > now && expires <= now + 25 && binding_flag >= 0 && binding_flag <= 1) {
        written = snprintf(fields, space, "\n%lld\n%lld", (long long)binding_flag, (long long)expires);
    } else if ((qr || start) && expires > now && expires <= now + (qr ? 600 : 90) &&
               command_seq > 0 && number(obj, "amount_vnd") == AMOUNT &&
               session && strlen(session) == 8 && strspn(session, "0123456789ABCDEF") == 8) {
        if (qr && memo && memo[0] && payload && payload[0]) {
            written = snprintf(fields, space, "\n%s\n%d\n%s\n%s\n%lld\n%lld",
                               session, AMOUNT, memo, payload, (long long)expires, (long long)command_seq);
        } else if (start && number(obj, "port") == 1) {
            written = snprintf(fields, space, "\n%s\n%d\n1\n%lld\n%lld",
                               session, AMOUNT, (long long)expires, (long long)command_seq);
        }
    } else if (!binding && !qr && !start && valid_message_id(reference) && acked_type && status) {
        written = snprintf(fields, space, "\n%s\n%s\n%s", reference, acked_type, status);
    }

    if (written < 0 || (size_t)written >= space || !sign(digest, canonical) || !same_hex(signature, digest)) {
        cJSON_Delete(obj);
        return;
    }

    if (binding) {
        if (expires > last_binding) {
            last_binding = expires;
            binding_deadline_us = esp_timer_get_time() + (expires - now) * 1000000;
            if (assigned != (binding_flag == 1)) {
                ESP_LOGI(TAG, "Station binding %s for %s", binding_flag ? "received" : "removed", DEVICE);
            }
            assigned = binding_flag == 1;
            display_set_station(assigned ? DEVICE : "");
            if (!assigned && relay_on) {
                finish(ABORTED);
            } else if (!assigned && journal.phase == QR) {
                clear_session();
            }
        }
        if (expires == last_binding && assigned == (binding_flag == 1)) {
            send_ack(client, "station", id, true);
        }
    } else if (!qr && !start) {
        if ((journal.phase == DONE || journal.phase == ABORTED) && report_kind &&
            !strcmp(status, "SUCCESS") && !strcmp(reference, report_id) &&
            !strcmp(acked_type, report_kind)) {
            clear_session();
        }
    } else if (command_seq == journal.web_seq && !strcmp(id, journal.message_id) &&
               same_hex(signature, journal.signature)) {
        bool accepted = start ? journal.phase == CHARGING || journal.phase == DONE
                              : assigned && journal.phase == QR;
        send_ack(client, kind, id, accepted);
    } else if (command_seq > journal.web_seq && assigned && last_binding > now && safe_meter(meter)) {
        bool can_start = start && journal.phase == QR && journal.qr_expiry > now &&
            !strcmp(session, journal.session) && !relay_on;
        bool can_show = qr && (journal.phase == IDLE ||
            (journal.phase == QR && !strcmp(session, journal.session)));
        if (can_show && !display_show_vietqr(payload)) {
            send_ack(client, kind, id, false);
        } else if (can_show || can_start) {
            journal.web_seq = command_seq;
            strcpy(journal.message_id, id);
            strcpy(journal.signature, signature);
            strcpy(journal.session, session);
            journal.phase = can_start ? CHARGING : QR;
            if (can_show) {
                journal.qr_expiry = expires;
                strcpy(journal.payload, payload);
            }
            if (persist()) {
                if (can_start) {
                    display_show_charging(AMOUNT, TARGET_WH);
                    if (gpio_set_level(RELAY, 1) == ESP_OK) {
                        relay_on = true;
                        ESP_LOGI(TAG, "Charging session %s", journal.session);
                        energy_wh = 0;
                        measured_us = started_us = esp_timer_get_time();
                    } else {
                        finish(ABORTED);
                    }
                } else {
                    ESP_LOGI(TAG, "VietQR displayed for session %s", journal.session);
                }
                reset_report();
                send_ack(client, kind, id, can_show || relay_on);
            } else {
                display_show_payment();
            }
        }
    }
    cJSON_Delete(obj);
}

static void heartbeat(esp_mqtt_client_handle_t client, int64_t uptime_us, bool sensor_ok)
{
    char id[26], json[520];
    wifi_ap_record_t ap;
    int rssi = esp_wifi_sta_get_ap_info(&ap) == ESP_OK ? ap.rssi : 0;
    message_id(id);
    snprintf(json, sizeof(json),
        "{\"protocol_version\":2,\"message_type\":\"heartbeat\",\"message_id\":\"%s\","
        "\"device\":\"%s\",\"logical_device\":\"%s\",\"firmware_version\":\"" FW_VERSION "\","
        "\"uptime_ms\":%lld,\"free_heap\":%lu,\"min_free_heap\":%lu,\"rssi\":%d,"
        "\"dropped_messages\":0,\"reset_reason\":%d,\"mqtt_connected\":true,"
        "\"relay_on\":%s,\"sensor_status\":\"%s\",\"display_status\":\"OK\",\"mode\":\"NORMAL\"}",
        id, ROUTE, DEVICE, (long long)(uptime_us / 1000),
        (unsigned long)esp_get_free_heap_size(), (unsigned long)esp_get_minimum_free_heap_size(),
        rssi > 0 ? 0 : rssi, esp_reset_reason(), relay_on ? "true" : "false", sensor_ok ? "OK" : "ERROR");
    esp_mqtt_client_enqueue(client, HEARTBEAT, json, 0, 1, 0, true);
}

static void publish_state(esp_mqtt_client_handle_t client, int64_t now, bool sync)
{
    bool terminal = journal.phase == DONE || journal.phase == ABORTED;
    if (!terminal || !report_json[0] || report_expiry <= now + 5) {
        const char *states[] = {"READY", "QR_DISPLAYED", "CHARGING", "DONE", "ABORTED"};
        const char *status = states[journal.phase];
        const char *session = journal.phase == IDLE ? "" : journal.session;
        char signature[65], canonical[350], energy[24];
        int64_t state_seq = allocate_sequence();
        if (!state_seq) {
            return;
        }
        report_kind = sync ? "sync" : "state";
        report_expiry = now + 60;
        message_id(report_id);
        snprintf(energy, sizeof(energy), "%.3f", energy_wh);
        snprintf(canonical, sizeof(canonical),
                 "SC-PAYMENT-1\n%s\n2\n%s\n%s\n%s\n%s\n%s\n%s\n%lld\n%lld",
                 report_kind, report_id, ROUTE, DEVICE, session, status, energy,
                 (long long)report_expiry, (long long)state_seq);
        if (!sign(signature, canonical)) {
            return;
        }
        snprintf(report_json, sizeof(report_json),
                 "{\"protocol_version\":2,\"message_id\":\"%s\",\"device\":\"%s\",\"logical_device\":\"%s\","
                 "\"session_id\":\"%s\",\"status\":\"%s\",\"energy_wh\":\"%s\",\"expires_at\":%lld,"
                 "\"seq\":%lld,\"signature\":\"%s\"}",
                 report_id, ROUTE, DEVICE, session, status, energy,
                 (long long)report_expiry, (long long)state_seq, signature);
    }
    char topic[sizeof(PAYMENT "state")];
    snprintf(topic, sizeof(topic), PAYMENT "%s", report_kind);
    esp_mqtt_client_enqueue(client, topic, report_json, 0, 1, 0, true);
}

void station_payment_tick(esp_mqtt_client_handle_t client, const power_meter_t *meter)
{
    static bool was_online;
    static bool sync_pending;
    static bool restored;
    static int64_t next_heartbeat_us;

    int64_t now = time(NULL);
    int64_t us = esp_timer_get_time();
    bool connected = client && atomic_load(&online);
    bool clock_ok = now >= 1700000000;
    bool meter_ok = safe_meter(meter);

    if (relay_on) {
        int64_t elapsed = us - measured_us;
        if (!storage_ok || !clock_ok || !meter_ok || now >= last_binding || us >= binding_deadline_us ||
            elapsed > 3000000 || us - started_us >= MAX_CHARGE_US) {
            finish(ABORTED);
        } else {
            measured_us = us;
            energy_wh += meter->P * elapsed / 3600000000.0;
            display_update_energy(energy_wh, TARGET_WH);
            if (energy_wh >= TARGET_WH) {
                finish(DONE);
            }
        }
    }
    if (was_online != connected) {
        display_set_server_connected(connected);
    }
    if (!connected) {
        was_online = false;
    } else if (!was_online) {
        was_online = true;
        sync_pending = true;
        next_heartbeat_us = 0;
        reset_report();
    }
    if (connected && valid_route() && us >= next_heartbeat_us) {
        heartbeat(client, us, meter_ok);
        next_heartbeat_us = us + 8000000;
    }
    if (assigned && (!storage_ok || !clock_ok || now >= last_binding || us >= binding_deadline_us)) {
        assigned = false;
        display_set_station("");
        display_show_payment();
        restored = false;
        if (!clock_ok) {
            last_binding = 0;
        }
    }
    if (!storage_ok || !clock_ok) {
        return;
    }
    if (journal.phase == QR && journal.qr_expiry <= now) {
        clear_session();
    }
    packet_t packet;
    for (int count = 0; connected && count < INBOX_CAPACITY &&
         xQueueReceive(inbox, &packet, 0) == pdTRUE; count++) {
        process_packet(client, &packet, now, meter);
    }
    if (!restored && assigned && journal.phase == QR) {
        restored = display_show_vietqr(journal.payload);
    }
    bool reportable = journal.phase == DONE || journal.phase == ABORTED ||
        (assigned && meter_ok && (journal.phase != QR || restored));
    if (connected && reportable && us >= next_report_us) {
        publish_state(client, now, sync_pending);
        sync_pending = false;
        next_report_us = us + 8000000;
    }
}

void station_payment_mqtt_event(esp_mqtt_event_handle_t event)
{
    if (event->event_id == MQTT_EVENT_CONNECTED) {
        if (inbox && valid_route()) {
            xQueueReset(inbox);
            esp_mqtt_client_subscribe(event->client, PAYMENT "station", 1);
            esp_mqtt_client_subscribe(event->client, PAYMENT "qr", 1);
            esp_mqtt_client_subscribe(event->client, PAYMENT "start", 1);
            esp_mqtt_client_subscribe(event->client, PAYMENT "ack", 1);
        }
        atomic_store(&online, true);
    } else if (event->event_id == MQTT_EVENT_DISCONNECTED) {
        atomic_store(&online, false);
    } else if (event->event_id == MQTT_EVENT_DATA && inbox && !event->retain &&
               event->current_data_offset == 0 && event->data_len == event->total_data_len &&
               event->data_len > 0 && (size_t)event->data_len < sizeof(((packet_t *)0)->json) &&
               !memchr(event->data, 0, event->data_len)) {
        const char *kinds[] = {"station", "qr", "start", "ack"};
        size_t prefix_len = sizeof(PAYMENT) - 1;
        if ((size_t)event->topic_len <= prefix_len || strncmp(event->topic, PAYMENT, prefix_len)) {
            return;
        }
        const char *kind = event->topic + prefix_len;
        size_t length = event->topic_len - prefix_len;
        for (size_t i = 0; i < sizeof(kinds) / sizeof(kinds[0]); i++) {
            if (length == strlen(kinds[i]) && !strncmp(kind, kinds[i], length)) {
                packet_t packet = {0};
                strcpy(packet.kind, kinds[i]);
                memcpy(packet.json, event->data, event->data_len);
                xQueueSend(inbox, &packet, 0);
                return;
            }
        }
    }
}
