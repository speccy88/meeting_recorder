#pragma once
#include <cstdint>
#include <cstdio>

// Supported hosts are little endian. Payload is interleaved IEEE float32 PCM.
struct AudioPacket {
    std::uint32_t frames;
    std::uint32_t rate;
    std::uint32_t channels;
    std::uint32_t flags;
    std::uint64_t monotonic_ns;
    std::uint64_t sample_position;
};
static_assert(sizeof(AudioPacket) == 32);
constexpr std::uint32_t Discontinuity = 1;

inline bool write_packet(const AudioPacket& header, const float* samples) {
    const size_t count = static_cast<size_t>(header.frames) * header.channels;
    return std::fwrite(&header, sizeof(header), 1, stdout) == 1
        && std::fwrite(samples, sizeof(float), count, stdout) == count
        && std::fflush(stdout) == 0;
}
