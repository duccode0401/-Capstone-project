#include "power_meter.h"
#include "display_lvgl.h"
#include "wifi_mqtt.h"
#include "sc_core.h"
#include "station_payment.h"
#include "sc_storage.h"
#include "sc_provisioning.h"
#include "sdkconfig.h"
#include <time.h>
#include <stdio.h>
#include <string.h>
#include <math.h>
#include "driver/gpio.h"
#include "esp_attr.h"
#include "soc/gpio_reg.h"
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "esp_system.h"

#define CHARGE_RELAY_GPIO GPIO_NUM_25
static bool healthy, sample_valid;
static int64_t boot_started_us;
static unsigned good_samples;
typedef struct { power_meter_t meter; double total, accumulated; bool charging, valid; } snapshot_t;
static snapshot_t snapshot;
static portMUX_TYPE snapshot_lock=portMUX_INITIALIZER_UNLOCKED;

/* The task watchdog invokes this in ISR context before the panic/reset. */
void IRAM_ATTR esp_task_wdt_isr_user_handler(void)
{
    REG_WRITE(GPIO_OUT_W1TC_REG,1U << CHARGE_RELAY_GPIO);
}
static void telemetry_task(void *arg)
{
    TickType_t wake=xTaskGetTickCount();
    int64_t previous_us=esp_timer_get_time();
    double previous_wh=0;
    while(1) {
        vTaskDelayUntil(&wake,pdMS_TO_TICKS(10000));
        snapshot_t s;
        portENTER_CRITICAL(&snapshot_lock); s=snapshot; portEXIT_CRITICAL(&snapshot_lock);
        int64_t now=esp_timer_get_time();
        double interval=(now-previous_us)/1000000.0;
        char json[640];
        snprintf(json,sizeof(json),
        "{\"port\":1,\"voltage_v\":%.3f,\"current_a\":%.4f,"
        "\"power_w\":%.3f,\"energy_total_wh\":%.6f,\"energy_delta_wh\":%.6f,"
        "\"charging\":%s,\"status\":\"%s\",\"interval_s\":%.3f}",
        (double)s.meter.Vrms,(double)s.meter.Irms,(double)s.meter.P,
        s.total,s.accumulated-previous_wh,s.charging?"true":"false",
        s.charging?"CHARGING":"IDLE",interval);
        if(s.valid) sc_publish(SC_BASE "telemetry",json,false);
        previous_wh=s.accumulated; previous_us=now;
        sc_memory_log();
    }
}
static void confirm_startup(void)
{
    if(healthy || good_samples<5 || esp_timer_get_time()-boot_started_us<30000000LL ||
       !display_is_healthy()) return;
    healthy=true;
    sc_log("INFO","HEALTHY","Application startup health checks passed");
}
void app_main(void)
{
    /* Configure OFF before LVGL, NVS, ADC or any network initialization. */
    sc_relay_off();
    ESP_ERROR_CHECK(storage_init());
    ESP_ERROR_CHECK(sc_init());
#ifdef CONFIG_HEADLESS_TEST_MODE
    sc_network_start_headless();
    sc_log("INFO","HEALTHY","Headless application running with relay disabled");
    return;
#endif
    ESP_ERROR_CHECK(display_lvgl_init());
    ESP_ERROR_CHECK(power_meter_init());
    station_payment_init();
    sc_set_payment_handler(station_payment_mqtt_event);
    wifi_init_sta();
    ESP_ERROR_CHECK(esp_task_wdt_add(NULL));
    power_meter_t meter={0};
    boot_started_us=esp_timer_get_time();
    ESP_ERROR_CHECK(xTaskCreate(telemetry_task,"telemetry",4096,NULL,2,NULL)==pdPASS?ESP_OK:ESP_ERR_NO_MEM);
    sc_memory_log();
    int64_t last_memory_log=esp_timer_get_time();
    bool was_setting_up=false;
    while(1) {
        bool setting_up=provisioning_active();
        if(was_setting_up && !setting_up) display_end_wifi_setup();
        was_setting_up=setting_up;
        station_payment_check_connection();
        esp_err_t e=power_meter_get(&meter);
        sample_valid=e==ESP_OK && isfinite(meter.P) && isfinite(meter.Irms) && isfinite(meter.Vrms);
        if(!sample_valid) {
            good_samples=0;
            static int64_t next_sensor_log;
            int64_t now=esp_timer_get_time();
            if(now>=next_sensor_log) {
                sc_log("ERROR","SENSOR_ERROR","ADC measurement failed; relay OFF");
                next_sensor_log=now+10000000;
            }
        } else {
            good_samples++;
            display_update_power(meter.Irms,meter.Vrms,meter.P);
        }
        sc_set_health(sample_valid,display_is_healthy());
        confirm_startup();
        station_payment_tick(sc_payment_client(), healthy && sample_valid ? &meter : NULL);
        portENTER_CRITICAL(&snapshot_lock);
        snapshot=(snapshot_t){.meter=meter,.total=station_payment_energy(),
                              .accumulated=station_payment_lifetime_energy(),
                              .charging=station_payment_charging(),.valid=sample_valid};
        portEXIT_CRITICAL(&snapshot_lock);
        ESP_ERROR_CHECK(esp_task_wdt_reset());
        if(esp_timer_get_time()-last_memory_log>=10000000LL) {
            sc_memory_log(); last_memory_log=esp_timer_get_time();
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
