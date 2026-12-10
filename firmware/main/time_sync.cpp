#include "time_sync.hpp"

#include <atomic>
#include <cstdio>
#include <cstring>
#include <ctime>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_sntp.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "clock.hpp"
#include "recorder.hpp"

namespace {

const char *TAG = "time_sync";
constexpr char kWifiFile[] = "/sdcard/WIFI.TXT";
constexpr char kDefaultNtp[] = "pool.ntp.org";
constexpr int kConnectTimeoutMs = 12000;
constexpr int kSyncTimeoutMs = 8000;
// esp_wifi + netif + lwip need this much heap to come up. The recorder takes as much of the heap as it can
// for its FIFOs (MYPLAUD_FIFO_LOG2), so there is a real chance the radio cannot start on a given build:
// better to say so than to fail inside the driver.
constexpr size_t kMinFreeHeap = 96 * 1024;
// Below this the reply is not a date but a broken packet or a server that never answered.
constexpr time_t kMinPlausible = 1'600'000'000;

struct Creds {
    char ssid[33] = {};
    char pass[65] = {};
    char ntp[64] = {};
};

std::atomic<bool> s_running{false};
std::atomic<bool> s_got_ip{false};
std::atomic<bool> s_synced{false};
char s_outcome[48] = {};

SemaphoreHandle_t s_done = nullptr;
esp_netif_t *s_netif = nullptr;

void set_outcome(const char *what) {
    std::snprintf(s_outcome, sizeof(s_outcome), "%s", what);
}

// `ssid=` / `pass=` / `ntp=`, one per line. The file is written by the computer while the card is
// mounted (the same way CLOCK.TXT is), so no secret has to live in flash or in sdkconfig.
bool load_creds(Creds *c) {
    if (!recorder_mount_card()) {
        set_outcome("no card");
        return false;
    }
    FILE *f = std::fopen(kWifiFile, "r");
    if (f == nullptr) {
        set_outcome("no WIFI.TXT");
        return false;
    }
    char line[128];
    std::snprintf(c->ntp, sizeof(c->ntp), "%s", kDefaultNtp);
    while (std::fgets(line, sizeof(line), f) != nullptr) {
        if (std::sscanf(line, "ssid=%32[^\n]", c->ssid) == 1 && std::strlen(c->ssid) > 0) continue;
        if (std::sscanf(line, "pass=%64[^\n]", c->pass) == 1) continue;
        if (std::sscanf(line, "ntp=%63[^\n]", c->ntp) == 1) continue;
    }
    std::fclose(f);
    // A trailing \r from a file written on another system would become part of the password.
    for (char *p = c->pass; *p; ++p)
        if (*p == '\r' || *p == '\n') *p = '\0';
    for (char *p = c->ssid; *p; ++p)
        if (*p == '\r' || *p == '\n') *p = '\0';
    if (c->ssid[0] == '\0') {
        set_outcome("WIFI.TXT has no ssid");
        return false;
    }
    return true;
}

void on_wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_got_ip.store(false);
        if (s_done) xSemaphoreGive(s_done);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        auto *event = static_cast<ip_event_got_ip_t *>(data);
        ESP_LOGI(TAG, "got ip " IPSTR, IP2STR(&event->ip_info.ip));
        s_got_ip.store(true);
        if (s_done) xSemaphoreGive(s_done);
    }
}

void on_time_synced(struct timeval *tv) {
    s_synced.store(true);
    if (s_done) xSemaphoreGive(s_done);
}

