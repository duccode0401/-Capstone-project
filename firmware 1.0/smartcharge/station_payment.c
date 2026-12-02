#include "station_payment.h"
#include "sc_core.h"
#include "sc_provisioning.h"
#include "esp_app_desc.h"

#include <math.h>
#include <stddef.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "cJSON.h"
#include "display_lvgl.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "mbedtls/md.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#define RELAY GPIO_NUM_25
#define DEVICE sc_logical_device()
#define ROUTE sc_routing_device()
#define PAYMENT_PREFIX SC_BASE "payment/"
#define FW_VERSION (esp_app_get_description()->version)
#define AMOUNT 10000
#define INBOX_CAPACITY 8
#define COUNTER_MAX 9007199254740991LL
#define COUNTER_BLOCK 1024
#define TARGET_WH 0.9
#define CHECKPOINT_INTERVAL_US 2000000
#define MAX_CHARGE_US (15LL * 60 * 1000000)

typedef enum { IDLE, QR, CHARGING, DONE, ABORTED, CANCELLED } phase_t;
typedef enum { NO_STOP_REASON, POWER_LOSS, RESET, LOCAL_FAULT } stop_reason_t;

typedef struct {
    int64_t web_seq;
    int64_t reserved_seq;
    int64_t qr_expiry;
    phase_t phase;
    char session[9];
    char message_id[26];
    char signature[65];
    char payload[256];
    double checkpoint_wh;
    stop_reason_t stop_reason;
    bool network_interrupted;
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
static int64_t last_checkpoint_us;
static double lifetime_wh;
static float previous_power;
static bool have_previous_power;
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
    journal.checkpoint_wh = energy_wh;
    storage_ok = storage_ok &&
        nvs_set_blob(nvs, "journal", &journal, sizeof(journal)) == ESP_OK &&
        nvs_commit(nvs) == ESP_OK;
    return storage_ok;
}

