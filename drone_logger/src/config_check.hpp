#pragma once
#include <chrono>
#include <format>
#include <map>
#include <optional>
#include <print>
#include <set>
#include <sstream>
#include <string>
#include <vector>

#include "db_rows.hpp"

namespace drone {

// Configuration check (dji-relay spec 8.5) against the expected profile in .env:
// - the live format (w, h, fps, mime) from the phone's `frame` messages;
// - the camera settings (preset, band, camera_mode, resolution, frame_rate,
//   file_format, exposure_mode, wb_mode, color, focus_mode, subtitles) from the app's
//   camera_config_applied / camera_config_snapshot / camera_mode_changed events.
//
// Each DRONE_EXPECT_* key holds one accepted value or a comma-separated list
// (e.g. DRONE_EXPECT_FPS=59,60). An unset key is not checked. A row is written
// to drone.config_check whenever the reported value of a checked field changes;
// mismatches are also printed prominently.
//
// When a camera field is expected, the camera settings must also be reported:
// field `camera_config` gets a failing row if none arrives within
// kCameraFirstTimeout of a stream start (old app, aircraft not connected), or if
// they stop for kCameraGapTimeout (the app sends a snapshot every 30 s), and a
// passing row when they arrive again.
class ConfigChecker {
public:
    using SteadyClock = std::chrono::steady_clock;
    static constexpr auto kCameraFirstTimeout = std::chrono::seconds(45);
    static constexpr auto kCameraGapTimeout = std::chrono::seconds(90);

    void expect(const std::string& field, const std::string& accepted_csv, bool camera = false) {
        if (accepted_csv.empty()) return;
        std::vector<std::string> values;
        std::stringstream ss(accepted_csv);
        for (std::string v; std::getline(ss, v, ',');) {
            if (!v.empty()) values.push_back(v);
        }
        if (values.empty()) return;
        expected_[field] = {accepted_csv, values};
        if (camera) camera_fields_.insert(field);
    }

    bool enabled() const { return !expected_.empty(); }
    bool camera_enabled() const { return !camera_fields_.empty(); }

    // Checks one reported value; returns a row if the value changed since the last report.
    std::optional<ConfigCheckRow> report(const std::string& field, const std::string& value,
                                         WallClock::time_point wall, double mono) {
        auto it = expected_.find(field);
        if (it == expected_.end()) return std::nullopt;
        auto& last = last_[field];
        if (last && *last == value) return std::nullopt;
        last = value;

        bool ok = false;
        for (const auto& v : it->second.values) ok = ok || v == value;
        if (!ok) {
            ++mismatches_;
            std::println(stderr, "\n*** drone_logger CONFIG MISMATCH: {} = {} (expected {}) ***\n", field, value,
                         it->second.csv);
        }
        return ConfigCheckRow{wall, mono, field, it->second.csv, value, ok};
    }

    // A stream started: the camera settings are awaited again.
    void stream_started(SteadyClock::time_point now) {
        stream_start_ = now;
        camera_seen_.reset();
        camera_missing_ = false;
    }

    // Camera settings arrived. Returns a passing camera_config row if they were missing.
    std::optional<ConfigCheckRow> camera_reported(SteadyClock::time_point now, WallClock::time_point wall,
                                                  double mono) {
        camera_seen_ = now;
        if (!camera_enabled() || !camera_missing_) return std::nullopt;
        camera_missing_ = false;
        std::println(stderr, "drone_logger: camera settings reported again");
        return ConfigCheckRow{wall, mono, "camera_config", "reported", "reported", true};
    }

    // Called periodically while a stream is on. Returns a failing camera_config row
    // when the camera settings have not been reported in time.
    std::optional<ConfigCheckRow> camera_watch(SteadyClock::time_point now, WallClock::time_point wall,
                                               double mono) {
        if (!camera_enabled() || camera_missing_ || !stream_start_) return std::nullopt;
        std::string what;
        if (!camera_seen_) {
            if (now - *stream_start_ < kCameraFirstTimeout) return std::nullopt;
            what = std::format("none within {} s of the stream start", kCameraFirstTimeout.count());
        } else {
            if (now - *camera_seen_ < kCameraGapTimeout) return std::nullopt;
            what = std::format("none for {} s", kCameraGapTimeout.count());
        }
        camera_missing_ = true;
        ++mismatches_;
        std::println(stderr,
                     "\n*** drone_logger CONFIG MISMATCH: camera settings not reported ({}): camera not checked; "
                     "is the aircraft connected and the app 0.5.0 or later? ***\n",
                     what);
        return ConfigCheckRow{wall, mono, "camera_config", "reported", what, false};
    }

    // Seconds since the camera settings were last reported, for the health line.
    std::string camera_age(SteadyClock::time_point now) const {
        if (!camera_enabled()) return "off";
        if (!camera_seen_) return "-";
        return std::format("{:.0f}s", std::chrono::duration<double>(now - *camera_seen_).count());
    }

    uint64_t mismatches() const { return mismatches_; }

private:
    struct Expected {
        std::string csv;
        std::vector<std::string> values;
    };
    std::map<std::string, Expected> expected_;
    std::set<std::string> camera_fields_;
    std::map<std::string, std::optional<std::string>> last_;
    std::optional<SteadyClock::time_point> stream_start_, camera_seen_;
    bool camera_missing_ = false;
    uint64_t mismatches_ = 0;
};

}  // namespace drone
