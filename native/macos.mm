#import <AVFoundation/AVFoundation.h>
#import <CoreAudio/CoreAudio.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <CoreAudio/CATapDescription.h>
#import <Foundation/Foundation.h>

#include "audio_protocol.hpp"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <thread>
#include <vector>

using namespace std::chrono_literals;

namespace {
volatile std::sig_atomic_t stop_requested = 0;
void stop_signal(int) { stop_requested = 1; }

AudioObjectPropertyAddress address(AudioObjectPropertySelector selector,
    AudioObjectPropertyScope scope = kAudioObjectPropertyScopeGlobal) {
    return {selector, scope, kAudioObjectPropertyElementMain};
}

template <typename T>
bool read(AudioObjectID id, const AudioObjectPropertyAddress& property, T& result) {
    UInt32 bytes = sizeof(result);
    return AudioObjectGetPropertyData(id, &property, 0, nullptr, &bytes, &result) == noErr
        && bytes == sizeof(result);
}

std::vector<AudioObjectID> object_list(AudioObjectID id, const AudioObjectPropertyAddress& property) {
    UInt32 bytes = 0;
    if (AudioObjectGetPropertyDataSize(id, &property, 0, nullptr, &bytes) != noErr) return {};
    std::vector<AudioObjectID> objects(bytes / sizeof(AudioObjectID));
    if (objects.empty()
        || AudioObjectGetPropertyData(id, &property, 0, nullptr, &bytes, objects.data()) != noErr) return {};
    objects.resize(bytes / sizeof(AudioObjectID));
    return objects;
}

NSString* string_property(AudioObjectID id, AudioObjectPropertySelector selector) {
    CFStringRef value = nullptr;
    if (!read(id, address(selector), value) || !value) return @"";
    return CFBridgingRelease(value);
}

AudioObjectID default_input() {
    AudioObjectID result = kAudioObjectUnknown;
    read(kAudioObjectSystemObject, address(kAudioHardwarePropertyDefaultInputDevice), result);
    return result;
}

std::vector<AudioObjectID> microphones() {
    auto devices = object_list(kAudioObjectSystemObject, address(kAudioHardwarePropertyDevices));
    devices.erase(std::remove_if(devices.begin(), devices.end(), [](AudioObjectID id) {
        return object_list(id, address(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput)).empty();
    }), devices.end());
    return devices;
}

int list_sources() {
    NSMutableArray* microphones_json = [NSMutableArray arrayWithObject:@{
        @"id": @"default", @"name": @"Default microphone"
    }];
    NSMutableArray* system_json = [NSMutableArray arrayWithObject:@{
        @"id": @"all", @"name": @"All system audio"
    }];
    NSMutableArray* active_apps = [NSMutableArray array];
    for (const AudioObjectID id : microphones()) {
        NSString* uid = string_property(id, kAudioDevicePropertyDeviceUID);
        NSString* name = string_property(id, kAudioObjectPropertyName);
        if (uid.length && name.length) [microphones_json addObject:@{@"id": uid, @"name": name}];
    }
    for (const AudioObjectID id : object_list(kAudioObjectSystemObject,
         address(kAudioHardwarePropertyProcessObjectList))) {
        pid_t pid = 0;
        UInt32 input = 0, output = 0;
        if (!read(id, address(kAudioProcessPropertyPID), pid) || pid <= 0) continue;
        read(id, address(kAudioProcessPropertyIsRunningInput), input);
        read(id, address(kAudioProcessPropertyIsRunningOutput), output);
        NSString* name = string_property(id, kAudioProcessPropertyBundleID);
        if (!name.length) name = [NSString stringWithFormat:@"Process %d", pid];
        if (input) [active_apps addObject:name];
        if (output) {
            [system_json addObject:@{
                @"id": [NSString stringWithFormat:@"process:%u:%d", id, pid], @"name": name
            }];
        }
    }
    NSData* data = [NSJSONSerialization dataWithJSONObject:@{
        @"microphones": microphones_json, @"system": system_json, @"active_apps": active_apps
    } options:0 error:nil];
    if (data) std::fwrite(data.bytes, 1, data.length, stdout);
    return data ? 0 : 1;
}

constexpr size_t QueueSize = 48;
constexpr size_t MaxFrames = 8192;

struct Pcm {
    UInt32 bytes = 0;
    UInt32 bits = 0;
    UInt32 flags = 0;

