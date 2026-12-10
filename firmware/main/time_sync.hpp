#pragma once

// One-shot network time: join the Wi-Fi network described by /sdcard/WIFI.TXT (`ssid=`, `pass=`, optional
// `ntp=`), take one SNTP reply, hand it to the clock (ClockSource::kSntp, error 0) and shut the radio
// down again. Best-effort: a missing file, a refused association or a silent server all end the same way,
// with the clock as it was, and nothing blocks the recorder.
//
// Cost: association is ~1-3 s on this board and the reply arrives ~100 ms later; the radio is then
// stopped, so a recording made afterwards runs exactly as before. It never starts while a session is
// running — the Wi-Fi task shares core 0 with the USB/I2S path.
void time_sync_start_once();

// True while the sync task is alive (for the screen / debugging).
bool time_sync_running();

// Result of the last attempt: the source it set, or why it gave up. Empty before the first attempt ends.
const char *time_sync_outcome();
