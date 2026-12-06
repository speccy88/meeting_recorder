#include <windows.h>
#include <audioclient.h>
#include <audioclientactivationparams.h>
#include <audiopolicy.h>
#include <propkeydef.h>
#include <functiondiscoverykeys_devpkey.h>
#include <mmdeviceapi.h>
#include <wrl.h>
#include <fcntl.h>
#include <io.h>

#include "audio_protocol.hpp"

#include <algorithm>
#include <array>
#include <cstring>
#include <cwchar>
#include <memory>
#include <set>
#include <string>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {
class Handle {
public:
    explicit Handle(HANDLE value = nullptr) : value_(value) {}
    ~Handle() { if (value_ && value_ != INVALID_HANDLE_VALUE) CloseHandle(value_); }
    HANDLE get() const { return value_; }
    explicit operator bool() const { return value_ && value_ != INVALID_HANDLE_VALUE; }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
private:
    HANDLE value_;
};

template <typename T> using AudioMemory = std::unique_ptr<T, decltype(&CoTaskMemFree)>;

std::string utf8(const wchar_t* source) {
    if (!source) return {};
    const int chars = static_cast<int>(std::wcslen(source));
    const int bytes = WideCharToMultiByte(CP_UTF8, 0, source, chars, nullptr, 0, nullptr, nullptr);
    std::string result(bytes, '\0');
    if (bytes) WideCharToMultiByte(CP_UTF8, 0, source, chars, result.data(), bytes, nullptr, nullptr);
    return result;
}

std::string json_string(const std::string& input) {
    std::string output = "\"";
    for (const unsigned char byte : input) {
        if (byte == '"' || byte == '\\') {
            output += '\\';
            output += static_cast<char>(byte);
        } else if (byte < 32) {
            char escaped[7];
            std::snprintf(escaped, sizeof(escaped), "\\u%04x", static_cast<unsigned>(byte));
            output += escaped;
        } else {
            output += static_cast<char>(byte);
        }
    }
    return output + '"';
}

void append_source(const std::string& id, const std::string& label) {
    const auto entry = ",{\"id\":" + json_string(id) + ",\"name\":" + json_string(label) + "}";
    std::fwrite(entry.data(), 1, entry.size(), stdout);
}

std::wstring endpoint_id(IMMDevice* endpoint) {
    LPWSTR value = nullptr;
    if (FAILED(endpoint->GetId(&value))) return {};
    AudioMemory<wchar_t> result(value, CoTaskMemFree);
    return result.get();
}

std::string endpoint_name(IMMDevice* endpoint) {
    ComPtr<IPropertyStore> properties;
    if (FAILED(endpoint->OpenPropertyStore(STGM_READ, &properties))) return {};
    PROPVARIANT value;
    PropVariantInit(&value);
    std::string result;
    if (SUCCEEDED(properties->GetValue(PKEY_Device_FriendlyName, &value)) && value.vt == VT_LPWSTR) {
        result = utf8(value.pwszVal);
    }
    PropVariantClear(&value);
    return result;
}

std::uint64_t process_birth(HANDLE process) {
    FILETIME creation{}, exit{}, kernel{}, user{};
    if (!GetProcessTimes(process, &creation, &exit, &kernel, &user)) return 0;
    return (static_cast<std::uint64_t>(creation.dwHighDateTime) << 32) | creation.dwLowDateTime;
}

void append_app_sessions(IMMDevice* endpoint, std::set<DWORD>& known) {
    ComPtr<IAudioSessionManager2> manager;
    ComPtr<IAudioSessionEnumerator> sessions;
    if (FAILED(endpoint->Activate(__uuidof(IAudioSessionManager2), CLSCTX_ALL, nullptr, &manager))
        || FAILED(manager->GetSessionEnumerator(&sessions))) return;
    int count = 0;
    sessions->GetCount(&count);
    for (int index = 0; index < count; ++index) {
        ComPtr<IAudioSessionControl> session;
        ComPtr<IAudioSessionControl2> control;
        AudioSessionState state{};
        DWORD pid{};
        if (FAILED(sessions->GetSession(index, &session)) || FAILED(session.As(&control))
            || FAILED(session->GetState(&state)) || state == AudioSessionStateExpired
            || FAILED(control->GetProcessId(&pid)) || !pid || !known.insert(pid).second) continue;
        Handle process(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid));
        if (!process) continue;
        const auto birth = process_birth(process.get());
        if (!birth) continue;
        std::array<wchar_t, 32768> path{};
        DWORD chars = static_cast<DWORD>(path.size());
        std::string name = "Process " + std::to_string(pid);
        if (QueryFullProcessImageNameW(process.get(), 0, path.data(), &chars)) {
            const wchar_t* tail = std::wcsrchr(path.data(), L'\\');
            name = utf8(tail ? tail + 1 : path.data());
        }
        append_source("process:" + std::to_string(pid) + ":" + std::to_string(birth), name);
    }
}