    explicit Pcm(const AudioStreamBasicDescription& format) {
        if (format.mFormatID != kAudioFormatLinearPCM || !format.mChannelsPerFrame) return;
        const bool planar = format.mFormatFlags & kAudioFormatFlagIsNonInterleaved;
        const UInt32 channels = planar ? 1 : format.mChannelsPerFrame;
        if (format.mBytesPerFrame % channels) return;
        bytes = format.mBytesPerFrame / channels;
        bits = format.mBitsPerChannel;
        flags = format.mFormatFlags;
        if (flags & kAudioFormatFlagIsFloat) {
            if ((bytes != 4 && bytes != 8) || bits != bytes * 8) bytes = 0;
        } else if (bytes > 4 || !bits || bits > bytes * 8) {
            bytes = 0;
        }
    }

    float sample(const AudioBuffer& buffer, size_t frame, size_t channel) const {
        const auto* input = static_cast<const std::uint8_t*>(buffer.mData)
            + (frame * buffer.mNumberChannels + channel) * bytes;
        if ((flags & kAudioFormatFlagIsFloat) && !(flags & kAudioFormatFlagIsBigEndian) && bytes == 4) {
            float value = 0;
            std::memcpy(&value, input, sizeof(value));
            return value;
        }
        std::uint64_t raw = 0;
        for (UInt32 index = 0; index < bytes; ++index) {
            const UInt32 shift = (flags & kAudioFormatFlagIsBigEndian) ? bytes - index - 1 : index;
            raw |= static_cast<std::uint64_t>(input[index]) << (shift * 8);
        }
        if (flags & kAudioFormatFlagIsFloat) {
            if (bytes == 4) {
                float value = 0;
                const auto packed = static_cast<std::uint32_t>(raw);
                std::memcpy(&value, &packed, sizeof(value));
                return value;
            }
            double value = 0;
            std::memcpy(&value, &raw, sizeof(value));
            return static_cast<float>(value);
        }
        if (flags & kAudioFormatFlagIsAlignedHigh) raw >>= bytes * 8 - bits;
        const auto midpoint = std::uint64_t{1} << (bits - 1);
        raw &= (midpoint << 1) - 1;
        if (flags & kAudioFormatFlagIsSignedInteger) raw ^= midpoint;
        return static_cast<float>(static_cast<std::int64_t>(raw) - static_cast<std::int64_t>(midpoint))
            / static_cast<float>(midpoint);
    }
};

struct Slot {
    AudioPacket packet{};
    std::array<float, MaxFrames * 2> samples{};
};

struct Capture {
    AudioObjectID device = kAudioObjectUnknown;
    AudioObjectID tap = kAudioObjectUnknown;
    AudioObjectID process = kAudioObjectUnknown;
    pid_t pid = 0;
    AudioDeviceIOProcID callback_id = nullptr;
    AudioStreamBasicDescription format{};
    bool follows_default = false;
    bool started = false;
    bool diagnostics = std::getenv("MEETING_RECORDER_AUDIO_DIAGNOSTICS") != nullptr;
    std::array<Slot, QueueSize> queue{};
    std::atomic<size_t> write_index{0}, read_index{0};
    std::atomic<bool> dropped{false};
    std::atomic<std::uint64_t> callbacks{0}, empty_callbacks{0};
    std::uint64_t cumulative_frames = 0;
    std::vector<Pcm> mic_buffers;

    ~Capture() {
        if (started) AudioDeviceStop(device, callback_id);
        if (callback_id) AudioDeviceDestroyIOProcID(device, callback_id);
        if (tap && device) AudioHardwareDestroyAggregateDevice(device);
        if (tap) AudioHardwareDestroyProcessTap(tap);
    }

    bool open_mic(NSString* source) {
        follows_default = [source isEqualToString:@"default"];
        if (follows_default) device = default_input();
        else for (const AudioObjectID candidate : microphones()) {
            if ([source isEqualToString:string_property(candidate, kAudioDevicePropertyDeviceUID)]) {
                device = candidate;
                break;
            }
        }
        if (!device) return false;
        const auto streams = object_list(device, address(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput));
        if (streams.empty() || !read(streams.front(), address(kAudioStreamPropertyVirtualFormat), format)) return false;
        for (const auto stream : streams) {
            AudioStreamBasicDescription stream_format{};
            read(stream, address(kAudioStreamPropertyVirtualFormat), stream_format);
            const auto count = stream_format.mFormatFlags & kAudioFormatFlagIsNonInterleaved
                ? stream_format.mChannelsPerFrame : 1;
            mic_buffers.insert(mic_buffers.end(), count, Pcm(stream_format));
        }
        return true;
    }

