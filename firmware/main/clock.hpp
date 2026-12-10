#pragma once
#include <cstddef>
#include <cstdint>
#include <ctime>

// Wall clock for the files: the `start=` stamp in the .TXT, the date the transcription pipeline names the
// note with, and the FAT timestamps the computer shows in Finder. Nothing here feeds the recorder
// timeline: durations, drop positions and the WAV lengths stay on esp_timer_get_time(), so a clock step
// cannot move them.
//
// The ADV has neither a battery-backed RTC chip nor a network in this build, so the clock is only as good
// as the last thing that set it, and the source is carried around with the value instead of being
// assumed:
//   kCard   /sdcard/CLOCK.TXT, written by the computer while the card was mounted. Seconds at the moment
//           of writing, plus everything the device has done since.
//   kNvs    the value saved when the power went away: a floor for a date, not a date.
//   kRtc    the RTC counter came through a software restart still counting, so the clock is exactly as
//           good as it was before the restart.
//   kHost   the host over USB, kSntp the network: the two sources that are trusted to the second.
// `error_s` states how wrong the clock may be: 0 when the source was synced, -1 when nobody knows.
enum class ClockSource : uint8_t { kNone, kNvs, kRtc, kCard, kHost, kSntp };

struct ClockState {
    ClockSource source = ClockSource::kNone;
    int64_t error_s = -1;  // the clock may be off by this many seconds; -1 = unknown
};

// Timezone, then the best time available: the RTC counter when the reset left the RTC domain running,
// else the value in NVS, then `seed_path` (the card stamp, may be null or absent).
void clock_init(const char *seed_path);

// Set the clock from a source. Values outside 2020..2100 are rejected so that a garbage file cannot move
// it. Returns false when rejected. `error_s` is how accurate `utc` is.
bool clock_set(time_t utc, ClockSource source, int64_t error_s);

// Apply `t=<unix seconds>` (and an optional `tz=`) from the card. The stamp is never applied when it
// would move the clock backwards: a card written days ago says "not earlier than this", not "now".
// Call it once the card is mounted, before the session files are created.
void clock_seed_from_card(const char *path);

bool clock_valid();       // some source has set the clock
ClockState clock_state(); // source + accuracy, for the screen and the .TXT
time_t clock_now();       // unix seconds, UTC
int64_t clock_drift_s();  // drift measured by the last resync, 0 when never measured

// Local time, TZ applied (`strftime` format). Returns false, writing "--", while the clock is unset.
bool clock_format(const char *fmt, char *out, size_t n);

// The same for a given instant (a session start, kept until the .TXT is written).
bool clock_format_at(time_t utc, const char *fmt, char *out, size_t n);

void clock_save();  // persist the current value for the next power-on
const char *clock_source_name(ClockSource s);
