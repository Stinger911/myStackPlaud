#include "clock.hpp"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <sys/time.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "nvs.h"

namespace {

const char *TAG = "clock";
constexpr const char *kNs = "myplaud";
constexpr const char *kKeyUnix = "clk_unix";
constexpr const char *kKeySrc = "clk_src";
constexpr const char *kKeyErr = "clk_err";
constexpr const char *kKeyEspUs = "clk_esp_us";

// 2020-09-13 .. 2100-01-01: outside this a value is not a date, it is a bug or an empty file.
constexpr time_t kMinPlausible = 1'600'000'000;
constexpr time_t kMaxPlausible = 4'102'444'800;

// CET/CEST. The card is read on a computer in this zone too, so the FAT stamps (which carry local time
// and no zone at all) land on the same wall clock that Finder shows.
constexpr char kDefaultTz[] = "CET-1CEST,M3.5.0,M10.5.0/3";

// A card stamp this far in the past is stale rather than useful: it is reported, not applied.
constexpr int64_t kStaleCardS = 300;

ClockState s_state;
int64_t s_drift_s = 0;
time_t s_saved_unix = 0;        // value at the last save...
int64_t s_saved_esp_us = 0;     // ...and the monotonic timer beside it, to measure drift at the next set

bool nvs_load(time_t *unix_s, ClockState *state) {
    nvs_handle_t h;
    if (nvs_open(kNs, NVS_READONLY, &h) != ESP_OK) return false;
    int64_t saved = 0;
    uint8_t src = 0;
    int32_t err = -1;
    bool ok = nvs_get_i64(h, kKeyUnix, &saved) == ESP_OK;
    if (ok) {
        *unix_s = static_cast<time_t>(saved);
        if (nvs_get_u8(h, kKeySrc, &src) != ESP_OK) src = static_cast<uint8_t>(ClockSource::kNvs);
        if (nvs_get_i32(h, kKeyErr, &err) != ESP_OK) err = -1;
        state->source = static_cast<ClockSource>(src);
        state->error_s = err;
    }
    nvs_close(h);
    return ok && *unix_s >= kMinPlausible && *unix_s <= kMaxPlausible;
}

// settimeofday() on its own: the RTC domain keeps the boot time in its own registers, so the step
// survives a software restart but not a power-on.
void apply(time_t utc) {
    struct timeval tv = {};
    tv.tv_sec = utc;
    tv.tv_usec = 0;
    settimeofday(&tv, nullptr);
}

}  // namespace

const char *clock_source_name(ClockSource s) {
    switch (s) {
        case ClockSource::kNvs: return "nvs";
        case ClockSource::kRtc: return "rtc";
        case ClockSource::kCard: return "card";
        case ClockSource::kHost: return "host";
        case ClockSource::kSntp: return "sntp";
        default: return "none";
    }
}

bool clock_set(time_t utc, ClockSource source, int64_t error_s) {
    if (utc < kMinPlausible || utc > kMaxPlausible) {
        ESP_LOGW(TAG, "rejecting %lld as a clock value", static_cast<long long>(utc));
        return false;
    }
    // Drift of the RC-based RTC against the crystal, measured over the last interval on the monotonic
    // timer: that is the number which says whether a real RTC chip is needed.
    if (s_saved_unix > 0) {
        const int64_t elapsed_s = (esp_timer_get_time() - s_saved_esp_us) / 1'000'000;
        if (elapsed_s >= 60 && elapsed_s < 30LL * 24 * 3600) {
            const int64_t expected = static_cast<int64_t>(s_saved_unix) + elapsed_s;
            s_drift_s = static_cast<int64_t>(utc) - expected;
            ESP_LOGI(TAG, "clock was %+lld s off after %lld s", static_cast<long long>(s_drift_s),
                     static_cast<long long>(elapsed_s));
        }
    }
    apply(utc);
    s_state.source = source;
    s_state.error_s = error_s;
    ESP_LOGI(TAG, "clock set to %lld from %s (+/- %lld s)", static_cast<long long>(utc),
             clock_source_name(source), static_cast<long long>(error_s));
    clock_save();
    return true;
}