    bool open_tap(const char* source) {
        CATapDescription* description = nil;
        if (std::strcmp(source, "all") == 0) {
            description = [[CATapDescription alloc] initStereoGlobalTapButExcludeProcesses:@[]];
        } else if (std::sscanf(source, "process:%u:%d", &process, &pid) == 2 && process && pid > 0) {
            if (!valid_process()) return false;
            description = [[CATapDescription alloc] initStereoMixdownOfProcesses:@[@(process)]];
        }
        if (!description) return false;
        description.name = @"Meeting Recorder System Audio";
        description.privateTap = YES;
        description.muteBehavior = CATapUnmuted;
        if (const OSStatus error = AudioHardwareCreateProcessTap(description, &tap); error != noErr) {
            std::fprintf(stderr, "Core Audio tap could not start (%d). Check System Audio Recording permission.\n", error);
            return false;
        }
        if (!read(tap, address(kAudioTapPropertyFormat), format)) return false;
        if (diagnostics) std::fprintf(stderr, "Tap format: %.0f Hz, %u channels, %u bits, flags 0x%x.\n",
            format.mSampleRate, format.mChannelsPerFrame, format.mBitsPerChannel, format.mFormatFlags);
        NSString* tap_uid = string_property(tap, kAudioTapPropertyUID);
        if (!tap_uid.length) tap_uid = description.UUID.UUIDString;
        NSDictionary* configuration = @{
            @kAudioAggregateDeviceNameKey: @"Meeting Recorder Audio",
            @kAudioAggregateDeviceUIDKey: [NSUUID UUID].UUIDString,
            @kAudioAggregateDeviceIsPrivateKey: @YES,
            @kAudioAggregateDeviceTapAutoStartKey: @NO,
            @kAudioAggregateDeviceTapListKey: @[@{
                @kAudioSubTapUIDKey: tap_uid,
                @kAudioSubTapDriftCompensationKey: @YES
            }]
        };
        if (const OSStatus error = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)configuration, &device);
            error != noErr) {
            std::fprintf(stderr, "Core Audio aggregate device could not start (%d).\n", error);
            return false;
        }
        const auto sample_rate = address(kAudioDevicePropertyNominalSampleRate);
        Float64 current_rate = 0;
        if (read(device, sample_rate, current_rate) && current_rate != format.mSampleRate) {
            const Float64 rate = format.mSampleRate;
            AudioObjectSetPropertyData(device, &sample_rate, 0, nullptr, sizeof(rate), &rate);
        }
        if (diagnostics) std::fputs("Private aggregate audio device created.\n", stderr);
        return true;
    }

    bool valid_process() const {
        pid_t actual = 0;
        return !process || (read(process, address(kAudioProcessPropertyPID), actual) && actual == pid);
    }

    bool current_format() const {
        AudioStreamBasicDescription current{};
        if (tap) {
            if (!read(tap, address(kAudioTapPropertyFormat), current)) return false;
        } else {
            const auto streams = object_list(device, address(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput));
            if (streams.empty() || !read(streams.front(), address(kAudioStreamPropertyVirtualFormat), current)) return false;
        }
        return current.mSampleRate == format.mSampleRate
            && current.mChannelsPerFrame == format.mChannelsPerFrame
            && current.mBytesPerFrame == format.mBytesPerFrame
            && current.mBitsPerChannel == format.mBitsPerChannel
            && current.mFormatFlags == format.mFormatFlags;
    }

    bool source_present() const {
        UInt32 alive = 1;
        read(device, address(kAudioDevicePropertyDeviceIsAlive), alive);
        return alive && (!follows_default || default_input() == device) && valid_process() && current_format();
    }

    static OSStatus receive(AudioObjectID, const AudioTimeStamp* now, const AudioBufferList* input,
            const AudioTimeStamp* in_time, AudioBufferList* output, const AudioTimeStamp*, void* context) {
        auto* capture = static_cast<Capture*>(context);
        if (capture->diagnostics) capture->callbacks.fetch_add(1, std::memory_order_relaxed);
        if (output) for (UInt32 channel = 0; channel < output->mNumberBuffers; ++channel) {
            auto& buffer = output->mBuffers[channel];
            if (buffer.mData) std::memset(buffer.mData, 0, buffer.mDataByteSize);
        }
        if (!input || input->mNumberBuffers == 0 || (capture->tap && !input->mBuffers[0].mData)) {
            if (capture->diagnostics) capture->empty_callbacks.fetch_add(1, std::memory_order_relaxed);
            return noErr;
        }
        capture->enqueue(*input, now, in_time);
        return noErr;
    }

    void enqueue(const AudioBufferList& buffers, const AudioTimeStamp* now, const AudioTimeStamp* time) {
        const auto& first = buffers.mBuffers[0];
        const Pcm pcm(format);
        if (!pcm.bytes) return;
        size_t frames = 0;
        if (tap) {
            if (first.mNumberChannels) frames = first.mDataByteSize / pcm.bytes / first.mNumberChannels;
        } else {
            for (UInt32 index = 0; index < buffers.mNumberBuffers && index < mic_buffers.size(); ++index) {
                const auto& candidate = buffers.mBuffers[index];
                const auto bytes = mic_buffers[index].bytes;
                if (!bytes || !candidate.mData || !candidate.mNumberChannels) continue;
                const size_t available = candidate.mDataByteSize / bytes / candidate.mNumberChannels;
                if (available) frames = frames ? std::min(frames, available) : available;
            }
        }
        if (frames == 0) return;
        const std::uint64_t position = time && (time->mFlags & kAudioTimeStampSampleTimeValid)
            && time->mSampleTime >= 0 ? static_cast<uint64_t>(time->mSampleTime) : cumulative_frames;
        cumulative_frames = position + frames;
        const size_t next = write_index.load(std::memory_order_relaxed);
        if (frames > MaxFrames || (next + 1) % QueueSize == read_index.load(std::memory_order_acquire)) {
            dropped.store(true, std::memory_order_relaxed);
            return;
        }
        const AudioBuffer* second = nullptr;
        if (tap && first.mNumberChannels == 1 && buffers.mNumberBuffers > 1) {
            const auto& candidate = buffers.mBuffers[1];
            if (candidate.mData && candidate.mNumberChannels
                && candidate.mDataByteSize / pcm.bytes / candidate.mNumberChannels >= frames) second = &candidate;
        }
        const std::uint32_t channels = tap && (first.mNumberChannels > 1 || second) ? 2 : 1;
        const uint64_t host = time && (time->mFlags & kAudioTimeStampHostTimeValid) ? time->mHostTime
            : now && (now->mFlags & kAudioTimeStampHostTimeValid) ? now->mHostTime : AudioGetCurrentHostTime();
        auto& slot = queue[next];
        slot.packet = {
            static_cast<std::uint32_t>(frames), static_cast<std::uint32_t>(format.mSampleRate),
            channels, dropped.exchange(false, std::memory_order_relaxed) ? Discontinuity : 0,
            AudioConvertHostTimeToNanos(host), position
        };
        if (tap) {
            for (size_t index = 0; index < frames; ++index) {
                slot.samples[index * channels] = pcm.sample(first, index, 0);
                if (channels == 2) {
                    slot.samples[index * 2 + 1] = second ? pcm.sample(*second, index, 0) : pcm.sample(first, index, 1);
                }
            }
        } else {
            // Some USB interfaces expose mono ports as separate buffers and some expose one interleaved stream.
            std::fill_n(slot.samples.begin(), frames, 0.0f);
            UInt32 mixed_channels = 0;
            for (UInt32 index = 0; index < buffers.mNumberBuffers && index < mic_buffers.size(); ++index) {
                const auto& buffer = buffers.mBuffers[index];
                const auto& layout = mic_buffers[index];
                if (!layout.bytes || !buffer.mData || !buffer.mNumberChannels
                    || buffer.mDataByteSize / layout.bytes / buffer.mNumberChannels < frames) continue;
                for (size_t frame = 0; frame < frames; ++frame) {
                    for (UInt32 channel = 0; channel < buffer.mNumberChannels; ++channel) {
                        slot.samples[frame] += layout.sample(buffer, frame, channel);
                    }
                }
                mixed_channels += buffer.mNumberChannels;
            }
            if (!mixed_channels) return;
            for (size_t index = 0; index < frames; ++index) slot.samples[index] /= mixed_channels;
        }
        write_index.store((next + 1) % QueueSize, std::memory_order_release);
    }

    int run() {
        if (!Pcm(format).bytes || format.mSampleRate <= 0) {
            std::fputs("Unsupported Core Audio PCM stream format.\n", stderr);
            return 1;
        }
        if (diagnostics) std::fputs("Registering Core Audio callback. macOS may request permission.\n", stderr);
        OSStatus error = AudioDeviceCreateIOProcID(device, receive, this, &callback_id);
        if (error == noErr) {
            if (diagnostics) std::fputs("Core Audio callback registered; starting device.\n", stderr);
            error = AudioDeviceStart(device, callback_id);
        }
        if (error != noErr) {
            std::fprintf(stderr, "Core Audio capture could not start (%d). Check recording permissions.\n", error);
            return 1;
        }
        started = true;
        if (diagnostics) std::fputs("Core Audio device started.\n", stderr);
        std::uint64_t packets = 0;
        float peak = 0.0f;
        auto check_at = std::chrono::steady_clock::now() + 500ms;
        while (!stop_requested) {
            const size_t next = read_index.load(std::memory_order_relaxed);
            if (next != write_index.load(std::memory_order_acquire)) {
                if (diagnostics) {
                    ++packets;
                    const auto& slot = queue[next];
                    for (size_t item = 0; item < slot.packet.frames * slot.packet.channels; ++item) {
                        peak = std::max(peak, std::abs(slot.samples[item]));
                    }
                }
                if (!write_packet(queue[next].packet, queue[next].samples.data())) return 0;
                read_index.store((next + 1) % QueueSize, std::memory_order_release);
            } else {
                std::this_thread::sleep_for(3ms);
            }
            const auto now = std::chrono::steady_clock::now();
            if (now >= check_at) {
                if (diagnostics) std::fprintf(stderr, "Callbacks: %llu, empty: %llu, packets: %llu, peak: %.6f.\n",
                    static_cast<unsigned long long>(callbacks.load(std::memory_order_relaxed)),
                    static_cast<unsigned long long>(empty_callbacks.load(std::memory_order_relaxed)),
                    static_cast<unsigned long long>(packets), peak);
                if (!source_present()) {
                    std::fputs("Selected audio source changed or disappeared.\n", stderr);
                    return 2;
                }
                check_at = now + 500ms;
            }
        }
        return 0;
    }
};