int list_sources(IMMDeviceEnumerator* enumerator) {
    std::fputs("{\"microphones\":[{\"id\":\"default\",\"name\":\"Default microphone\"}", stdout);
    for (const auto flow : {eCapture, eRender}) {
        if (flow == eRender) {
            std::fputs("],\"system\":[{\"id\":\"all\",\"name\":\"Default output monitor\"}", stdout);
        }
        ComPtr<IMMDeviceCollection> endpoints;
        UINT count = 0;
        std::set<DWORD> known;
        if (FAILED(enumerator->EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE, &endpoints))
            || FAILED(endpoints->GetCount(&count))) continue;
        for (UINT index = 0; index < count; ++index) {
            ComPtr<IMMDevice> endpoint;
            if (FAILED(endpoints->Item(index, &endpoint))) continue;
            const auto id = endpoint_id(endpoint.Get());
            const auto name = endpoint_name(endpoint.Get());
            if (!id.empty()) append_source(utf8(id.c_str()), name.empty() ? utf8(id.c_str()) : name);
            if (flow == eRender) append_app_sessions(endpoint.Get(), known);
        }
    }
    std::fputs("],\"active_apps\":[]}", stdout);
    return 0;
}

class Activation final : public Microsoft::WRL::RuntimeClass<
    Microsoft::WRL::RuntimeClassFlags<Microsoft::WRL::ClassicCom>,
    IActivateAudioInterfaceCompletionHandler, Microsoft::WRL::FtmBase> {
public:
    Handle complete{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
    ComPtr<IAudioClient> client;
    HRESULT result = E_FAIL;

    STDMETHODIMP ActivateCompleted(IActivateAudioInterfaceAsyncOperation* operation) override {
        ComPtr<IUnknown> activated;
        HRESULT activation_result = E_FAIL;
        result = operation->GetActivateResult(&activation_result, &activated);
        if (SUCCEEDED(result)) result = activation_result;
        if (SUCCEEDED(result)) result = activated.As(&client);
        SetEvent(complete.get());
        return S_OK;
    }
};

HRESULT activate_process(DWORD pid, ComPtr<IAudioClient>& client) {
    auto handler = Microsoft::WRL::Make<Activation>();
    if (!handler || !handler->complete) return E_OUTOFMEMORY;
    AUDIOCLIENT_ACTIVATION_PARAMS options{};
    options.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK;
    options.ProcessLoopbackParams.TargetProcessId = pid;
    options.ProcessLoopbackParams.ProcessLoopbackMode = PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE;
    PROPVARIANT value{};
    value.vt = VT_BLOB;
    value.blob.cbSize = sizeof(options);
    value.blob.pBlobData = reinterpret_cast<BYTE*>(&options);
    ComPtr<IActivateAudioInterfaceAsyncOperation> activation;
    const auto request = ActivateAudioInterfaceAsync(
        VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, __uuidof(IAudioClient), &value, handler.Get(), &activation
    );
    if (FAILED(request)) return request;
    if (WaitForSingleObject(handler->complete.get(), 5000) != WAIT_OBJECT_0) {
        return HRESULT_FROM_WIN32(ERROR_TIMEOUT);
    }
    client = handler->client;
    return handler->result;
}

float decode(const BYTE* sample, bool floating, unsigned int bits) {
    if (floating) {
        float value{};
        std::memcpy(&value, sample, sizeof(value));
        return value;
    }
    switch (bits) {
        case 8: return (static_cast<int>(*sample) - 128) / 128.0f;
        case 16: {
            std::int16_t value{};
            std::memcpy(&value, sample, sizeof(value));
            return value / 32768.0f;
        }
        case 24: {
            std::int32_t value = static_cast<std::int32_t>(sample[0])
                | (static_cast<std::int32_t>(sample[1]) << 8)
                | (static_cast<std::int32_t>(sample[2]) << 16);
            if (value & 0x800000) value -= 0x1000000;
            return value / 8388608.0f;
        }
        case 32: {
            std::int32_t value{};
            std::memcpy(&value, sample, sizeof(value));
            return value / 2147483648.0f;
        }
        default: return 0.0f;
    }
}

std::uint64_t packet_timestamp(std::uint64_t stamp, bool timestamp_error, UINT32 frames, UINT32 rate) {
    if (stamp && !timestamp_error) return stamp * 100;
    LARGE_INTEGER counter{}, frequency{};
    QueryPerformanceCounter(&counter);
    QueryPerformanceFrequency(&frequency);
    return static_cast<std::uint64_t>(static_cast<long double>(counter.QuadPart) * 1'000'000'000 / frequency.QuadPart)
        - static_cast<std::uint64_t>(frames) * 1'000'000'000 / rate;
}

HRESULT collect_audio(
    IAudioCaptureClient* capture, const WAVEFORMATEX& format, bool floating, bool& pipe_ok,
    std::uint64_t& last_position
) {
    UINT32 buffer_size = 0;
    HRESULT result = S_OK;
    const std::uint32_t channels = std::min<std::uint32_t>(format.nChannels, 2);
    while (pipe_ok && SUCCEEDED(result = capture->GetNextPacketSize(&buffer_size)) && buffer_size) {
        BYTE* source = nullptr;
        UINT32 frames = 0;
        DWORD flags = 0;
        UINT64 position = 0, stamp = 0;
        result = capture->GetBuffer(&source, &frames, &flags, &position, &stamp);
        if (FAILED(result)) return result;
        if (!frames) return capture->ReleaseBuffer(0);
        const bool silent = flags & AUDCLNT_BUFFERFLAGS_SILENT;
        if (!position && last_position && !(flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY)) {
            position = last_position;
        }
        last_position = position + frames;
        const auto time = packet_timestamp(stamp, flags & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR, frames, format.nSamplesPerSec);
        constexpr UINT32 MaxPacket = 8192;
        std::vector<float> samples(static_cast<size_t>(std::min(frames, MaxPacket)) * channels);
        for (UINT32 offset = 0; offset < frames && pipe_ok; offset += MaxPacket) {
            const UINT32 count = std::min(MaxPacket, frames - offset);
            if (!silent && source) {
                const unsigned width = format.wBitsPerSample / 8;
                for (UINT32 frame = 0; frame < count; ++frame) {
                    const auto* input = source + (frame + offset) * format.nBlockAlign;
                    if (format.nChannels <= 2) {
                        for (std::uint32_t channel = 0; channel < channels; ++channel) {
                            samples[frame * channels + channel] = decode(input + channel * width, floating, format.wBitsPerSample);
                        }
                    } else {
                        // Include dialog routed to the center channel in multichannel output mixes.
                        float common = 0;
                        for (std::uint32_t channel = 2; channel < format.nChannels; ++channel) {
                            common += decode(input + channel * width, floating, format.wBitsPerSample);
                        }
                        common /= format.nChannels - 2;
                        for (std::uint32_t channel = 0; channel < channels; ++channel) {
                            samples[frame * channels + channel] =
                                (decode(input + channel * width, floating, format.wBitsPerSample) + 0.7f * common) / 1.7f;
                        }
                    }
                }
            }
            const AudioPacket header{
                count, format.nSamplesPerSec, channels,
                !offset && (flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY) ? Discontinuity : 0,
                time + static_cast<std::uint64_t>(offset) * 1'000'000'000 / format.nSamplesPerSec,
                position + offset
            };
            pipe_ok = write_packet(header, samples.data());
        }
        result = capture->ReleaseBuffer(frames);
        if (FAILED(result)) break;
    }
    return result;
}

int capture(IMMDeviceEnumerator* enumerator, bool microphone, const std::wstring& source) {
    const auto flow = microphone ? eCapture : eRender;
    const bool default_source = source == (microphone ? L"default" : L"all");
    const bool per_app = !microphone && source.rfind(L"process:", 0) == 0;
    ComPtr<IMMDevice> device;
    ComPtr<IAudioClient> client;
    DWORD pid = 0;
    unsigned long long birth = 0;
    HANDLE target_process = nullptr;
    HRESULT result = E_FAIL;
    if (per_app) {
        if (swscanf_s(source.c_str(), L"process:%lu:%llu", &pid, &birth) != 2 || !pid || !birth) return 64;
        target_process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid);
    }
    Handle app(target_process);
    WAVEFORMATEX process_format{};
    WAVEFORMATEX* allocated = nullptr;
    if (per_app) {
        if (!app || process_birth(app.get()) != birth || WaitForSingleObject(app.get(), 0) == WAIT_OBJECT_0) {
            std::fputs("Selected application instance disappeared.\n", stderr);
            return 2;
        }
        result = activate_process(pid, client);
        process_format.wFormatTag = WAVE_FORMAT_PCM;
        process_format.nChannels = 2;
        process_format.nSamplesPerSec = 44100;
        process_format.wBitsPerSample = 16;
        process_format.nBlockAlign = 4;
        process_format.nAvgBytesPerSec = process_format.nSamplesPerSec * process_format.nBlockAlign;
    } else {
        result = default_source ? enumerator->GetDefaultAudioEndpoint(flow, eConsole, &device)
                                : enumerator->GetDevice(source.c_str(), &device);
        if (SUCCEEDED(result)) {
            ComPtr<IMMEndpoint> endpoint;
            EDataFlow direction{};
            result = device.As(&endpoint);
            if (SUCCEEDED(result)) result = endpoint->GetDataFlow(&direction);
            if (SUCCEEDED(result) && direction != flow) result = E_INVALIDARG;
        }
        if (SUCCEEDED(result)) result = device->Activate(__uuidof(IAudioClient), CLSCTX_ALL, nullptr, &client);
        if (SUCCEEDED(result)) result = client->GetMixFormat(&allocated);
    }
    AudioMemory<WAVEFORMATEX> format_memory(allocated, CoTaskMemFree);
    if (FAILED(result)) {
        std::fprintf(stderr, "WASAPI could not open the selected source (0x%08lx).\n", static_cast<unsigned long>(result));
        return 2;
    }
    const auto& format = per_app ? process_format : *format_memory;
    bool floating = format.wFormatTag == WAVE_FORMAT_IEEE_FLOAT;
    bool pcm = format.wFormatTag == WAVE_FORMAT_PCM;
    if (format.wFormatTag == WAVE_FORMAT_EXTENSIBLE && format.cbSize >= 22) {
        const auto& guid = reinterpret_cast<const WAVEFORMATEXTENSIBLE&>(format).SubFormat;
        constexpr GUID ieee_float{WAVE_FORMAT_IEEE_FLOAT, 0x0000, 0x0010,
                                 {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};
        constexpr GUID linear_pcm{WAVE_FORMAT_PCM, 0x0000, 0x0010,
                                 {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};
        floating = IsEqualGUID(guid, ieee_float);
        pcm = IsEqualGUID(guid, linear_pcm);
    }
    if (!format.nChannels || !format.nSamplesPerSec || (!floating && !pcm)
        || (floating && format.wBitsPerSample != 32)
        || (pcm && format.wBitsPerSample != 8 && format.wBitsPerSample != 16
            && format.wBitsPerSample != 24 && format.wBitsPerSample != 32)) {
        std::fputs("Unsupported WASAPI PCM stream format.\n", stderr);
        return 1;
    }
    DWORD flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK;
    if (!microphone) flags |= AUDCLNT_STREAMFLAGS_LOOPBACK;
    if (per_app) flags |= AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
    const Handle event(CreateEventW(nullptr, FALSE, FALSE, nullptr));
    if (!event) return 1;
    result = client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 2'000'000, 0, &format, nullptr);
    ComPtr<IAudioCaptureClient> reader;
    if (SUCCEEDED(result)) result = client->SetEventHandle(event.get());
    if (SUCCEEDED(result)) result = client->GetService(__uuidof(IAudioCaptureClient), &reader);
    if (SUCCEEDED(result)) result = client->Start();
    if (FAILED(result)) {
        std::fprintf(stderr, "WASAPI capture could not start (0x%08lx).\n", static_cast<unsigned long>(result));
        return 2;
    }
    const auto opened_endpoint = device ? endpoint_id(device.Get()) : std::wstring{};
    ULONGLONG next_check = GetTickCount64() + 500;
    bool pipe_ok = true;
    std::uint64_t position = 0;
    while (pipe_ok) {
        if (WaitForSingleObject(event.get(), 50) == WAIT_FAILED) break;
        result = collect_audio(reader.Get(), format, floating, pipe_ok, position);
        if (FAILED(result)) break;
        const ULONGLONG now = GetTickCount64();
        if (now < next_check) continue;
        if (app && WaitForSingleObject(app.get(), 0) == WAIT_OBJECT_0) break;
        if (default_source) {
            ComPtr<IMMDevice> current;
            if (FAILED(enumerator->GetDefaultAudioEndpoint(flow, eConsole, &current))
                || endpoint_id(current.Get()) != opened_endpoint) break;
        }
        next_check = now + 500;
    }
    client->Stop();
    if (!pipe_ok) return 0;
    std::fputs("Selected WASAPI source changed or disappeared.\n", stderr);
    return 2;
}
} // namespace

int wmain(int argc, wchar_t** argv) {
    _setmode(_fileno(stdout), _O_BINARY);
    const auto initialized = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(initialized)) return 1;
    int result = 1;
    {
        ComPtr<IMMDeviceEnumerator> enumerator;
        const auto setup = CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_ALL, IID_PPV_ARGS(&enumerator));
        if (SUCCEEDED(setup)) {
            if (argc == 2 && std::wstring(argv[1]) == L"--list") result = list_sources(enumerator.Get());
            if (argc == 3) {
                const std::wstring mode(argv[1]);
                if (mode == L"--microphone" || mode == L"--system") {
                    result = capture(enumerator.Get(), mode == L"--microphone", argv[2]);
                }
            }
        }
    }
    CoUninitialize();
    return result;
}