void clock_save() {
    if (!clock_valid()) return;
    s_saved_unix = clock_now();
    s_saved_esp_us = esp_timer_get_time();
    nvs_handle_t h;
    if (nvs_open(kNs, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_i64(h, kKeyUnix, static_cast<int64_t>(s_saved_unix));
    nvs_set_u8(h, kKeySrc, static_cast<uint8_t>(s_state.source));
    nvs_set_i32(h, kKeyErr, static_cast<int32_t>(s_state.error_s));
    nvs_set_i64(h, kKeyEspUs, s_saved_esp_us);
    nvs_commit(h);
    nvs_close(h);
}

void clock_seed_from_card(const char *path) {
    if (path == nullptr) return;
    FILE *f = std::fopen(path, "r");
    if (f == nullptr) return;  // no stamp on this card: nothing to do, not an error
    char line[96];
    char tz[64] = {};
    time_t stamp = 0;
    while (std::fgets(line, sizeof(line), f) != nullptr) {
        unsigned long long v = 0;
        if (std::sscanf(line, "t=%llu", &v) == 1) {
            stamp = static_cast<time_t>(v);
        } else if (std::sscanf(line, "tz=%63s", tz) == 1) {
            setenv("TZ", tz, 1);
            tzset();
        }
    }
    std::fclose(f);
    if (stamp < kMinPlausible || stamp > kMaxPlausible) {
        ESP_LOGW(TAG, "%s has no usable stamp", path);
        return;
    }
    const time_t now = time(nullptr);
    if (clock_valid()) {
        const int64_t ahead = static_cast<int64_t>(stamp) - static_cast<int64_t>(now);
        if (ahead <= 0) {
            if (-ahead > kStaleCardS)
                ESP_LOGW(TAG, "card stamp is %lld s older than the clock, not applied",
                         static_cast<long long>(-ahead));
            return;
        }
    }
    clock_set(stamp, ClockSource::kCard, -1);
}

void clock_init(const char *seed_path) {
    setenv("TZ", kDefaultTz, 1);
    tzset();

    ClockState saved;
    time_t saved_unix = 0;
    const bool have_saved = nvs_load(&saved_unix, &saved);
    const time_t now = time(nullptr);
    if (now >= kMinPlausible) {
        // The RTC counter came through the reset still counting: the value is as good as it was.
        s_state = have_saved ? saved : ClockState{ClockSource::kRtc, -1};
        s_state.source = ClockSource::kRtc;
        ESP_LOGI(TAG, "RTC kept the time: %lld (was %s, +/- %lld s)", static_cast<long long>(now),
                 clock_source_name(saved.source), static_cast<long long>(saved.error_s));
    } else if (have_saved) {
        apply(saved_unix);
        s_state = {ClockSource::kNvs, -1};
        ESP_LOGW(TAG, "power-on: restored %lld from NVS, accuracy unknown", static_cast<long long>(saved_unix));
    } else {
        ESP_LOGW(TAG, "no time source yet: files will be dated 1970/1980 until one arrives");
    }
    clock_seed_from_card(seed_path);
}

bool clock_valid() { return s_state.source != ClockSource::kNone; }

ClockState clock_state() { return s_state; }

time_t clock_now() { return time(nullptr); }

int64_t clock_drift_s() { return s_drift_s; }

bool clock_format_at(time_t utc, const char *fmt, char *out, size_t n) {
    if (utc < kMinPlausible || utc > kMaxPlausible) {
        std::snprintf(out, n, "--");
        return false;
    }
    struct tm local = {};
    localtime_r(&utc, &local);
    return std::strftime(out, n, fmt, &local) > 0;
}

bool clock_format(const char *fmt, char *out, size_t n) {
    if (!clock_valid()) {
        std::snprintf(out, n, "--");
        return false;
    }
    return clock_format_at(clock_now(), fmt, out, n);
}