static bool decode_key(void)
{
    const char *hex = sc_config.key_hex;
    if (!sc_command_auth_ready() || strlen(hex) != 64 ||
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
    inbox = xQueueCreate(INBOX_CAPACITY, sizeof(packet_t));
    boot_id = esp_random();
    if (!inbox || !decode_key() || nvs_open("sc_payment", NVS_READWRITE, &nvs) != ESP_OK) {
        ESP_LOGW(TAG, "Payment unavailable: check device ID, HMAC key and NVS");
        return;
    }
    size_t size = sizeof(journal);
    esp_err_t result = nvs_get_blob(nvs, "journal", &journal, &size);
    if (result != ESP_ERR_NVS_NOT_FOUND &&
        (result != ESP_OK || (size != sizeof(journal) && size != offsetof(journal_t, checkpoint_wh))
         || journal.phase > CANCELLED || journal.stop_reason > LOCAL_FAULT
         || !isfinite(journal.checkpoint_wh) || journal.checkpoint_wh < 0)) {
        ESP_LOGE(TAG, "Payment journal unavailable");
        return;
    }
    storage_ok = true;
    seq = journal.reserved_seq;
    energy_wh = journal.checkpoint_wh;
    if (journal.phase == CHARGING) {
        ESP_LOGW(TAG, "Interrupted session %s; relay remains off", journal.session);
        journal.phase = ABORTED;
        esp_reset_reason_t reset = esp_reset_reason();
        journal.stop_reason = reset == ESP_RST_POWERON || reset == ESP_RST_BROWNOUT ? POWER_LOSS : RESET;
        persist();
    }
    if (journal.phase == DONE || journal.phase == ABORTED || journal.phase == CANCELLED) {
        display_show_done();
        display_update_energy(energy_wh, TARGET_WH);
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

static void payment_topic(char topic[96], const char *kind)
{
    snprintf(topic, 96, PAYMENT_PREFIX "%s/%s", ROUTE, kind);
}

static void send_ack(esp_mqtt_client_handle_t client, const char *kind, const char *reference, bool accepted)
{
    char id[26], signature[65], canonical[240], json[400];
    const char *status = accepted ? "SUCCESS" : "FAILED";
    bool station = !strcmp(kind, "station");
    message_id(id);
    snprintf(canonical, sizeof(canonical), "SC-PAYMENT-1\nack\n2\n%s\n%s\n%s\n%s\n%s\n%s%s%s",
             id, ROUTE, DEVICE, reference, kind, status, station ? "\n" : "", station ? FW_VERSION : "");
    if (!sign(signature, canonical)) {
        return;
    }
    snprintf(json, sizeof(json),
             "{\"protocol_version\":2,\"message_id\":\"%s\",\"device\":\"%s\",\"logical_device\":\"%s\","
             "\"acked_message_id\":\"%s\",\"acked_type\":\"%s\",\"status\":\"%s\",\"signature\":\"%s\"%s%s%s}",
             id, ROUTE, DEVICE, reference, kind, status, signature,
             station ? ",\"firmware_version\":\"" : "", station ? FW_VERSION : "", station ? "\"" : "");
    char topic[96];
    payment_topic(topic, "ack");
    esp_mqtt_client_enqueue(client, topic, json, 0, 1, 0, true);
}

static bool safe_meter(const power_meter_t *meter)
{
    return meter && isfinite(meter->Vrms) && isfinite(meter->Irms) && isfinite(meter->P);
}

static void finish(phase_t phase)
{
    ESP_ERROR_CHECK(gpio_set_level(RELAY, 0));
    relay_on = false;
    sc_log("INFO", "RELAY_OFF", "Charging relay OFF");
    if (phase == DONE) {
        sc_log("INFO", "CHARGE_COMPLETED", "Relay OFF, charging completed");
    } else if (phase == CANCELLED) {
        sc_log("INFO", "CHARGING_STOPPED", "Session cancelled by web; relay OFF");
    } else {
        sc_log("WARN", "CHARGING_STOPPED", "Session interrupted; relay OFF");
    }
    ESP_LOGI(TAG, "%s session %s; relay off", phase == DONE ? "Finished" : phase == CANCELLED ? "Cancelled" : "Aborted", journal.session);
    journal.phase = phase;
    journal.stop_reason = phase == ABORTED ? LOCAL_FAULT : NO_STOP_REASON;
    persist();
    reset_report();
    display_show_done();
}

void station_payment_check_connection(void)
{
    if (!relay_on) {
        return;
    }
    int64_t us = esp_timer_get_time();
    if (provisioning_active() || us - started_us >= MAX_CHARGE_US) {
        finish(ABORTED);
    }
}

static void clear_session(void)
{
    journal.phase = IDLE;
    journal.session[0] = '\0';
    journal.payload[0] = '\0';
    journal.qr_expiry = 0;
    journal.stop_reason = NO_STOP_REASON;
    journal.network_interrupted = false;
    energy_wh = 0;
    persist();
    reset_report();
    if (!assigned) {
        display_set_station("");
    }
    display_show_payment();
}

static void process_packet(esp_mqtt_client_handle_t client, const packet_t *packet, int64_t now,
                           const power_meter_t *meter)
{
    const char *kind = packet->kind;
    bool qr = !strcmp(kind, "qr");
    bool start = !strcmp(kind, "start");
    bool cancel = !strcmp(kind, "cancel");
    bool binding = !strcmp(kind, "station");
    int expected = qr ? 11 : start ? 10 : binding ? 7 : 8;
    cJSON *obj = cJSON_ParseWithOpts(packet->json, NULL, true);
    if (!unique_fields(obj, expected)) {
        cJSON_Delete(obj);
        return;
    }

    const char *id = field(obj, "message_id", 25);
    const char *device = field(obj, "device", 31);
    const char *logical = field(obj, "logical_device", 31);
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
    } else if (cancel && expires > now && expires <= now + 60 && command_seq > 0 &&
               session && strlen(session) == 8 && strspn(session, "0123456789ABCDEF") == 8) {
        written = snprintf(fields, space, "\n%s\n%lld\n%lld",
                           session, (long long)expires, (long long)command_seq);
    } else if (!binding && !qr && !start && !cancel && valid_message_id(reference) && acked_type && status) {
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
    } else if (cancel) {
        bool same_session = !strcmp(session, journal.session);
        if (command_seq > journal.web_seq && (same_session || journal.phase == IDLE)) {
            journal.web_seq = command_seq;
            strcpy(journal.message_id, id);
            strcpy(journal.signature, signature);
            strcpy(journal.session, session);
            if (journal.phase == DONE) {
                persist();
                reset_report();
            } else {
                finish(CANCELLED);
            }
        } else if (same_session && journal.phase == CANCELLED && command_seq == journal.web_seq
                   && !strcmp(id, journal.message_id) && same_hex(signature, journal.signature)) {
            reset_report();
        }
    } else if (!qr && !start) {
        if ((journal.phase == DONE || journal.phase == ABORTED || journal.phase == CANCELLED) && report_kind &&
            !strcmp(status, "SUCCESS") && !strcmp(reference, report_id) &&
            !strcmp(acked_type, report_kind)) {
            clear_session();
        }
    } else if (command_seq == journal.web_seq && !strcmp(id, journal.message_id) &&
               same_hex(signature, journal.signature)) {
        bool accepted = start ? journal.phase == CHARGING || journal.phase == DONE
                              : assigned && journal.phase == QR;
        send_ack(client, kind, id, accepted);
    } else if (command_seq > journal.web_seq && assigned && last_binding > now && safe_meter(meter) && sc_network_ready() && !provisioning_active()) {
        bool demo_qr = strncmp(journal.payload, "SMARTCHARGE DEMO - ", sizeof("SMARTCHARGE DEMO - ") - 1) == 0;
        bool can_start = start && !demo_qr && journal.phase == QR && journal.qr_expiry > now &&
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
            journal.stop_reason = NO_STOP_REASON;
            journal.network_interrupted = false;
            energy_wh = 0;
            if (can_show) {
                journal.qr_expiry = expires;
                strcpy(journal.payload, payload);
            }
            if (persist()) {
                if (can_start) {
                    display_show_charging(AMOUNT, TARGET_WH);
                    if (gpio_set_level(RELAY, 1) == ESP_OK) {
                        relay_on = true;
                        have_previous_power = false;
                        sc_log("INFO", "RELAY_ON", "Charging relay ON");
                        sc_log("INFO", "PAYMENT_ACCEPTED", "Authenticated payment accepted");
                        sc_log("INFO", "CHARGING_STARTED", "Charging session started");
                        ESP_LOGI(TAG, "Charging session %s", journal.session);
                        energy_wh = 0;
                        last_checkpoint_us = measured_us = started_us = esp_timer_get_time();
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

static void publish_state(esp_mqtt_client_handle_t client, int64_t now, bool sync)
{
    bool terminal = journal.phase == DONE || journal.phase == ABORTED || journal.phase == CANCELLED;
    if (!terminal || !report_json[0] || report_expiry <= now + 5) {
        const char *states[] = {"READY", "QR_DISPLAYED", "CHARGING", "DONE", "ABORTED", "CANCELLED"};
        const char *status = states[journal.phase];
        const char *reasons[] = {"", "POWER_LOSS", "RESET", "LOCAL_FAULT"};
        bool restored_link = journal.network_interrupted && (journal.phase == CHARGING || journal.phase == DONE);
        const char *reason = restored_link ? "MQTT_RECONNECTED" : reasons[journal.stop_reason];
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
                 "SC-PAYMENT-1\n%s\n2\n%s\n%s\n%s\n%s\n%s\n%s\n%lld\n%lld%s%s",
                 report_kind, report_id, ROUTE, DEVICE, session, status, energy,
                 (long long)report_expiry, (long long)state_seq, *reason ? "\n" : "", reason);
        if (!sign(signature, canonical)) {
            return;
        }
        snprintf(report_json, sizeof(report_json),
                 "{\"protocol_version\":2,\"message_id\":\"%s\",\"device\":\"%s\",\"logical_device\":\"%s\","
                 "\"session_id\":\"%s\",\"status\":\"%s\",\"energy_wh\":\"%s\",\"expires_at\":%lld,"
                 "\"seq\":%lld,\"signature\":\"%s\"%s%s%s}",
                 report_id, ROUTE, DEVICE, session, status, energy,
                 (long long)report_expiry, (long long)state_seq, signature,
                 *reason ? ",\"reason\":\"" : "", reason, *reason ? "\"" : "");
    }
    char topic[96];
    payment_topic(topic, report_kind);
    esp_mqtt_client_enqueue(client, topic, report_json, 0, 1, 0, true);
}

static void log_station_status(bool connected, bool clock_ok, int64_t now)
{
    enum station_status { OFFLINE, PAYMENT_UNAVAILABLE, WAITING_CLOCK, WAITING_WEB, UNASSIGNED, ASSIGNED };
    static enum station_status previous;
    enum station_status status = OFFLINE;
    if (connected) {
        if (!storage_ok) {
            status = PAYMENT_UNAVAILABLE;
        } else if (!clock_ok) {
            status = WAITING_CLOCK;
        } else if (assigned) {
            status = ASSIGNED;
        } else if (last_binding > now && binding_deadline_us > esp_timer_get_time()) {
            status = UNASSIGNED;
        } else {
            status = WAITING_WEB;
        }
    }

    if (status == previous) {
        return;
    }
    previous = status;
    switch (status) {
    case PAYMENT_UNAVAILABLE:
        ESP_LOGW(TAG, "MQTT da ket noi; kiem tra khoa HMAC va NVS cua %s", DEVICE);
        break;
    case WAITING_CLOCK:
        ESP_LOGI(TAG, "MQTT da ket noi; dang cho dong bo gio truoc khi nhan gan tru");
        break;
    case WAITING_WEB:
        ESP_LOGI(TAG, "Dang cho web xac nhan gan tru sac (%s)", DEVICE);
        break;
    case UNASSIGNED:
        ESP_LOGW(TAG, "Chua tao tru sac tren web cho %s (MQTT alias: %s)", DEVICE, ROUTE);
        break;
    case OFFLINE:
    case ASSIGNED:
        break;
    }
}

void station_payment_tick(esp_mqtt_client_handle_t client, const power_meter_t *meter)
{
    static bool was_online;
    static bool sync_pending;
    static bool restored;


    int64_t now = time(NULL);
    int64_t us = esp_timer_get_time();
    bool connected = client && atomic_load(&online) && sc_network_ready() && !provisioning_active();
    bool clock_ok = now >= 1700000000;
    bool meter_ok = safe_meter(meter);

    station_payment_check_connection();
    if (relay_on && !connected && !journal.network_interrupted) {
        journal.network_interrupted = true;
        if (!persist()) {
            finish(ABORTED);
        }
    }
    if (relay_on) {
        int64_t elapsed = us - measured_us;
        if (!storage_ok || !meter_ok || elapsed > 3000000) {
            finish(ABORTED);
        } else {
            measured_us = us;
            double dt = elapsed / 1000000.0;
            double power = have_previous_power ? (previous_power + meter->P) * 0.5 : meter->P;
            double delta = power * dt / 3600.0;
            if (delta >= 0 && isfinite(delta)) {
                energy_wh += delta;
                lifetime_wh += delta;
            }
            previous_power = meter->P;
            have_previous_power = true;
            display_update_energy(energy_wh, TARGET_WH);
            if (energy_wh >= TARGET_WH) {
                finish(DONE);
            } else if (us - last_checkpoint_us >= CHECKPOINT_INTERVAL_US &&
                       energy_wh - journal.checkpoint_wh >= 0.001) {
                last_checkpoint_us = us;
                if (!persist()) {
                    finish(ABORTED);
                }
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
        reset_report();
    }
    if (assigned && (!storage_ok || !clock_ok || now >= last_binding || us >= binding_deadline_us)) {
        assigned = false;
        if (journal.phase == IDLE || journal.phase == QR) {
            display_set_station("");
            display_show_payment();
        }
        restored = false;
        if (!clock_ok) {
            last_binding = 0;
        }
    }
    if (!storage_ok || !clock_ok) {
        log_station_status(connected, clock_ok, now);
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
    log_station_status(connected, clock_ok, now);
    if (!restored && connected && assigned && journal.phase == QR) {
        restored = display_show_vietqr(journal.payload);
    }
    bool reportable = journal.phase == DONE || journal.phase == ABORTED || journal.phase == CANCELLED ||
        (meter_ok && (journal.phase == CHARGING || (assigned && (journal.phase != QR || restored))));
    if (connected && reportable && us >= next_report_us) {
        publish_state(client, now, sync_pending);
        sync_pending = false;
        next_report_us = us + 8000000;
    }
}

void station_payment_mqtt_event(esp_mqtt_event_handle_t event)
{
    if (event->event_id == MQTT_EVENT_CONNECTED) {
        if (inbox && sc_command_auth_ready()) {
            xQueueReset(inbox);
            const char *kinds[] = {"station", "qr", "start", "cancel", "ack"};
            for (size_t i = 0; i < sizeof(kinds) / sizeof(kinds[0]); i++) {
                char topic[96];
                payment_topic(topic, kinds[i]);
                esp_mqtt_client_subscribe(event->client, topic, 1);
            }
        }
        atomic_store(&online, true);
    } else if (event->event_id == MQTT_EVENT_DISCONNECTED) {
        atomic_store(&online, false);
    } else if (event->event_id == MQTT_EVENT_DATA && inbox && !event->retain &&
               event->current_data_offset == 0 && event->data_len == event->total_data_len &&
               event->data_len > 0 && (size_t)event->data_len < sizeof(((packet_t *)0)->json) &&
               !memchr(event->data, 0, event->data_len)) {
        const char *kinds[] = {"station", "qr", "start", "cancel", "ack"};
        if (!event->topic) {
            return;
        }
        for (size_t i = 0; i < sizeof(kinds) / sizeof(kinds[0]); i++) {
            char topic[96];
            payment_topic(topic, kinds[i]);
            if ((size_t)event->topic_len == strlen(topic) && !strncmp(event->topic, topic, strlen(topic))) {
                packet_t packet = {0};
                strcpy(packet.kind, kinds[i]);
                memcpy(packet.json, event->data, event->data_len);
                xQueueSend(inbox, &packet, 0);
                return;
            }
        }
    }
}

bool station_payment_charging(void) { return relay_on; }
double station_payment_energy(void) { return energy_wh; }
double station_payment_lifetime_energy(void) { return lifetime_wh; }
