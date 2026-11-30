#pragma once
#include <array>
#include <cstdio>
#include <optional>
#include <string>

namespace drone {

// Whether the PC's clock is being synchronised by NTP ("yes"/"no"), from
// `timedatectl show -p NTP --value`; nullopt if it cannot be read.
//
// While NTP adjusts CLOCK_REALTIME (above all in the first ~30-60 min after boot) the
// PC's timestamps bend by tens of ms against the phone's and the robot's clocks, which
// the linear time alignments (beacon fit, Stage 1) do not absorb (dji-relay F6). Captures
// are therefore made with NTP off: `sudo timedatectl set-ntp false`, and on again after.
inline std::optional<std::string> pc_ntp_state() {
    FILE* p = ::popen("timedatectl show -p NTP --value 2>/dev/null", "r");
    if (!p) return std::nullopt;
    std::array<char, 32> buf{};
    std::string out;
    while (std::fgets(buf.data(), buf.size(), p)) out += buf.data();
    ::pclose(p);
    while (!out.empty() && (out.back() == '\n' || out.back() == ' ')) out.pop_back();
    if (out != "yes" && out != "no") return std::nullopt;
    return out;
}

}  // namespace drone