bool mic_authorized() {
    auto status = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
    if (status == AVAuthorizationStatusAuthorized) return true;
    if (status != AVAuthorizationStatusNotDetermined) return false;
    __block bool permitted = false;
    auto semaphore = dispatch_semaphore_create(0);
    [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
        permitted = granted;
        dispatch_semaphore_signal(semaphore);
    }];
    return dispatch_semaphore_wait(semaphore, dispatch_time(DISPATCH_TIME_NOW, 45 * NSEC_PER_SEC)) == 0 && permitted;
}
}  // namespace

int main(int argc, const char* argv[]) {
    @autoreleasepool {
        if (argc == 2 && std::strcmp(argv[1], "--list") == 0) return list_sources();
        if (argc == 2 && std::strcmp(argv[1], "--microphone-status") == 0) {
            const auto status = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
            const char* name = status == AVAuthorizationStatusAuthorized ? "authorized"
                : status == AVAuthorizationStatusDenied ? "denied"
                : status == AVAuthorizationStatusRestricted ? "restricted" : "not-determined";
            std::puts(name);
            return 0;
        }
        if (argc != 3) return 64;
        std::signal(SIGTERM, stop_signal);
        std::signal(SIGINT, stop_signal);
        std::signal(SIGPIPE, SIG_IGN);
        auto capture = std::make_unique<Capture>();
        if (std::strcmp(argv[1], "--microphone") == 0) {
            if (!mic_authorized()) {
                std::fputs("Microphone permission is required. Check macOS Privacy & Security.\n", stderr);
                return 77;
            }
            if (!capture->open_mic([NSString stringWithUTF8String:argv[2]])) {
                std::fputs("Selected microphone is unavailable.\n", stderr);
                return 2;
            }
        } else if (std::strcmp(argv[1], "--system") == 0) {
            if (!capture->open_tap(argv[2])) {
                std::fputs("Selected system audio is unavailable. Check System Audio Recording permission.\n", stderr);
                return 2;
            }
        } else return 64;
        return capture->run();
    }
}
