#include "display_lvgl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "power_meter.h"
#include "station_payment.h"
#include "wifi_mqtt.h"

void app_main(void)
{
    station_payment_init();
    ESP_ERROR_CHECK(display_lvgl_init());
    ESP_ERROR_CHECK(power_meter_init());
    wifi_init_sta();

    for (;;) {
        power_meter_t meter = {0};
        bool valid = power_meter_get(&meter) == ESP_OK;
        if (valid) {
            display_update_power(meter.Irms, meter.Vrms, meter.P);
        }
        station_payment_tick(wifi_mqtt_get_client(), valid ? &meter : NULL);
        vTaskDelay(pdMS_TO_TICKS(200));
    }
}