// Bring the station up and wait for an address. Returns false on timeout or a refused association.
bool join(const Creds &c) {
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    if (esp_wifi_init(&init) != ESP_OK) {
        set_outcome("wifi init failed");
        return false;
    }
    // The credentials are in the file, not in NVS, so the driver keeps nothing on the device.
    if (esp_wifi_set_storage(WIFI_STORAGE_RAM) != ESP_OK) { /* not fatal */ }
    wifi_config_t cfg = {};
    std::strncpy(reinterpret_cast<char *>(cfg.sta.ssid), c.ssid, sizeof(cfg.sta.ssid) - 1);
    std::strncpy(reinterpret_cast<char *>(cfg.sta.password), c.pass, sizeof(cfg.sta.password) - 1);
    cfg.sta.threshold.authmode = c.pass[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    esp_err_t err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err == ESP_OK) err = esp_wifi_set_config(WIFI_IF_STA, &cfg);
    s_got_ip.store(false);
    if (err == ESP_OK) err = esp_wifi_start();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "station start failed: %s", esp_err_to_name(err));
        set_outcome("station start failed");
        return false;
    }
    // The event handler gives the semaphore on GOT_IP and on DISCONNECTED, so a wrong password ends the
    // wait at once instead of sitting out the timeout.
    const int waited = xSemaphoreTake(s_done, pdMS_TO_TICKS(kConnectTimeoutMs)) == pdTRUE;
    if (!s_got_ip.load()) {
        ESP_LOGW(TAG, "no address%s", waited ? " (disconnected)" : " (timeout)");
        set_outcome(c.pass[0] ? "association failed" : "no address");
        return false;
    }
    return true;
}

void sync_once() {
    Creds c;
    if (!load_creds(&c)) {
        ESP_LOGW(TAG, "%s", s_outcome);
        return;
    }
    ESP_LOGI(TAG, "joining \"%s\", ntp %s", c.ssid, c.ntp);
    // The recorder owns the card from its first session on; the Wi-Fi stack does not touch the filesystem
    // while joining, and the SD writes of a running session are never interrupted because the sync does
    // not start then (see time_sync_start_once).
    if (!join(c)) return;

    s_synced.store(false);
    esp_sntp_setoperatingmode(ESP_SNTP_OPMODE_POLL);
    esp_sntp_setservername(0, c.ntp);
    sntp_set_time_sync_notification_cb(on_time_synced);
    esp_sntp_init();
    const bool replied = xSemaphoreTake(s_done, pdMS_TO_TICKS(kSyncTimeoutMs)) == pdTRUE && s_synced.load();
    esp_sntp_stop();
    if (!replied) {
        ESP_LOGW(TAG, "no reply from %s", c.ntp);
        set_outcome("no ntp reply");
        return;
    }
    const time_t now = time(nullptr);
    if (now < kMinPlausible) {
        set_outcome("reply not plausible");
        return;
    }
    // SNTP already wrote the time into the system clock; this records where it came from and measures
    // the drift of the RC clock against it (clock.cpp).
    clock_set(now, ClockSource::kSntp, 0);
    char iso[24];
    clock_format_at(now, "%Y-%m-%d %H:%M:%S", iso, sizeof(iso));
    ESP_LOGI(TAG, "clock synced: %s", iso);
    set_outcome("synced");
}

void sync_task(void *) {
    s_running.store(true);
    if (recorder_info().state != RecorderState::Idle) {
        set_outcome("recording, skipped");
        s_running.store(false);
        vTaskDelete(nullptr);
        return;
    }
    const size_t free_heap = esp_get_free_heap_size();
    if (free_heap < kMinFreeHeap) {
        ESP_LOGW(TAG, "%u B free heap, need %u for the radio: skipped", (unsigned)free_heap,
                 (unsigned)kMinFreeHeap);
        set_outcome("not enough heap");
        s_running.store(false);
        vTaskDelete(nullptr);
        return;
    }
    if (esp_netif_init() != ESP_OK) {
        set_outcome("netif init failed");
    } else {
        esp_event_loop_create_default();
        s_netif = esp_netif_create_default_wifi_sta();
        s_done = xSemaphoreCreateBinary();
        esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi_event, nullptr, nullptr);
        esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi_event, nullptr, nullptr);
        if (s_done == nullptr || s_netif == nullptr) {
            set_outcome("netif setup failed");
        } else {
            sync_once();
        }
    }
    // The radio is stopped before the task exits: its current draw and the PHY's share of core 0 are
    // worth more than a second sync nobody asked for.
    esp_wifi_stop();
    esp_wifi_deinit();
    s_running.store(false);
    ESP_LOGI(TAG, "done: %s", s_outcome);
    vTaskDelete(nullptr);
}

}  // namespace

void time_sync_start_once() {
    if (s_running.load()) return;
    // Low priority and its own stack: the sync must never compete with the I2S or writer tasks.
    xTaskCreate(sync_task, "wifi_time", 4096, nullptr, 3, nullptr);
}

bool time_sync_running() { return s_running.load(); }

const char *time_sync_outcome() { return s_outcome; }
