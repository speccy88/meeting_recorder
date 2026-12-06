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
        return !streams.empty() && read(streams.front(), address(kAudioStreamPropertyVirtualFormat), format);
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
        if (!input || input->mNumberBuffers == 0 || !input->mBuffers[0].mData) {
            if (capture->diagnostics) capture->empty_callbacks.fetch_add(1, std::memory_order_relaxed);
            return noErr;
        }
        capture->enqueue(*input, now, in_time);
        return noErr;
    }

    void enqueue(const AudioBufferList& buffers, const AudioTimeStamp* now, const AudioTimeStamp* time) {
        const auto& first = buffers.mBuffers[0];
        if (!first.mNumberChannels) return;
        const size_t frames = first.mDataByteSize / sizeof(float) / first.mNumberChannels;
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
        if (first.mNumberChannels == 1 && buffers.mNumberBuffers > 1) {
            const auto& candidate = buffers.mBuffers[1];
            if (candidate.mData && candidate.mDataByteSize >= frames * sizeof(float)) second = &candidate;
        }
        const std::uint32_t channels = first.mNumberChannels > 1 || second ? 2 : 1;
        const uint64_t host = time && (time->mFlags & kAudioTimeStampHostTimeValid) ? time->mHostTime
            : now && (now->mFlags & kAudioTimeStampHostTimeValid) ? now->mHostTime : AudioGetCurrentHostTime();
        auto& slot = queue[next];
        slot.packet = {
            static_cast<std::uint32_t>(frames), static_cast<std::uint32_t>(format.mSampleRate),
            channels, dropped.exchange(false, std::memory_order_relaxed) ? Discontinuity : 0,
            AudioConvertHostTimeToNanos(host), position
        };
        const float* src = static_cast<const float*>(first.mData);
        const float* other = second ? static_cast<const float*>(second->mData) : nullptr;
        for (size_t index = 0; index < frames; ++index) {
            slot.samples[index * channels] = src[index * first.mNumberChannels];
            if (channels == 2) slot.samples[index * 2 + 1] = other ? other[index] : src[index * first.mNumberChannels + 1];
        }
        write_index.store((next + 1) % QueueSize, std::memory_order_release);
    }

    int run() {
        if (format.mFormatID != kAudioFormatLinearPCM || !(format.mFormatFlags & kAudioFormatFlagIsFloat)
            || format.mBitsPerChannel != 32 || format.mSampleRate <= 0) {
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
