#include <cstddef>
#include <climits>
#include <cmath>
#include <algorithm>
#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <windows.h>
#define SRB_EXPORT __declspec(dllexport)
#else
#define SRB_EXPORT __attribute__((visibility("default")))
#endif
extern "C" {
SRB_EXPORT int srb_audio_abi() { return 1; }
SRB_EXPORT void srb_mix_add(float* dst, const float* src, std::size_t frames, float gain) {
    for (std::size_t i = 0; i < frames * 2; ++i) dst[i] += src[i] * gain;
}
SRB_EXPORT void srb_mix_envelope(float* dst, const float* src, const float* gain, std::size_t frames) {
    for (std::size_t i = 0; i < frames; ++i) {
        dst[2*i] += src[2*i] * gain[i];
        dst[2*i+1] += src[2*i+1] * gain[i];
    }
}
}

enum ProgrammeSourceFlag : unsigned {
    source_relay = 1, source_preview = 2, source_replaced = 4,
    source_event = 8, source_allowed = 16,
};

extern "C" SRB_EXPORT void srb_programme_routes(
    unsigned char* selected, const unsigned char* sources, std::size_t count,
    int exclusive_hourly, int preview, int remote) {
    for (std::size_t i = 0; i < count; ++i) {
        const unsigned flags = sources[i];
        selected[i] = (flags & source_allowed)
            && !(exclusive_hourly && (flags & source_relay))
            && !(!preview && (flags & source_preview))
            && !(remote && (flags & source_replaced) && !(flags & source_event));
    }
}

using PortAudioWrite = int (*)(void*, const void*, unsigned long);

extern "C" SRB_EXPORT int srb_portaudio_write_stereo(
    PortAudioWrite write, void* stream, const float* stereo, unsigned long frames, float* mono) {
    if (mono) {
        for (unsigned long i = 0; i < frames; ++i)
            mono[i] = stereo[static_cast<std::size_t>(i) * 2];
    }
    return write(stream, mono ? mono : stereo, frames);
}

struct ProgrammeMixInput {
    const float* samples;
    const float* envelope;
    float gain;
};

extern "C" SRB_EXPORT void srb_programme_mix(
    float* dst, std::size_t frames, const ProgrammeMixInput* inputs, std::size_t count) {
    for (std::size_t i = 0; i < count; ++i) {
        const auto& input = inputs[i];
        if (input.envelope) srb_mix_envelope(dst, input.samples, input.envelope, frames);
        else srb_mix_add(dst, input.samples, frames, input.gain);
    }
}

extern "C" SRB_EXPORT void srb_resample_stereo(float* dst, const float* src, std::size_t in_frames, std::size_t out_frames) {
    if (!in_frames || !out_frames) return;
    const double step = out_frames > 1 ? double(in_frames - 1) / double(out_frames - 1) : 0.0;
    for (std::size_t i = 0; i < out_frames; ++i) {
        const double pos = i == out_frames - 1 && out_frames > 1 ? double(in_frames - 1) : i * step;
        const auto lo = static_cast<std::size_t>(pos);
        const auto hi = lo + 1 < in_frames ? lo + 1 : lo;
        const double frac = pos - lo;
        for (std::size_t ch = 0; ch < 2; ++ch) {
            const double a = src[2*lo+ch], b = src[2*hi+ch];
            dst[2*i+ch] = static_cast<float>(a + (b-a)*frac);
        }
    }
}

#include <deque>
#include <array>
#include <memory>
#include <string>
#include <mutex>
#include <chrono>
#include <condition_variable>
#include <vector>
#include <cstring>
struct ReconnectLoop {
    std::mutex mutex;
    std::condition_variable changed;
    bool stopped = false;
    bool wake = false;
};

using ReconnectScan = int (*)(void);

extern "C" {
SRB_EXPORT void* srb_reconnect_create() {
    try { return new ReconnectLoop; } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_reconnect_destroy(void* p) { delete static_cast<ReconnectLoop*>(p); }

SRB_EXPORT void srb_reconnect_signal(void* p, int stop) {
    auto& loop = *static_cast<ReconnectLoop*>(p);
    const std::lock_guard<std::mutex> lock(loop.mutex);
    loop.stopped = loop.stopped || stop;
    loop.wake = true;
    loop.changed.notify_one();
}

SRB_EXPORT int srb_reconnect_stopped(void* p) {
    auto& loop = *static_cast<ReconnectLoop*>(p);
    const std::lock_guard<std::mutex> lock(loop.mutex);
    return loop.stopped;
}

SRB_EXPORT void srb_reconnect_run(void* p, unsigned retry_ms, ReconnectScan scan) {
    auto& loop = *static_cast<ReconnectLoop*>(p);
    std::unique_lock<std::mutex> lock(loop.mutex);
    while (!loop.stopped) {
        loop.wake = false;
        lock.unlock();
        const int keep_running = scan();
        lock.lock();
        if (!keep_running) return;
        loop.changed.wait_for(lock, std::chrono::milliseconds(retry_ms), [&loop] {
            return loop.stopped || loop.wake;
        });
    }
}

SRB_EXPORT void srb_remote_retry_run(void* p, unsigned initial_ms, unsigned maximum_ms,
    unsigned trust_ms, int single_attempt, ReconnectScan attempt) {
    auto& loop = *static_cast<ReconnectLoop*>(p);
    std::unique_lock<std::mutex> lock(loop.mutex);
    const auto cancelled = [&loop] { return loop.stopped; };
    unsigned delay = initial_ms;
    while (!loop.stopped) {
        lock.unlock();
        const int result = attempt();
        lock.lock();
        if (result < 0 || single_attempt || loop.stopped) return;
        // A successful stream resets the delay even if it eventually disconnects.
        if (result & 1) delay = initial_ms;
        if ((result & 2) && loop.changed.wait_for(lock, std::chrono::milliseconds(trust_ms), cancelled))
            return;
        // A direct certificate prompt has its own cooldown instead of exponential delay.
        if (result & 4) continue;
        if (loop.changed.wait_for(lock, std::chrono::milliseconds(delay), cancelled)) return;
        delay = delay > maximum_ms / 2 ? maximum_ms : delay * 2;
    }
}

}

constexpr std::size_t remote_packet_limit = 4000;
using RemotePacket = std::vector<unsigned char>;

struct RemoteSubscriber {
    int bitrate;
    std::array<std::shared_ptr<const RemotePacket>, 8> pending;
    std::size_t head = 0, count = 0;
    bool closed = false;
    std::mutex mutex;
    std::condition_variable ready;

    explicit RemoteSubscriber(int bitrate) : bitrate(bitrate) {}

    void close() {
        const std::lock_guard<std::mutex> lock(mutex);
        closed = true;
        pending.fill(nullptr);
        count = 0;
        ready.notify_one();
    }
};

struct RemotePacketHub {
    std::mutex mutex;
    std::vector<RemoteSubscriber*> subscribers;
};

extern "C" {
SRB_EXPORT void* srb_remote_hub_create() {
    try { return new RemotePacketHub; } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_remote_hub_destroy(void* p) { delete static_cast<RemotePacketHub*>(p); }

SRB_EXPORT void* srb_remote_hub_subscribe(void* p, int bitrate) {
    auto& hub = *static_cast<RemotePacketHub*>(p);
    try {
        auto sub = std::make_unique<RemoteSubscriber>(bitrate);
        const std::lock_guard<std::mutex> lock(hub.mutex);
        hub.subscribers.push_back(sub.get());
        return sub.release();
    } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_remote_hub_unsubscribe(void* p, void* subscription) {
    auto& hub = *static_cast<RemotePacketHub*>(p);
    auto* sub = static_cast<RemoteSubscriber*>(subscription);
    const std::lock_guard<std::mutex> lock(hub.mutex);
    const auto position = std::find(hub.subscribers.begin(), hub.subscribers.end(), sub);
    if (position != hub.subscribers.end()) hub.subscribers.erase(position);
    sub->close();
}

SRB_EXPORT void srb_remote_hub_subscriber_destroy(void* subscription) {
    delete static_cast<RemoteSubscriber*>(subscription);
}

SRB_EXPORT int srb_remote_hub_publish(void* p, int bitrate, const char* data, std::size_t size) {
    if (!size || size > remote_packet_limit || !data) return -1;
    auto& hub = *static_cast<RemotePacketHub*>(p);
    const std::lock_guard<std::mutex> lock(hub.mutex);
    std::shared_ptr<const RemotePacket> packet;
    for (auto* sub : hub.subscribers) {
        if (sub->bitrate != bitrate) continue;
        if (!packet) {
            try {
                auto frame = std::make_shared<RemotePacket>(size + 2);
                (*frame)[0] = static_cast<unsigned char>(size >> 8);
                (*frame)[1] = static_cast<unsigned char>(size & 255);
                std::memcpy(frame->data() + 2, data, size);
                packet = std::move(frame);
            } catch (...) { return 0; }
        }
        const std::lock_guard<std::mutex> subscriber_lock(sub->mutex);
        const auto capacity = sub->pending.size();
        sub->pending[(sub->head + sub->count) % capacity] = packet;
        if (sub->count == capacity) sub->head = (sub->head + 1) % capacity;
        else ++sub->count;
        sub->ready.notify_one();
    }
    return 1;
}

// Returns total wire bytes, zero on timeout, or -1 on unsubscribe.
SRB_EXPORT int srb_remote_hub_take(void* subscription, unsigned char* dst, unsigned timeout_ms) {
    auto& sub = *static_cast<RemoteSubscriber*>(subscription);
    std::unique_lock<std::mutex> lock(sub.mutex);
    if (!sub.ready.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&sub] {
        return sub.closed || sub.count != 0;
    })) return 0;
    if (sub.closed) return -1;
    auto packet = std::move(sub.pending[sub.head]);
    sub.head = (sub.head + 1) % sub.pending.size();
    --sub.count;
    lock.unlock();
    std::memcpy(dst, packet->data(), packet->size());
    return static_cast<int>(packet->size());
}
}

struct AudienceQueue {
    std::mutex mutex;
    std::condition_variable ready;
    std::vector<std::shared_ptr<const RemotePacket>> ring;
    std::shared_ptr<const RemotePacket> borrowed;
    std::size_t head = 0, count = 0;
    bool closed = false, disconnect_on_overflow;

    AudienceQueue(std::size_t capacity, bool disconnect)
        : ring(capacity), disconnect_on_overflow(disconnect) {}

    void close() {
        closed = true;
        for (auto& packet : ring) packet.reset();
        count = 0;
        ready.notify_one();
    }

    void push(const std::shared_ptr<const RemotePacket>& packet) {
        if (closed) return;
        const auto capacity = ring.size();
        if (count == capacity && disconnect_on_overflow) {
            close();
            return;
        }
        ring[(head + count) % capacity] = packet;
        if (count == capacity) head = (head + 1) % capacity;
        else ++count;
        ready.notify_one();
    }
};

struct AudienceHub {
    std::mutex mutex;
    std::deque<std::shared_ptr<const RemotePacket>> burst;
    std::size_t burst_limit;
    std::vector<AudienceQueue*> listeners;

    explicit AudienceHub(std::size_t capacity) : burst_limit(capacity) {}
};

extern "C" {
SRB_EXPORT void* srb_audience_create(std::size_t history) {
    try { return new AudienceHub(history); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_audience_destroy(void* p) { delete static_cast<AudienceHub*>(p); }

SRB_EXPORT void* srb_audience_subscribe(void* p, std::size_t capacity, int disconnect) {
    if (!capacity) return nullptr;
    auto& hub = *static_cast<AudienceHub*>(p);
    try {
        auto queue = std::make_unique<AudienceQueue>(capacity, disconnect != 0);
        const std::lock_guard<std::mutex> lock(hub.mutex);
        for (const auto& packet : hub.burst) {
            if (queue->count == capacity) break;
            queue->push(packet);
        }
        hub.listeners.push_back(queue.get());
        return queue.release();
    } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_audience_unsubscribe(void* p, void* listener) {
    auto& hub = *static_cast<AudienceHub*>(p);
    auto* queue = static_cast<AudienceQueue*>(listener);
    const std::lock_guard<std::mutex> hub_lock(hub.mutex);
    const auto position = std::find(hub.listeners.begin(), hub.listeners.end(), queue);
    if (position != hub.listeners.end()) hub.listeners.erase(position);
    const std::lock_guard<std::mutex> listener_lock(queue->mutex);
    queue->close();
}

SRB_EXPORT void srb_audience_listener_destroy(void* listener) {
    delete static_cast<AudienceQueue*>(listener);
}

SRB_EXPORT int srb_audience_listener_closed(void* listener) {
    auto& queue = *static_cast<AudienceQueue*>(listener);
    const std::lock_guard<std::mutex> lock(queue.mutex);
    return queue.closed;
}

SRB_EXPORT int srb_audience_publish(void* p, const char* data, std::size_t size) {
    if (!size) return 1;
    auto& hub = *static_cast<AudienceHub*>(p);
    const std::lock_guard<std::mutex> hub_lock(hub.mutex);
    if (!hub.burst_limit && hub.listeners.empty()) return 1;
    std::shared_ptr<const RemotePacket> packet;
    try {
        auto copy = std::make_shared<RemotePacket>(size);
        std::memcpy(copy->data(), data, size);
        packet = std::move(copy);
        if (hub.burst_limit) {
            hub.burst.push_back(packet);
            if (hub.burst.size() > hub.burst_limit) hub.burst.pop_front();
        }
    } catch (...) { return 0; }
    for (auto* queue : hub.listeners) {
        const std::lock_guard<std::mutex> listener_lock(queue->mutex);
        queue->push(packet);
    }
    return 1;
}

SRB_EXPORT int srb_audience_take(void* listener, const unsigned char** data, std::size_t* size,
                                 unsigned timeout_ms) {
    auto& queue = *static_cast<AudienceQueue*>(listener);
    std::unique_lock<std::mutex> lock(queue.mutex);
    if (!queue.ready.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&queue] {
        return queue.closed || queue.count > 0;
    })) return 0;
    if (queue.closed) return -1;
    queue.borrowed = std::move(queue.ring[queue.head]);
    queue.head = (queue.head + 1) % queue.ring.size();
    --queue.count;
    *data = queue.borrowed->data();
    *size = queue.borrowed->size();
    return 1;
}
}

struct EncoderQueue {
    std::vector<std::vector<unsigned char>> blocks;
    std::vector<unsigned char> current;
    std::size_t head = 0, count = 0;
    bool closed = false;
    std::mutex mutex;
    std::condition_variable ready;

    explicit EncoderQueue(std::size_t capacity) : blocks(capacity) {}
};

extern "C" {
SRB_EXPORT void* srb_encoder_queue_create(std::size_t capacity) {
    if (!capacity) return nullptr;
    try { return new EncoderQueue(capacity); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_encoder_queue_destroy(void* p) { delete static_cast<EncoderQueue*>(p); }

SRB_EXPORT void srb_encoder_queue_close(void* p) {
    auto& q = *static_cast<EncoderQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    q.closed = true;
    q.ready.notify_one();
}

static int push_encoder_block(void* p, const void* data, std::size_t bytes, bool drop_oldest) {
    auto& q = *static_cast<EncoderQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    if (q.closed) return 0;
    if (!bytes) return 1;
    if (!drop_oldest && q.count == q.blocks.size()) return -2;
    const auto tail = (q.head + q.count) % q.blocks.size();
    auto& block = q.blocks[tail];
    try { block.resize(bytes); } catch (...) { return -1; }
    std::memcpy(block.data(), data, bytes);
    if (q.count == q.blocks.size()) {
        q.head = (q.head + 1) % q.blocks.size();
    } else {
        ++q.count;
    }
    q.ready.notify_one();
    return 1;
}

SRB_EXPORT int srb_encoder_queue_push(void* p, const char* data, std::size_t bytes) {
    return push_encoder_block(p, data, bytes, true);
}

SRB_EXPORT int srb_encoder_queue_try_push(void* p, const void* data, std::size_t bytes) {
    return push_encoder_block(p, data, bytes, false);
}

SRB_EXPORT int srb_encoder_queue_take(
    void* p, const unsigned char** data, std::size_t* bytes, unsigned timeout_ms) {
    auto& q = *static_cast<EncoderQueue*>(p);
    std::unique_lock<std::mutex> lock(q.mutex);
    if (!q.ready.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&q] {
        return q.closed || q.count != 0;
    })) return 0;
    if (q.closed) return -1;
    q.current.swap(q.blocks[q.head]);
    q.head = (q.head + 1) % q.blocks.size();
    --q.count;
    *data = q.current.data();
    *bytes = q.current.size();
    return 1;
}
}

using IcySend = int (*)(const unsigned char*, std::size_t);
using IcyTitle = int (*)(const char**, std::size_t*);

struct IcyStream {
    std::size_t interval, remaining;
    bool has_title = false;
    std::string last_title;
    explicit IcyStream(std::size_t interval) : interval(interval), remaining(interval) {}
};

extern "C" {
SRB_EXPORT void* srb_icy_create(std::size_t interval) {
    if (!interval) return nullptr;
    try { return new IcyStream(interval); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_icy_destroy(void* p) { delete static_cast<IcyStream*>(p); }

SRB_EXPORT int srb_icy_send(void* p, const char* audio, std::size_t size, IcySend send, IcyTitle title) {
    auto& stream = *static_cast<IcyStream*>(p);
    try {
        while (size) {
            const auto part = std::min(size, stream.remaining);
            if (!send(reinterpret_cast<const unsigned char*>(audio), part)) return 0;
            audio += part;
            size -= part;
            stream.remaining -= part;
            if (stream.remaining) continue;

            const char* source = nullptr;
            std::size_t title_size = 0;
            if (!title(&source, &title_size)) return 0;
            const std::string current(source, title_size);
            unsigned char framed[4081] = {};
            std::size_t count = 0;
            if (!stream.has_title || current != stream.last_title) {
                std::string label = "StreamTitle='";
                for (unsigned char ch : current) {
                    if (label.size() >= 4080) break;
                    if (ch == '\'') label += "\xe2\x80\x99";
                    else if (ch) label += static_cast<char>(ch);
                }
                label += "';";
                count = std::min<std::size_t>(4080, label.size());
                framed[0] = static_cast<unsigned char>((count + 15) / 16);
                std::memcpy(framed + 1, label.data(), count);
                stream.last_title = current;
                stream.has_title = true;
            }
            if (!send(framed, 1 + framed[0] * 16)) return 0;
            stream.remaining = stream.interval;
        }
    } catch (...) { return -1; }
    return 1;
}
}

using AudienceRead = int (*)(unsigned char*, std::size_t);
using AudiencePublish = int (*)(const unsigned char*, std::size_t);

extern "C" SRB_EXPORT int srb_audience_source_pump(AudienceRead receive, AudiencePublish publish) {
    unsigned char buffer[4096];
    for (;;) {
        const int received = receive(buffer, sizeof(buffer));
        if (received == -2) continue;  // A quiet socket may resume streaming.
        if (received <= 0) return received;
        if (static_cast<std::size_t>(received) > sizeof(buffer)) return -1;
        if (!publish(buffer, static_cast<std::size_t>(received))) return 0;
    }
}

using EncoderWrite = std::size_t (*)(void*, const unsigned char*, std::size_t);

extern "C" SRB_EXPORT int srb_encoder_queue_pump(void* p, void* pipe, EncoderWrite write) {
    auto& q = *static_cast<EncoderQueue*>(p);
    while (true) {
        const unsigned char* data = nullptr;
        std::size_t bytes = 0;
        const int taken = srb_encoder_queue_take(p, &data, &bytes, 200);
        if (taken < 0) return 1;
        if (!taken) continue;
        while (bytes) {
            {
                const std::lock_guard<std::mutex> lock(q.mutex);
                if (q.closed) return 1;
            }
            const auto sent = write(pipe, data, bytes);
            if (!sent || sent > bytes) return 0;
            data += sent;
            bytes -= sent;
        }
    }
}

#if defined(_WIN32)
struct EncoderPipe {
    HANDLE handle;
    DWORD error = ERROR_SUCCESS;
};

static std::size_t write_encoder_pipe(void* opaque, const unsigned char* src, std::size_t bytes) {
    auto& pipe = *static_cast<EncoderPipe*>(opaque);
    DWORD written = 0;
    const auto request = static_cast<DWORD>(std::min(bytes, static_cast<std::size_t>(MAXDWORD)));
    if (!WriteFile(pipe.handle, src, request, &written, nullptr)) {
        pipe.error = GetLastError();
        return 0;
    }
    return written;
}

extern "C" SRB_EXPORT unsigned long srb_encoder_queue_feed(void* queue, void* handle) {
    EncoderPipe pipe{static_cast<HANDLE>(handle)};
    if (srb_encoder_queue_pump(queue, &pipe, write_encoder_pipe)) return ERROR_SUCCESS;
    return pipe.error != ERROR_SUCCESS ? pipe.error : ERROR_BROKEN_PIPE;
}
#endif

using StreamRead = std::size_t (*)(void*, unsigned char*, std::size_t);
extern "C" SRB_EXPORT int srb_remote_read_packet(void* source, StreamRead receive, unsigned char* dst) {
    const auto read_exact = [&](unsigned char* target, std::size_t remaining) {
        while (remaining) {
            const auto received = receive(source, target, remaining);
            if (!received || received > remaining) return false;
            target += received;
            remaining -= received;
        }
        return true;
    };
    unsigned char header[2];
    if (!read_exact(header, sizeof(header))) return 0;
    const auto size = (static_cast<unsigned>(header[0]) << 8) | header[1];
    if (!size || size > remote_packet_limit) return -1;
    return read_exact(dst, size) ? static_cast<int>(size) : 0;
}

extern "C" SRB_EXPORT int srb_vst_exchange(void* reader, StreamRead read, void* writer,
    EncoderWrite write, const float* input, float* output, std::size_t frames) {
    if (!frames || frames > 8192) return -1;
    const unsigned char expected[] = {'V', 'S', 'T', '1',
        static_cast<unsigned char>(frames & 255), static_cast<unsigned char>(frames >> 8), 0, 0,
        2, 0, 0, 0};
    const auto write_all = [&](const unsigned char* src, std::size_t bytes) {
        while (bytes) {
            const auto sent = write(writer, src, bytes);
            if (!sent || sent > bytes) return false;
            src += sent;
            bytes -= sent;
        }
        return true;
    };
    const auto read_all = [&](unsigned char* dst, std::size_t bytes) {
        while (bytes) {
            const auto got = read(reader, dst, bytes);
            if (!got || got > bytes) return false;
            dst += got;
            bytes -= got;
        }
        return true;
    };
    const auto bytes = frames * 2 * sizeof(float);
    if (!write_all(expected, sizeof(expected)) ||
        !write_all(reinterpret_cast<const unsigned char*>(input), bytes)) return 0;
    unsigned char header[sizeof(expected)];
    if (!read_all(header, sizeof(header))) return 0;
    if (std::memcmp(header, expected, sizeof(header)) != 0) return -1;
    if (!read_all(reinterpret_cast<unsigned char*>(output), bytes)) return 0;
    return std::all_of(output, output + frames * 2, [](float sample) {
        return std::isfinite(sample);
    }) ? 1 : -2;
}

constexpr std::size_t tunnel_control_limit = 65536;
constexpr std::size_t tunnel_audio_limit = 262144;

extern "C" SRB_EXPORT std::size_t srb_tunnel_pack(unsigned char* out, unsigned kind,
    const char* name, std::size_t name_size, const char* data, std::size_t size) {
    if ((kind != 1 && kind != 2) || !size || name_size > 1024 ||
        (kind == 1 && name_size) || (kind == 2 && !name_size)) return 0;
    const auto prefix = kind == 2 ? name_size + 2 : 0;
    const auto limit = kind == 1 ? tunnel_control_limit : tunnel_audio_limit;
    if (size > limit - prefix) return 0;
    const auto payload = prefix + size;
    out[0] = static_cast<unsigned char>(kind);
    for (int i = 0; i < 4; ++i) out[i + 1] = static_cast<unsigned char>(payload >> (24 - 8 * i));
    if (prefix) {
        out[5] = static_cast<unsigned char>(name_size >> 8);
        out[6] = static_cast<unsigned char>(name_size);
        std::memcpy(out + 7, name, name_size);
    }
    std::memcpy(out + 5 + prefix, data, size);
    return 5 + payload;
}

extern "C" SRB_EXPORT int srb_tunnel_read(StreamRead receive, unsigned char* dst,
    std::size_t* payload_size, std::size_t* name_size) {
    const auto exact = [&](unsigned char* target, std::size_t count) {
        while (count) {
            const auto got = receive(nullptr, target, count);
            if (!got || got > count) return false;
            target += got;
            count -= got;
        }
        return true;
    };
    unsigned char header[5];
    if (!exact(header, sizeof(header))) return 0;
    const int kind = header[0];
    if (kind != 1 && kind != 2) return -1;
    std::size_t size = 0;
    for (int i = 1; i < 5; ++i) size = (size << 8) | header[i];
    if (!size || size > (kind == 1 ? tunnel_control_limit : tunnel_audio_limit)) return -2;
    if (!exact(dst, size)) return 0;
    *payload_size = size;
    *name_size = 0;
    if (kind == 2) {
        if (size < 3) return -3;
        *name_size = (static_cast<std::size_t>(dst[0]) << 8) | dst[1];
        if (!*name_size || *name_size > 1024 || size <= 2 + *name_size) return -4;
    }
    return kind;
}

using StreamObserve = int (*)(const unsigned char*, std::size_t);

extern "C" SRB_EXPORT int srb_encoded_pump(void* reader, StreamRead read, void* sender,
    EncoderWrite send, StreamObserve observe) {
    unsigned char block[4096];
    for (;;) {
        const auto count = read(reader, block, sizeof(block));
        if (!count) return 1;
        if (count > sizeof(block)) return -1;
        std::size_t cursor = 0;
        while (cursor < count) {
            const auto sent = send(sender, block + cursor, count - cursor);
            if (!sent || sent > count - cursor) return -1;
            cursor += sent;
        }
        if (observe && !observe(block, count)) return 0;
    }
}

extern "C" SRB_EXPORT int srb_encoder_response(void* reader, StreamRead read, int shoutcast) {
    unsigned char response[8192];
    std::size_t size = 0;
    while (size < sizeof(response)) {
        const auto capacity = std::min<std::size_t>(1024, sizeof(response) - size);
        const auto received = read(reader, response + size, capacity);
        if (!received || received > capacity) break;
        size += received;
        const auto end = std::find(response, response + size, static_cast<unsigned char>('\n'));
        if (shoutcast) {
            const unsigned char token[] = {'O', 'K', '2'};
            if (std::search(response, end, token, token + sizeof(token)) != end) return 200;
        }
        if (end != response + size) {
            size = static_cast<std::size_t>(end - response);
            break;
        }
    }
    if (shoutcast) return -1;

    const auto whitespace = [](unsigned char ch) {
        return ch == ' ' || (ch >= '\t' && ch <= '\r') || ch == 0x85 || ch == 0xa0
            || (ch >= 0x1c && ch <= 0x1f);
    };
    const auto end = response + size;
    const auto first = std::find_if_not(response, end, whitespace);
    const auto first_end = std::find_if(first, end, whitespace);
    if (!((first_end - first >= 5 && std::memcmp(first, "HTTP/", 5) == 0)
          || (first_end - first >= 4 && std::memcmp(first, "ICE/", 4) == 0))) return -1;
    const auto code = std::find_if_not(first_end, end, whitespace);
    const auto code_end = std::find_if(code, end, whitespace);
    if (code_end - code != 3 || !std::all_of(code, code_end, [](unsigned char ch) {
        return ch >= '0' && ch <= '9';
    })) return -1;
    return (code[0] - '0') * 100 + (code[1] - '0') * 10 + code[2] - '0';
}

#if defined(_WIN32)
static std::size_t read_encoder_pipe(void* opaque, unsigned char* dst, std::size_t bytes) {
    auto& pipe = *static_cast<EncoderPipe*>(opaque);
    DWORD received = 0;
    if (!ReadFile(pipe.handle, dst, static_cast<DWORD>(bytes), &received, nullptr)) {
        const auto error = GetLastError();
        if (error != ERROR_BROKEN_PIPE && error != ERROR_HANDLE_EOF) pipe.error = error;
        return 0;
    }
    return received;
}

extern "C" SRB_EXPORT int srb_vst_pipe_exchange(void* reader, void* writer, const float* input,
    float* output, std::size_t frames) {
    EncoderPipe input_pipe{static_cast<HANDLE>(reader)};
    EncoderPipe output_pipe{static_cast<HANDLE>(writer)};
    return srb_vst_exchange(&input_pipe, read_encoder_pipe, &output_pipe, write_encoder_pipe,
                            input, output, frames);
}

struct EncoderSocket {
    SOCKET socket;
    std::chrono::milliseconds timeout;
    std::chrono::steady_clock::time_point deadline{};
    std::size_t remaining = 0;
    int error = 0;
};

static std::size_t send_encoder_socket(void* opaque, const unsigned char* src, std::size_t bytes) {
    auto& out = *static_cast<EncoderSocket*>(opaque);
    using Clock = std::chrono::steady_clock;
    if (!out.remaining) {
        out.deadline = Clock::now() + out.timeout;
        out.remaining = bytes;
    }
    for (;;) {
        const auto left = std::chrono::duration_cast<std::chrono::microseconds>(out.deadline - Clock::now());
        if (left.count() <= 0) {
            out.error = WSAETIMEDOUT;
            return 0;
        }
        fd_set writable;
        FD_ZERO(&writable);
        FD_SET(out.socket, &writable);
        timeval wait{static_cast<long>(left.count() / 1000000), static_cast<long>(left.count() % 1000000)};
        const auto ready = select(0, nullptr, &writable, nullptr, &wait);
        if (ready <= 0) {
            out.error = ready == 0 ? WSAETIMEDOUT : WSAGetLastError();
            if (out.error == WSAEINTR) continue;
            return 0;
        }
        const auto request = static_cast<int>(std::min(bytes, static_cast<std::size_t>(INT_MAX)));
        const int sent = send(out.socket, reinterpret_cast<const char*>(src), request, 0);
        if (sent > 0) {
            out.remaining -= static_cast<std::size_t>(sent);
            return static_cast<std::size_t>(sent);
        }
        out.error = sent == 0 ? WSAECONNRESET : WSAGetLastError();
        if (out.error != WSAEWOULDBLOCK && out.error != WSAEINTR) return 0;
    }
}

static std::size_t receive_encoder_socket(void* opaque, unsigned char* dst, std::size_t bytes) {
    auto& input = *static_cast<EncoderSocket*>(opaque);
    const auto deadline = std::chrono::steady_clock::now() + input.timeout;
    for (;;) {
        const auto left = std::chrono::duration_cast<std::chrono::microseconds>(deadline - std::chrono::steady_clock::now());
        if (left.count() <= 0) {
            input.error = WSAETIMEDOUT;
            return 0;
        }
        fd_set readable;
        FD_ZERO(&readable);
        FD_SET(input.socket, &readable);
        timeval wait{static_cast<long>(left.count() / 1000000), static_cast<long>(left.count() % 1000000)};
        const auto ready = select(0, &readable, nullptr, nullptr, &wait);
        if (ready <= 0) {
            input.error = ready == 0 ? WSAETIMEDOUT : WSAGetLastError();
            if (input.error == WSAEINTR) continue;
            return 0;
        }
        const int received = recv(input.socket, reinterpret_cast<char*>(dst), static_cast<int>(bytes), 0);
        if (received >= 0) {
            input.error = 0;
            return static_cast<std::size_t>(received);
        }
        input.error = WSAGetLastError();
        if (input.error != WSAEWOULDBLOCK && input.error != WSAEINTR) return 0;
    }
}

extern "C" SRB_EXPORT int srb_encoder_handshake(std::size_t socket, unsigned timeout_ms,
    const unsigned char* request, std::size_t size, int shoutcast, unsigned long* error) {
    EncoderSocket transport{static_cast<SOCKET>(socket), std::chrono::milliseconds(timeout_ms)};
    while (size) {
        const auto sent = send_encoder_socket(&transport, request, size);
        if (!sent) {
            *error = static_cast<DWORD>(transport.error);
            return -1;
        }
        request += sent;
        size -= sent;
    }
    transport.error = 0;
    const int code = srb_encoder_response(&transport, receive_encoder_socket, shoutcast);
    *error = static_cast<DWORD>(transport.error);
    return code;
}

extern "C" SRB_EXPORT unsigned long srb_ffmpeg_stop(void* handle, int wait, unsigned timeout_ms) {
    HANDLE child = static_cast<HANDLE>(handle);
    const auto state = WaitForSingleObject(child, 0);
    if (state == WAIT_OBJECT_0) return ERROR_SUCCESS;
    if (state == WAIT_FAILED) return GetLastError();
    if (!TerminateProcess(child, 1)) {
        const auto error = GetLastError();
        // Another thread or natural EOF may have completed the process.
        if (WaitForSingleObject(child, 0) != WAIT_OBJECT_0) return error;
        return ERROR_SUCCESS;
    }
    if (!wait) return ERROR_SUCCESS;
    switch (WaitForSingleObject(child, timeout_ms)) {
        case WAIT_OBJECT_0: return ERROR_SUCCESS;
        case WAIT_TIMEOUT: return ERROR_TIMEOUT;
        default: return GetLastError();
    }
}

extern "C" SRB_EXPORT int srb_encoded_send(void* handle, std::size_t socket, unsigned timeout_ms,
    StreamObserve observe, unsigned long* error) {
    EncoderPipe input{static_cast<HANDLE>(handle)};
    EncoderSocket output{static_cast<SOCKET>(socket), std::chrono::milliseconds(timeout_ms)};
    const int result = srb_encoded_pump(&input, read_encoder_pipe, &output, send_encoder_socket, observe);
    *error = input.error ? input.error : (result < 0 ? static_cast<DWORD>(output.error) : 0);
    return result;
}
#endif

struct RelayBuffer {
    std::vector<float> samples;
    std::size_t block_samples, capacity, head = 0, count = 0;
    bool closed = false;
    std::mutex mutex;
    std::condition_variable readable, writable;

    RelayBuffer(std::size_t frames, std::size_t blocks)
        : samples(frames * 2 * blocks), block_samples(frames * 2), capacity(blocks) {}
};

extern "C" {
SRB_EXPORT void* srb_relay_create(std::size_t frames, std::size_t capacity) {
    if (!frames || !capacity || frames > (static_cast<std::size_t>(-1) / 2) / capacity)
        return nullptr;
    try { return new RelayBuffer(frames, capacity); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_relay_destroy(void* p) { delete static_cast<RelayBuffer*>(p); }

SRB_EXPORT void srb_relay_close(void* p) {
    auto& buffer = *static_cast<RelayBuffer*>(p);
    const std::lock_guard<std::mutex> lock(buffer.mutex);
    buffer.closed = true;
    buffer.readable.notify_all();
    buffer.writable.notify_all();
}

SRB_EXPORT int srb_relay_empty(void* p) {
    auto& buffer = *static_cast<RelayBuffer*>(p);
    const std::lock_guard<std::mutex> lock(buffer.mutex);
    return buffer.count == 0;
}

SRB_EXPORT int srb_relay_put(void* p, const float* src, unsigned timeout_ms) {
    auto& buffer = *static_cast<RelayBuffer*>(p);
    std::unique_lock<std::mutex> lock(buffer.mutex);
    if (!buffer.writable.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&buffer] {
        return buffer.closed || buffer.count < buffer.capacity;
    })) return 0;
    if (buffer.closed) return -1;
    const auto tail = (buffer.head + buffer.count) % buffer.capacity;
    std::memcpy(buffer.samples.data() + tail * buffer.block_samples, src,
                buffer.block_samples * sizeof(float));
    ++buffer.count;
    buffer.readable.notify_one();
    return 1;
}

SRB_EXPORT int srb_relay_get(void* p, float* dst, unsigned timeout_ms) {
    auto& buffer = *static_cast<RelayBuffer*>(p);
    std::unique_lock<std::mutex> lock(buffer.mutex);
    if (!buffer.readable.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&buffer] {
        return buffer.closed || buffer.count != 0;
    })) return 0;
    if (!buffer.count) return -1;
    std::memcpy(dst, buffer.samples.data() + buffer.head * buffer.block_samples,
                buffer.block_samples * sizeof(float));
    buffer.head = (buffer.head + 1) % buffer.capacity;
    --buffer.count;
    buffer.writable.notify_one();
    return 1;
}
}

extern "C" SRB_EXPORT int srb_relay_pump(void* p, void* pipe, StreamRead receive) {
    auto& buffer = *static_cast<RelayBuffer*>(p);
    try {
        std::vector<float> staging(buffer.block_samples);
        auto* bytes = reinterpret_cast<unsigned char*>(staging.data());
        const auto size = staging.size() * sizeof(float);
        for (;;) {
            {
                const std::lock_guard<std::mutex> lock(buffer.mutex);
                if (buffer.closed) return 1;
            }
            std::size_t filled = 0;
            while (filled < size) {
                const auto received = receive(pipe, bytes + filled, size - filled);
                if (!received) return 1;
                if (received > size - filled) return 0;
                filled += received;
            }
            int result;
            do {
                result = srb_relay_put(p, staging.data(), 200);
            } while (result == 0);
            if (result < 0) return 1;
        }
    } catch (...) { return 0; }
}

#if defined(_WIN32)
extern "C" SRB_EXPORT unsigned long srb_relay_feed(void* p, void* handle) {
    EncoderPipe input{static_cast<HANDLE>(handle)};
    const bool success = srb_relay_pump(p, &input, read_encoder_pipe) != 0;
    return input.error ? input.error : (success ? ERROR_SUCCESS : ERROR_READ_FAULT);
}
#endif

struct AudioQueue {
    std::deque<std::vector<float>> chunks;
    // Keep a small pool of consumed blocks so steady-state append/read cycles
    // reuse their sample storage instead of allocating a fresh vector each time.
    std::vector<std::vector<float>> free_blocks;
    std::size_t frames = 0, offset = 0;
    static constexpr std::size_t max_cached_blocks = 32;
    static constexpr std::size_t max_cached_samples_per_block = 16384;

    AudioQueue() { free_blocks.reserve(max_cached_blocks); }

    void recycle_front() {
        if (chunks.empty()) return;
        // Do not retain unusually large blocks indefinitely: keep the pool
        // bounded in both block count and retained sample capacity.
        if (free_blocks.size() < max_cached_blocks &&
            chunks.front().capacity() <= max_cached_samples_per_block)
            free_blocks.emplace_back(std::move(chunks.front()));
        chunks.pop_front();
        offset = 0;
    }
};
extern "C" {
SRB_EXPORT void* srb_queue_create() { try { return new AudioQueue; } catch (...) { return nullptr; } }
SRB_EXPORT void srb_queue_destroy(void* p) { delete static_cast<AudioQueue*>(p); }
SRB_EXPORT int srb_queue_append(void* p, const float* src, std::size_t frames) {
    auto& q = *static_cast<AudioQueue*>(p);
    if (!frames) return 1;
    const auto max_size = static_cast<std::size_t>(-1);
    if (!src || frames > max_size / (2*sizeof(float)) ||
        frames > max_size - q.frames) return 0;
    try {
        std::vector<float> block;
        if (!q.free_blocks.empty()) {
            block = std::move(q.free_blocks.back());
            q.free_blocks.pop_back();
        }
        block.resize(frames*2);
        std::memcpy(block.data(), src, frames*2*sizeof(float));
        q.chunks.emplace_back(std::move(block));
        q.frames += frames;
        return 1;
    } catch (...) { return 0; }
}
SRB_EXPORT std::size_t srb_queue_frames(void* p) { return static_cast<AudioQueue*>(p)->frames; }
SRB_EXPORT std::size_t srb_queue_chunks(void* p) { return static_cast<AudioQueue*>(p)->chunks.size(); }
SRB_EXPORT void srb_queue_drop(void* p) {
    auto& q = *static_cast<AudioQueue*>(p);
    if (q.chunks.empty()) return;
    q.frames -= q.chunks.front().size()/2 - q.offset;
    q.recycle_front();
}

SRB_EXPORT void srb_queue_trim(void* p, std::size_t limit) {
    auto& q = *static_cast<AudioQueue*>(p);
    while (q.frames > limit && q.chunks.size() > 1)
        srb_queue_drop(p);
}

SRB_EXPORT std::size_t srb_queue_read(void* p, float* dst, std::size_t frames) {
    auto& q = *static_cast<AudioQueue*>(p);
    std::size_t done = 0;
    while (done < frames && !q.chunks.empty()) {
        auto& head = q.chunks.front();
        auto n = head.size()/2 - q.offset;
        if (n > frames-done) n = frames-done;
        if (n) std::memcpy(dst+done*2, head.data()+q.offset*2, n*2*sizeof(float));
        done += n; q.offset += n; q.frames -= n;
        if (q.offset == head.size()/2) q.recycle_front();
    }
    return done;
}
}

struct BusDispatchQueue {
    std::vector<float> audio;
    std::vector<unsigned char> has_audio;
    std::size_t samples, capacity, head = 0, count = 0;
    bool closed = false;
    std::mutex mutex;
    std::condition_variable ready;

    BusDispatchQueue(std::size_t frames, std::size_t slots)
        : audio(frames * 2 * slots), has_audio(slots), samples(frames * 2), capacity(slots) {}
};

extern "C" {
SRB_EXPORT void* srb_bus_queue_create(std::size_t frames, std::size_t capacity) {
    if (!frames || !capacity || frames > (static_cast<std::size_t>(-1) / 2) / capacity)
        return nullptr;
    try { return new BusDispatchQueue(frames, capacity); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_bus_queue_destroy(void* p) { delete static_cast<BusDispatchQueue*>(p); }

SRB_EXPORT void srb_bus_queue_close(void* p) {
    auto& q = *static_cast<BusDispatchQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    q.closed = true;
    q.ready.notify_all();
}

SRB_EXPORT int srb_bus_queue_push(void* p, const float* block) {
    auto& q = *static_cast<BusDispatchQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    if (q.closed) return 0;
    const auto tail = (q.head + q.count) % q.capacity;
    q.has_audio[tail] = block != nullptr;
    if (block) std::memcpy(q.audio.data() + tail * q.samples, block, q.samples * sizeof(float));
    const bool dropped = q.count == q.capacity;
    if (dropped) q.head = (q.head + 1) % q.capacity;
    else ++q.count;
    q.ready.notify_one();
    return dropped;
}

// 0 = timeout/closed, 1 = PCM, 2 = output reconfiguration marker.
SRB_EXPORT int srb_bus_queue_take(void* p, float* dst, unsigned timeout_ms) {
    auto& q = *static_cast<BusDispatchQueue*>(p);
    std::unique_lock<std::mutex> lock(q.mutex);
    if (!q.ready.wait_for(lock, std::chrono::milliseconds(timeout_ms),
                          [&q] { return q.closed || q.count != 0; }) || q.closed) return 0;
    const auto index = q.head;
    q.head = (q.head + 1) % q.capacity;
    --q.count;
    if (!q.has_audio[index]) return 2;
    std::memcpy(dst, q.audio.data() + index * q.samples, q.samples * sizeof(float));
    return 1;
}
}

struct BusClock {
    using Clock = std::chrono::steady_clock;
    using Seconds = std::chrono::duration<double>;
    std::mutex mutex;
    std::condition_variable ready;
    const Seconds period;
    std::chrono::time_point<Clock, Seconds> next;
    bool stopped = false;

    explicit BusClock(double interval)
        : period(interval), next(std::chrono::time_point_cast<Seconds>(Clock::now())) {}
};

extern "C" {
SRB_EXPORT void* srb_bus_clock_create(double period) {
    if (!std::isfinite(period) || period <= 0) return nullptr;
    try { return new BusClock(period); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_bus_clock_destroy(void* p) { delete static_cast<BusClock*>(p); }

SRB_EXPORT void srb_bus_clock_stop(void* p) {
    auto& clock = *static_cast<BusClock*>(p);
    const std::lock_guard<std::mutex> lock(clock.mutex);
    clock.stopped = true;
    clock.ready.notify_one();
}

SRB_EXPORT int srb_bus_clock_next(void* p) {
    auto& clock = *static_cast<BusClock*>(p);
    std::unique_lock<std::mutex> lock(clock.mutex);
    if (clock.ready.wait_until(lock, clock.next, [&clock] { return clock.stopped; })) return 0;
    clock.next += clock.period;
    const auto now = BusClock::Clock::now();
    if (clock.next < now - clock.period * 12) clock.next = now - clock.period * 4;
    return 1;
}
}

struct RecordingQueue {
    AudioQueue audio;
    std::mutex mutex;
    std::condition_variable ready;
    std::size_t dropped = 0;
    bool closed = false;
};

extern "C" {
SRB_EXPORT void* srb_recording_queue_create() {
    try { return new RecordingQueue; } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_recording_queue_destroy(void* p) { delete static_cast<RecordingQueue*>(p); }

SRB_EXPORT void srb_recording_queue_close(void* p) {
    auto& q = *static_cast<RecordingQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    q.closed = true;
    q.ready.notify_one();
}

SRB_EXPORT void srb_recording_queue_push(void* p, const float* src, std::size_t frames,
                                        std::size_t limit) {
    auto& q = *static_cast<RecordingQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    if (q.closed || !frames) return;
    if (q.audio.frames > limit || frames > limit - q.audio.frames ||
        !srb_queue_append(&q.audio, src, frames)) {
        const auto remaining = static_cast<std::size_t>(-1) - q.dropped;
        q.dropped += std::min(frames, remaining);
        return;
    }
    q.ready.notify_one();
}

SRB_EXPORT std::size_t srb_recording_queue_read(void* p, float* dst, std::size_t frames,
                                              std::size_t* dropped) {
    auto& q = *static_cast<RecordingQueue*>(p);
    std::unique_lock<std::mutex> lock(q.mutex);
    q.ready.wait(lock, [&q] { return q.closed || q.audio.frames != 0; });
    *dropped = q.dropped;
    q.dropped = 0;
    return srb_queue_read(&q.audio, dst, frames);
}

SRB_EXPORT std::size_t srb_recording_queue_take_drops(void* p) {
    auto& q = *static_cast<RecordingQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    const auto dropped = q.dropped;
    q.dropped = 0;
    return dropped;
}
}

struct PlaybackQueue {
    AudioQueue audio;
    std::mutex mutex;
    std::size_t capacity;
    std::size_t underflow = 0;
    std::size_t driver_underflow = 0;

    explicit PlaybackQueue(std::size_t capacity) : capacity(capacity) {}

    std::size_t render(float* dst, std::size_t frames) {
        const auto copied = srb_queue_read(&audio, dst, frames);
        if (copied < frames) {
            std::memset(dst + copied * 2, 0, (frames - copied) * 2 * sizeof(float));
            ++underflow;
        }
        return copied;
    }
};

extern "C" {
SRB_EXPORT void* srb_portaudio_output_create(std::size_t capacity) {
    if (!capacity) return nullptr;
    try { return new PlaybackQueue(capacity); } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_portaudio_output_destroy(void* p) { delete static_cast<PlaybackQueue*>(p); }

SRB_EXPORT int srb_portaudio_output_push(void* p, const float* src, std::size_t frames) {
    auto& q = *static_cast<PlaybackQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    // An already-started block belongs to the callback, outside the pending limit.
    const auto pending = q.audio.chunks.size() - (q.audio.offset != 0 ? 1 : 0);
    if (pending >= q.capacity) return 0;
    return srb_queue_append(&q.audio, src, frames);
}

SRB_EXPORT std::size_t srb_portaudio_output_render(void* p, float* dst, std::size_t frames) {
    auto& q = *static_cast<PlaybackQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    return q.render(dst, frames);
}

SRB_EXPORT void srb_portaudio_output_take_stats(void* p, std::size_t* underflow, std::size_t* driver) {
    auto& q = *static_cast<PlaybackQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    *underflow = q.underflow;
    *driver = q.driver_underflow;
    q.underflow = 0;
    q.driver_underflow = 0;
}

// PortAudio's callback ABI uses unsigned long for both the frame count and flags.
struct PaStreamCallbackTimeInfo;
SRB_EXPORT int srb_portaudio_output_callback(const void*, void* output, unsigned long frames,
    const PaStreamCallbackTimeInfo*, unsigned long flags, void* p) {
    constexpr unsigned long paOutputUnderflow = 0x00000004;
    auto& q = *static_cast<PlaybackQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    if (flags & paOutputUnderflow) ++q.driver_underflow;
    q.render(static_cast<float*>(output), frames);
    return 0; // paContinue
}
}

extern "C" {
SRB_EXPORT void srb_transition(float* dst, std::size_t frames, double elapsed, double duration, double rate, int entering) {
    for (std::size_t i = 0; i < frames; ++i) {
        double p = std::clamp((elapsed + double(i)/rate)/std::max(duration, 0.000001), 0.0, 1.0);
        dst[i] = static_cast<float>(entering ? p : 1.0-p);
    }
}
SRB_EXPORT void srb_duck_envelope(float* dst, std::size_t frames, double a, double b, double c, double d) {
    for (std::size_t i = 0; i < frames; ++i) {
        double t = frames > 1 ? double(i)/double(frames-1) : 0.0;
        dst[i] = std::min(static_cast<float>(a+(b-a)*t), static_cast<float>(c+(d-c)*t));
    }
}
}

extern "C" SRB_EXPORT float srb_voice_rms(const float* src, std::size_t frames) {
    if (!frames) return 0.0f;
    double left = 0.0, right = 0.0;
    for (std::size_t i = 0; i < frames; ++i) {
        const float l = src[2*i], r = src[2*i+1];
        left += l*l;
        right += r*r;
    }
    return std::sqrt(static_cast<float>(std::max(left, right)/frames));
}

extern "C" SRB_EXPORT void srb_tone_power(double* dst, const double* samples, const double* real, const double* imag, std::size_t frames, std::size_t bins) {
    for (std::size_t k = 0; k < bins; ++k) {
        double re = 0.0, im = 0.0;
        for (std::size_t i = 0; i < frames; ++i) {
            re += samples[i] * real[k*frames+i];
            im += samples[i] * imag[k*frames+i];
        }
        dst[k] = re*re + im*im;
    }
}

#include <cstdint>
static void write_pcm16le(unsigned char* dst, float value) {
    if (std::isnan(value)) value = 0.0f;
    value = std::clamp(value, -1.0f, 1.0f);
    const auto sample = static_cast<std::uint16_t>(static_cast<std::int16_t>(value * 32767.0f));
    dst[0] = static_cast<unsigned char>(sample & 255);
    dst[1] = static_cast<unsigned char>(sample >> 8);
}

extern "C" SRB_EXPORT void srb_pcm16le(unsigned char* dst, const float* src, std::size_t samples) {
    for (std::size_t i = 0; i < samples; ++i) {
        write_pcm16le(dst + 2 * i, src[i]);
    }
}

extern "C" SRB_EXPORT void srb_encoder_pcm16le(
    unsigned char* dst, const float* src, std::size_t frames, std::size_t channels,
    float divisor) {
    if (channels == 2 && divisor == 1.0f) {
        srb_pcm16le(dst, src, frames * 2);
        return;
    }
    const std::size_t right_channel = channels == 1 ? 0 : 1;
    for (std::size_t i = 0; i < frames; ++i) {
        write_pcm16le(dst + 4 * i, src[i * channels] / divisor);
        write_pcm16le(dst + 4 * i + 2, src[i * channels + right_channel] / divisor);
    }
}

extern "C" SRB_EXPORT float srb_peak(const float* src, std::size_t samples) {
    float peak = 0.0f;
    for (std::size_t i = 0; i < samples; ++i) {
        if (std::isnan(src[i])) return src[i];
        peak = std::max(peak, std::fabs(src[i]));
    }
    return peak;
}

struct PeakState {
    double peak, maximum;
    std::size_t clips;
};

extern "C" SRB_EXPORT void srb_encoder_meter(PeakState* state, const float* block,
    std::size_t count) {
    state->peak = srb_peak(block, count);
    state->maximum = std::max(state->maximum, state->peak);
    state->clips += state->peak >= 1.0;
}

extern "C" SRB_EXPORT int srb_encoder_decoded_meter(PeakState* state, const char* data,
    std::size_t bytes) {
    float peak = 0.0f;
    for (std::size_t i = 0; i + sizeof(float) <= bytes; i += sizeof(float)) {
        float sample;
        std::memcpy(&sample, data + i, sizeof(sample));
        // Preserve the peak monitor's suppression of invalid decoder readings.
        if (!std::isfinite(sample)) return 0;
        peak = std::max(peak, std::fabs(sample));
    }
    if (bytes < sizeof(float)) return 0;
    state->peak = peak;
    state->maximum = std::max(state->maximum, state->peak);
    state->clips += state->peak >= 1.0;
    return 1;
}

extern "C" SRB_EXPORT void srb_clip_float(float* dst, const float* src, std::size_t samples) {
    for (std::size_t i = 0; i < samples; ++i)
        dst[i] = std::clamp(src[i], -1.0f, 1.0f);
}

extern "C" SRB_EXPORT void srb_modulated_delay(float* dst, const float* joined, std::size_t history, std::size_t frames, double sr, double phase, double rate, double depth, double delay, double width, double mix) {
    constexpr double pi = 3.14159265358979323846;
    for (std::size_t i = 0; i < frames; ++i) {
        const double p = phase + i*(2*pi*rate/sr);
        for (std::size_t ch = 0; ch < 2; ++ch) {
            const double mod = std::sin(p + ch*pi*width/100.0);
            const double d = std::clamp((delay+depth*mod)*sr/1000.0, 1.0, double(history-2));
            const double read = double(history+i)-d;
            const auto low = static_cast<std::size_t>(std::floor(read));
            const double frac = read-low;
            const float wet = static_cast<float>(joined[2*low+ch]*(1-frac)+joined[2*(low+1)+ch]*frac);
            dst[2*i+ch] = joined[2*(history+i)+ch]*static_cast<float>(1-mix)+wet*static_cast<float>(mix);
        }
    }
}

// Decode signed little-endian PCM without alignment or host-endian assumptions.
extern "C" SRB_EXPORT void srb_decode_pcm16le(float* dst, const unsigned char* src, std::size_t samples) {
    for (std::size_t i = 0; i < samples; ++i) {
        const unsigned int u = unsigned(src[2*i]) | (unsigned(src[2*i+1]) << 8);
        const int v = u >= 32768u ? int(u) - 65536 : int(u);
        dst[i] = float(v) / 32768.0f;
    }
}

extern "C" SRB_EXPORT void srb_encode_remote_pcm16le(unsigned char* dst, const float* src, std::size_t frames, int channels) {
    for (std::size_t i = 0; i < frames; ++i) {
        for (int ch = 0; ch < channels; ++ch) {
            float v = channels == 1 ? (src[2*i] + src[2*i+1])*0.5f : src[2*i+ch];
            if (std::isnan(v)) v = 0.0f;
            const float scaled = std::clamp(v, -1.0f, 1.0f)*32767.0f;
            const float low = std::floor(scaled);
            const float frac = scaled-low;
            int n = static_cast<int>(low);
            if (frac > 0.5f || (frac == 0.5f && n % 2 != 0)) ++n;
            const auto u = static_cast<std::uint16_t>(n);
            const auto j = i*channels+ch;
            dst[2*j] = static_cast<unsigned char>(u & 255);
            dst[2*j+1] = static_cast<unsigned char>(u >> 8);
        }
    }
}

extern "C" SRB_EXPORT void srb_decode_remote_pcm16le(float* dst, const unsigned char* src, std::size_t frames, int channels) {
    for (std::size_t i = 0; i < frames; ++i) {
        for (int ch = 0; ch < channels; ++ch) {
            const std::size_t j = i*channels+ch;
            const int u = static_cast<int>(src[2*j]) | (static_cast<int>(src[2*j+1]) << 8);
            const float v = (u >= 32768 ? u-65536 : u)/32768.0f;
            dst[2*i+ch] = v;
            if (channels == 1) dst[2*i+1] = v;
        }
    }
}

extern "C" SRB_EXPORT void srb_gain_clip_float(float* dst, const float* src, std::size_t samples, float gain) {
    for (std::size_t i = 0; i < samples; ++i)
        dst[i] = std::clamp(src[i] * gain, -1.0f, 1.0f);
}

extern "C" SRB_EXPORT float srb_remote_gain_ramp(float* dst, const float* src, std::size_t frames, std::size_t channels, double start, double step) {
    float gain = static_cast<float>(start);
    for (std::size_t i = 0; i < frames; ++i) {
        gain = static_cast<float>(std::clamp(start + step * static_cast<double>(i+1), 0.0, 1.0));
        for (std::size_t ch = 0; ch < channels; ++ch)
            dst[i*channels+ch] = src[i*channels+ch] * gain;
    }
    return gain;
}

extern "C" SRB_EXPORT double srb_max_channel_power(const float* src, std::size_t frames, std::size_t channels) {
    double peak = 0.0;
    for (std::size_t ch = 0; ch < channels; ++ch) {
        double sum = 0.0;
        for (std::size_t i = 0; i < frames; ++i) {
            const double v = src[i*channels+ch];
            sum += v*v;
        }
        if (std::isnan(sum)) return sum;
        peak = std::max(peak, sum/static_cast<double>(frames));
    }
    return peak;
}

extern "C" SRB_EXPORT std::int64_t srb_audible_window(const float* src, std::size_t frames, std::size_t channels, std::size_t window, float threshold, int reverse) {
    if (!window || !frames || !channels) return -1;
    const std::size_t count = 1 + (frames-1)/window;
    for (std::size_t k = 0; k < count; ++k) {
        const std::size_t w = reverse ? count-1-k : k;
        const std::size_t begin = w*window;
        const std::size_t end = begin + std::min(window, frames-begin);
        float peak = 0.0f;
        bool valid = true;
        for (std::size_t i = begin*channels; i < end*channels; ++i) {
            if (std::isnan(src[i])) { valid = false; break; }
            peak = std::max(peak, std::fabs(src[i]));
        }
        if (valid && peak >= threshold) return static_cast<std::int64_t>(w);
    }
    return -1;
}

extern "C" SRB_EXPORT void srb_resample_track(float* dst, const float* src, std::size_t frames, std::size_t channels, std::size_t count, double scale) {
    if (!frames) return;
    for (std::size_t i = 0; i < count; ++i) {
        const double pos = std::min(static_cast<double>(i) * scale, static_cast<double>(frames-1));
        const std::size_t left = static_cast<std::size_t>(pos);
        const std::size_t right = std::min(left+1, frames-1);
        const float fraction = static_cast<float>(pos-left);
        for (std::size_t ch = 0; ch < channels; ++ch) {
            const float a = src[left*channels+ch], b = src[right*channels+ch];
            dst[i*channels+ch] = a + (b-a)*fraction;
        }
    }
}

extern "C" SRB_EXPORT void srb_resample_track_window(float* dst, const float* src, std::size_t frames, std::size_t channels, std::size_t count, double scale, std::size_t pos, std::size_t offset, std::size_t total) {
    if (!frames || !total) return;
    for (std::size_t i = 0; i < count; ++i) {
        const double p = std::min((static_cast<double>(pos)+i)*scale, static_cast<double>(total-1));
        const std::size_t left = static_cast<std::size_t>(p);
        const std::size_t right = std::min(left+1, total-1);
        const float fraction = static_cast<float>(p-left);
        for (std::size_t ch = 0; ch < channels; ++ch) {
            const float a = src[(left-offset)*channels+ch], b = src[(right-offset)*channels+ch];
            dst[i*channels+ch] = a + (b-a)*fraction;
        }
    }
}

using SwrAlloc = void* (*)();
using SwrFree = void (*)(void**);
using SwrInit = int (*)(void*);
using SwrSet = int (*)(void*, const char*, const char*, int);
using SwrCapacity = int (*)(void*, int);
using SwrConvert = int (*)(void*, unsigned char**, int, const unsigned char**, int);

struct RemoteResampler {
    void* context;
    SwrFree release;
    SwrCapacity capacity;
    SwrConvert convert;
    ~RemoteResampler() { release(&context); }
};

extern "C" {
SRB_EXPORT void* srb_remote_resampler_create(SwrAlloc alloc, SwrFree release, SwrInit init,
    SwrSet set, SwrCapacity capacity, SwrConvert convert, const char* source_rate, const char* target_rate) {
    auto* context = alloc();
    if (!context) return nullptr;
    if (set(context, "in_chlayout", "stereo", 0) < 0 || set(context, "out_chlayout", "stereo", 0) < 0
        || set(context, "in_sample_fmt", "flt", 0) < 0 || set(context, "out_sample_fmt", "flt", 0) < 0
        || set(context, "in_sample_rate", source_rate, 0) < 0
        || set(context, "out_sample_rate", target_rate, 0) < 0 || init(context) < 0) {
        release(&context);
        return nullptr;
    }
    try { return new RemoteResampler{context, release, capacity, convert}; }
    catch (...) { release(&context); return nullptr; }
}

SRB_EXPORT void srb_remote_resampler_destroy(void* p) { delete static_cast<RemoteResampler*>(p); }

SRB_EXPORT int srb_remote_resampler_capacity(void* p, int frames) {
    auto& resampler = *static_cast<RemoteResampler*>(p);
    return resampler.capacity(resampler.context, frames);
}

SRB_EXPORT int srb_remote_resampler_convert(void* p, float* dst, int capacity,
    const float* src, int frames) {
    auto& resampler = *static_cast<RemoteResampler*>(p);
    if (!frames) return 0;
    auto* out = reinterpret_cast<unsigned char*>(dst);
    const auto* in = reinterpret_cast<const unsigned char*>(src);
    return resampler.convert(resampler.context, &out, capacity, &in, frames);
}
}

using SoundFileWrite = std::int64_t (*)(void*, const float*, std::int64_t);

struct RecordingWriter {
    static constexpr std::size_t batch_size = 8192;
    void* file;
    SoundFileWrite write;
    std::array<float, batch_size * 2> buffer;
    std::size_t buffered = 0;
    std::size_t accepted = 0;
    bool failed = false;

    bool flush() {
        if (failed) return false;
        if (!buffered) return true;
        const auto count = static_cast<std::int64_t>(buffered);
        failed = write(file, buffer.data(), count) != count;
        buffered = 0;
        return !failed;
    }
};

extern "C" {
SRB_EXPORT void* srb_recording_create(void* file, SoundFileWrite write) {
    if (!file || !write) return nullptr;
    try { return new RecordingWriter{file, write, {}}; } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_recording_destroy(void* p) { delete static_cast<RecordingWriter*>(p); }

SRB_EXPORT int srb_recording_flush(void* p) { return static_cast<RecordingWriter*>(p)->flush(); }

SRB_EXPORT std::int64_t srb_recording_write(void* p, const float* stereo, std::size_t frames,
    std::size_t limit) {
    auto& writer = *static_cast<RecordingWriter*>(p);
    if (writer.failed) return -1;
    if (limit) {
        if (writer.accepted >= limit) return 0;
        frames = std::min(frames, limit - writer.accepted);
    }
    if (frames > static_cast<std::size_t>(INT64_MAX) ||
        frames > static_cast<std::size_t>(-1) - writer.accepted) return -1;
    std::size_t consumed = 0;
    while (consumed < frames) {
        const auto count = std::min(frames - consumed, writer.batch_size - writer.buffered);
        const auto* src = stereo + consumed * 2;
        if (writer.buffered == 0 && count == writer.batch_size) {
            if (writer.write(writer.file, src, count) != static_cast<std::int64_t>(count)) {
                writer.failed = true;
                return -1;
            }
        } else {
            std::memcpy(writer.buffer.data() + writer.buffered * 2, src, count * 2 * sizeof(float));
            writer.buffered += count;
            if (writer.buffered == writer.batch_size && !writer.flush()) return -1;
        }
        consumed += count;
        writer.accepted += count;
    }
    return static_cast<std::int64_t>(consumed);
}
}

struct HipHeader {
    int header_parsed, stereo, samplerate, bitrate, mode, mode_ext, framesize;
    unsigned long nsamp;
    int totalframes, framenum;
};

using HipInit = void* (*)();
using HipExit = int (*)(void*);
using HipDecode = int (*)(void*, unsigned char*, std::size_t, short*, short*, HipHeader*);

struct HipTrack {
    void* decoder;
    HipExit release;
    HipDecode decode;
    HipHeader header{};
    short left[1152], right[1152];
    int rate = 0, channels = 0;
    std::vector<float> output;
    ~HipTrack() { release(decoder); }
};

extern "C" {
SRB_EXPORT void* srb_hip_track_create(HipInit init, HipExit release, HipDecode decode) {
    auto* handle = init();
    if (!handle) return nullptr;
    try { return new HipTrack{handle, release, decode, {}, {}, {}, 0, 0, {}}; }
    catch (...) { release(handle); return nullptr; }
}

SRB_EXPORT void srb_hip_track_destroy(void* p) { delete static_cast<HipTrack*>(p); }

SRB_EXPORT int srb_hip_track_feed(void* p, const char* data, std::size_t size) {
    auto& track = *static_cast<HipTrack*>(p);
    unsigned char empty = 0;
    auto* bytes = size ? reinterpret_cast<unsigned char*>(const_cast<char*>(data)) : &empty;
    try {
        for (;;) {
            const int count = track.decode(track.decoder, bytes, size, track.left, track.right,
                                           &track.header);
            size = 0;
            if (count < 0 || count > 1152) return -1;
            if (!count) return 1;
            if (track.header.samplerate <= 0 || (track.header.stereo != 1 && track.header.stereo != 2))
                return -2;
            if (track.rate && (track.rate != track.header.samplerate || track.channels != track.header.stereo))
                return -3;
            track.rate = track.header.samplerate;
            track.channels = track.header.stereo;
            for (int i = 0; i < count; ++i) {
                track.output.push_back(track.left[i] / 32768.0f);
                const auto right = track.channels == 2 ? track.right[i] : track.left[i];
                track.output.push_back(right / 32768.0f);
            }
        }
    } catch (...) { return -4; }
}

SRB_EXPORT const float* srb_hip_track_result(void* p, std::size_t* frames, int* rate) {
    auto& track = *static_cast<HipTrack*>(p);
    *frames = track.output.size() / 2;
    *rate = track.rate;
    return track.output.data();
}

SRB_EXPORT std::size_t srb_mp3_tag_offset(const unsigned char* header, std::size_t size) {
    if (size != 10 || std::memcmp(header, "ID3", 3)) return 0;
    std::size_t offset = 0;
    for (std::size_t i = 6; i < 10; ++i) {
        if (header[i] & 128) return 0;
        offset = (offset << 7) | header[i];
    }
    return offset + 10 + (header[3] == 4 && (header[5] & 16) ? 10 : 0);
}
}

using SoundFileRead = std::int64_t (*)(void*, float*, std::int64_t);
using SoundFileSeek = std::int64_t (*)(void*, std::int64_t, int);
using SoundFileError = int (*)(void*);

struct TrackReader {
    void* file;
    SoundFileRead read;
    SoundFileSeek seek;
    SoundFileError error;
    std::size_t first, frames, channels, total;
    double scale;
    bool resample;
    std::int64_t next = -1;
    std::size_t cached_at = 0, cached_frames = 0;
    std::vector<float> cache;
    std::vector<float> input;

    std::int64_t read_stereo(float* out, std::size_t position, std::size_t count) {
        const auto absolute = static_cast<std::int64_t>(first + position);
        if (next != absolute) {
            next = seek(file, absolute, 0);
            if (next != absolute) return -1;
        }
        float* samples = out;
        if (channels != 2) {
            if (count > input.max_size() / channels) return -3;
            input.resize(count * channels);
            samples = input.data();
        }
        const auto got = read(file, samples, static_cast<std::int64_t>(count));
        if (got < 0 || got > static_cast<std::int64_t>(count) || error(file)) {
            next = -1;
            return -1;
        }
        next = absolute + got;
        if (channels != 2) {
            for (std::size_t i = 0; i < static_cast<std::size_t>(got); ++i) {
                out[2 * i] = samples[channels * i];
                out[2 * i + 1] = samples[channels * i + (channels > 1)];
            }
        }
        return got;
    }
};

extern "C" {
SRB_EXPORT void* srb_track_reader_create(void* file, SoundFileRead read, SoundFileSeek seek,
    SoundFileError error, std::size_t first, std::size_t frames, std::size_t channels,
    std::size_t total, int resample) {
    if (!file || !read || !seek || !error || !frames || !channels || !total ||
        first > INT64_MAX || frames > static_cast<std::size_t>(INT64_MAX) - first) return nullptr;
    const auto scale = double(frames - 1) / std::max<std::size_t>(1, total - 1);
    try { return new TrackReader{file, read, seek, error, first, frames, channels, total, scale, resample != 0}; }
    catch (...) { return nullptr; }
}

SRB_EXPORT void srb_track_reader_destroy(void* p) { delete static_cast<TrackReader*>(p); }

SRB_EXPORT std::int64_t srb_track_reader_read(void* p, float* dst, std::size_t pos, std::size_t count) {
    auto& track = *static_cast<TrackReader*>(p);
    if (!count || pos >= track.total) return 0;
    count = std::min(count, track.total - pos);
    try {
        if (!track.resample) return track.read_stereo(dst, pos, count);
        const auto last = track.frames - 1;
        const auto lo = std::min(static_cast<std::size_t>(pos * track.scale), last);
        const auto hi = std::min(static_cast<std::size_t>((pos + count - 1) * track.scale) + 1, last) + 1;
        if (lo < track.cached_at || hi > track.cached_at + track.cached_frames) {
            const auto reserve = std::min(track.frames - lo, std::max<std::size_t>(16384, hi - lo));
            if (reserve > track.cache.max_size() / 2) return -3;
            track.cache.resize(reserve * 2);
            const auto got = track.read_stereo(track.cache.data(), lo, reserve);
            track.cached_at = lo;
            track.cached_frames = got > 0 ? static_cast<std::size_t>(got) : 0;
            if (got < 0) return got;
            if (hi > lo + track.cached_frames) return -2;
        }
        srb_resample_track_window(dst, track.cache.data(), track.cached_frames, 2, count,
                                  track.scale, pos, track.cached_at, track.frames);
        return static_cast<std::int64_t>(count);
    } catch (...) {
        track.cached_frames = 0;
        return -3;
    }
}

using TrackCancelled = int (*)(void);

SRB_EXPORT std::int64_t srb_track_reader_scan(void* p, std::size_t window,
    float threshold, int reverse, TrackCancelled cancelled) {
    auto& track = *static_cast<TrackReader*>(p);
    if (!window) return -1;
    const auto windows = 1 + (track.frames - 1) / window;
    std::vector<float> block;
    auto cursor = reverse ? windows : 0;
    try {
        while (reverse ? cursor > 0 : cursor < windows) {
            if (cancelled && cancelled()) return -1;
            const auto lo = reverse ? cursor - std::min<std::size_t>(64, cursor) : cursor;
            const auto hi = reverse ? cursor : cursor + std::min<std::size_t>(64, windows - cursor);
            const auto start = lo * window;
            const auto end = hi == windows ? track.frames : hi * window;
            const auto count = end - start;
            if (count > block.max_size() / 2) return -3;
            block.resize(count * 2);
            const auto got = track.read_stereo(block.data(), start, count);
            if (got < 0) return got == -3 ? -3 : -2;
            if (!got) return -1;
            const auto hit = srb_audible_window(block.data(), static_cast<std::size_t>(got), 2,
                                                window, threshold, reverse);
            if (hit >= 0) return static_cast<std::int64_t>((lo + hit) * window);
            cursor = reverse ? lo : hi;
        }
    } catch (...) {
        return -3;
    }
    return -1;
}

}

extern "C" SRB_EXPORT void srb_scale_float(float* dst, const float* src, std::size_t samples, float gain) {
    for (std::size_t i = 0; i < samples; ++i)
        dst[i] = src[i] * gain;
}

extern "C" SRB_EXPORT double srb_vst_output(float* output, const float* audio, std::size_t count,
    float gain, int protect, double ceiling) {
    srb_scale_float(output, audio, count, gain);
    const double peak = srb_peak(output, count);
    if (protect && peak > ceiling)
        srb_scale_float(output, output, count, static_cast<float>(ceiling / peak));
    return peak;
}

extern "C" SRB_EXPORT void srb_gate_envelope(float* dst, const float* src, std::size_t frames, std::size_t channels, double start, double end) {
    if (!frames) return;
    const double step = (end-start)/static_cast<double>(std::max<std::size_t>(1,frames-1));
    for (std::size_t i=0; i<frames; ++i) {
        const float gain = static_cast<float>(frames>1 && i==frames-1 ? end : start+i*step);
        for (std::size_t ch=0; ch<channels; ++ch)
            dst[i*channels+ch] = src[i*channels+ch]*gain;
    }
}

extern "C" SRB_EXPORT void srb_stereo_delay(float* dst, const float* src, std::size_t frames, std::size_t channels, float* left, float* right, std::size_t capacity, std::size_t pos, std::size_t dl, std::size_t dr, float fb, float dry, float wet) {
    for (std::size_t i=0; i<frames; ++i) {
        const float l = left[(pos+capacity-dl)%capacity];
        const float r = right[(pos+capacity-dr)%capacity];
        const float a = src[i*channels], b = src[i*channels+1];
        left[pos] = a+l*fb;
        right[pos] = b+r*fb;
        dst[i*2] = a*dry+l*wet;
        dst[i*2+1] = b*dry+r*wet;
        if (++pos == capacity) pos=0;
    }
}

extern "C" SRB_EXPORT void srb_reverb_allpass(float* dst, const float* src, std::size_t n, float* buffer, std::size_t delay, std::size_t pos, float fb) {
    for (std::size_t i=0; i<n; ++i) {
        const float old = buffer[pos];
        const float next = src[i]+old*fb;
        dst[i] = old-next*fb;
        buffer[pos] = next;
        if (++pos == delay) pos=0;
    }
}

extern "C" SRB_EXPORT double srb_reverb_comb(float* dst, const float* src, std::size_t n, float* buffer, std::size_t delay, std::size_t pos, float fb, double damp, double state) {
    std::size_t done = 0;
    while (done < n) {
        const std::size_t chunk = std::min(delay, n-done);
        for (std::size_t j=0; j<chunk; ++j) {
            const float old = buffer[pos];
            state = (1.0-damp)*static_cast<double>(old)+damp*state;
            dst[done+j] = old;
            buffer[pos] = src[done+j]+static_cast<float>(state)*fb;
            if (++pos == delay) pos=0;
        }
        if (std::abs(state)<1e-15) state=0.0;
        done += chunk;
    }
    return state;
}

extern "C" SRB_EXPORT void srb_reverb_predelay(float* dst, const float* src, std::size_t n, float* buffer, std::size_t capacity, std::size_t pos, std::size_t delay) {
    for (std::size_t i=0; i<n; ++i) {
        buffer[pos] = (src[2*i]+src[2*i+1])*0.5f;
        dst[i] = buffer[(pos+capacity-delay)%capacity];
        if (++pos == capacity) pos=0;
    }
}
extern "C" SRB_EXPORT void srb_reverb_mix(float* dst, const float* src, const float* l, const float* r, std::size_t n, float w1, float w2, float dry, float wet) {
    for (std::size_t i=0; i<n; ++i) {
        const float wl = l[i]*w1+r[i]*w2;
        const float wr = r[i]*w1+l[i]*w2;
        dst[2*i] = src[2*i]*dry+wl*wet;
        dst[2*i+1] = src[2*i+1]*dry+wr*wet;
    }
}

extern "C" SRB_EXPORT double srb_gate_rms(const float* src, std::size_t n) {
    float sum = 0.0f;
    for (std::size_t i=0; i<n; ++i) sum += src[i]*src[i];
    return n ? std::sqrt(static_cast<double>(sum)/n+1e-12) : 0.0;
}

extern "C" SRB_EXPORT int srb_noise_gate(
    float* dst, const float* src, std::size_t frames, double sample_rate,
    double threshold_db, double attack_ms, double hold_ms, double release_ms,
    double reduction_db, double* gain, double* hold_samples) {
    const double rms_db = 20.0 * std::log10(srb_gate_rms(src, frames * 2) + 1e-12);
    const double rate = std::max(1.0, sample_rate);
    double target = 1.0;
    if (rms_db >= threshold_db) {
        *hold_samples = std::trunc(std::max(0.0, hold_ms) / 1000.0 * rate);
    } else if (*hold_samples > 0) {
        *hold_samples = std::max(0.0, *hold_samples - frames);
    } else {
        target = reduction_db <= -79.5 ? 0.0 : std::pow(10.0, reduction_db / 20.0);
    }

    const double start = *gain;
    const double tau = (target > start ? attack_ms : release_ms) / 1000.0;
    const double alpha = 1.0 - std::exp(-(frames / rate) / std::max(tau, 0.001));
    *gain += (target - start) * alpha;

    if (start == *gain) {
        if (*gain == 1.0) return 0;
        if (*gain == 0.0) {
            std::memset(dst, 0, frames * 2 * sizeof(float));
        } else {
            srb_scale_float(dst, src, frames * 2, static_cast<float>(*gain));
        }
    } else {
        srb_gate_envelope(dst, src, frames, 2, start, *gain);
    }
    return 1;
}

extern "C" SRB_EXPORT int srb_receiver_state(
    std::size_t* silent_frames, double* gain, std::size_t frames, int enabled,
    int missing, double peak, double threshold, double silence_limit, double fade_frames) {
    if (!enabled || (!missing && peak >= threshold)) {
        *silent_frames = 0;
    } else {
        *silent_frames += frames;
    }
    if (missing) {
        const double step = fade_frames > 0 ? -1.0 / std::max(1.0, fade_frames) : 0.0;
        *gain = fade_frames > 0
            ? static_cast<float>(std::clamp(*gain + step * frames, 0.0, 1.0))
            : 0.0;
    }
    return enabled && (missing || !(peak >= threshold)) && *silent_frames >= silence_limit;
}

extern "C" SRB_EXPORT int srb_relay_silence(const float* audio, std::size_t frames,
    double threshold, double limit, int silent, std::size_t* quiet) {
    const auto power = srb_max_channel_power(audio, frames, 2);
    if (!silent) {
        *quiet = power < threshold ? *quiet + frames : 0;
        return *quiet >= limit;
    }
    if (power >= threshold) {
        *quiet = 0;
        return 0;
    }
    return 1;
}

// 0: muted/silent, 1: clocked playback, 2: waiting for connection tone.
extern "C" SRB_EXPORT double srb_relay_clock(double tick, double now, std::size_t frames, int mode) {
    if (mode == 0) tick = std::max(tick, now - 0.1);
    tick += static_cast<double>(frames) / 44100.0;
    return mode == 1 && tick < now - 0.2 ? now : tick;
}

struct RelayPacer {
    using Clock = std::chrono::steady_clock;
    using Seconds = std::chrono::duration<double>;
    double tick = 0;
    bool stopped = false;
    std::mutex mutex;
    std::condition_variable changed;

    static double now() { return Seconds(Clock::now().time_since_epoch()).count(); }
};

extern "C" {
SRB_EXPORT void* srb_relay_pacer_create() {
    try { return new RelayPacer; } catch (...) { return nullptr; }
}

SRB_EXPORT void srb_relay_pacer_destroy(void* p) { delete static_cast<RelayPacer*>(p); }

SRB_EXPORT void srb_relay_pacer_reset(void* p) {
    auto& pacer = *static_cast<RelayPacer*>(p);
    const std::lock_guard<std::mutex> lock(pacer.mutex);
    pacer.tick = RelayPacer::now();
}

SRB_EXPORT void srb_relay_pacer_stop(void* p) {
    auto& pacer = *static_cast<RelayPacer*>(p);
    const std::lock_guard<std::mutex> lock(pacer.mutex);
    pacer.stopped = true;
    pacer.changed.notify_one();
}

SRB_EXPORT void srb_relay_pacer_wait(void* p, std::size_t frames, int mode) {
    auto& pacer = *static_cast<RelayPacer*>(p);
    std::unique_lock<std::mutex> lock(pacer.mutex);
    const double now = RelayPacer::now();
    if (pacer.stopped) return;
    pacer.tick = srb_relay_clock(pacer.tick, now, frames, mode);
    pacer.changed.wait_until(lock,
        std::chrono::time_point<RelayPacer::Clock, RelayPacer::Seconds>(RelayPacer::Seconds(pacer.tick)),
        [&pacer] { return pacer.stopped; });
}
}

extern "C" SRB_EXPORT int srb_remote_jitter_plan(std::size_t available, std::size_t target,
    std::size_t block, int primed, std::size_t* count) {
    if (!primed && available < target) return 0;
    const auto delta = static_cast<double>(available) - static_cast<double>(target);
    const auto correction = static_cast<int>(std::clamp(delta * 0.008, -12.0, 12.0));
    *count = correction < 0 ? block - static_cast<std::size_t>(-correction) : block + correction;
    return available < *count ? -1 : 1;
}

extern "C" SRB_EXPORT double srb_duck_ramp(double current, double target, double down, double up, double frames, double rate, double floor, double* start) {
    const double duration = target < current ? down : up;
    if (duration <= 0 || current == target) {
        *start = target;
        return target;
    }
    *start = current;
    const double step = frames*1000.0*std::max(1e-6,1.0-std::min(floor,std::min(current,target)))/(rate*duration);
    return target < current ? std::max(target,current-step) : std::min(target,current+step);
}

struct DuckState {
    double manual_gain, auto_gain, voice_until;
};

extern "C" SRB_EXPORT int srb_duck_control(float* envelope, std::size_t frames, double rate,
    DuckState* state, double now, int voice_enabled, int voice, double hold_ms,
    double manual_floor, int manual_active, double manual_down, double manual_up,
    double auto_floor, double auto_down, double auto_up) {
    if (!voice_enabled) state->voice_until = 0;
    else if (voice) state->voice_until = now + hold_ms / 1000.0;
    const bool auto_active = voice_enabled && (voice || now < state->voice_until);
    double manual_start, auto_start;
    state->manual_gain = srb_duck_ramp(state->manual_gain, manual_active ? manual_floor : 1.0,
                                      manual_down, manual_up, frames, rate, manual_floor, &manual_start);
    state->auto_gain = srb_duck_ramp(state->auto_gain, auto_active ? auto_floor : 1.0,
                                    auto_down, auto_up, frames, rate, auto_floor, &auto_start);
    if (manual_start == state->manual_gain && auto_start == state->auto_gain) return 0;
    srb_duck_envelope(envelope, frames, manual_start, state->manual_gain, auto_start, state->auto_gain);
    return 1;
}

extern "C" SRB_EXPORT void srb_relay_fade(float* audio, std::size_t frames, double remaining, double total) {
    for (std::size_t i=0; i<frames; ++i) {
        const float gain = static_cast<float>(std::clamp((remaining-double(i+1))/total,0.0,1.0));
        audio[2*i] *= gain;
        audio[2*i+1] *= gain;
    }
}

extern "C" SRB_EXPORT std::size_t srb_tone_loudest_channel(const double* src, std::size_t frames, std::size_t channels) {
    std::size_t best = 0;
    double best_power = -1.0;
    for (std::size_t c=0; c<channels; ++c) {
        double power = 0.0;
        for (std::size_t i=0; i<frames; ++i) {
            const double x = src[i*channels+c];
            power += x*x;
        }
        if (std::isnan(power)) return c;
        if (power > best_power) { best_power = power; best = c; }
    }
    return best;
}

extern "C" SRB_EXPORT double srb_tone_energy(const double* src, std::size_t n) {
    double sum = 0.0;
    for (std::size_t i=0; i<n; ++i) sum += src[i]*src[i];
    return sum;
}

extern "C" SRB_EXPORT double srb_tone_prepare(const double* src, const double* window, double* dst, std::size_t n) {
    if (!n) return 0.0;
    double mean = 0.0;
    for (std::size_t i=0; i<n; ++i) mean += src[i];
    mean /= double(n);
    double energy = 0.0;
    for (std::size_t i=0; i<n; ++i) {
        const double x = src[i]-mean;
        dst[i] = x*window[i];
        energy += x*x;
    }
    return energy/double(n);
}

extern "C" SRB_EXPORT void srb_player_fade(float* audio, std::size_t frames, double pos, double total, double fade_in, double fade_out, int curve) {
    for (std::size_t i=0; i<frames; ++i) {
        const double index = pos+double(i);
        double gain = 1.0;
        if (fade_in > 0) gain = std::min(gain, index/fade_in);
        if (fade_out > 0) gain = std::min(gain, (total-1-index)/fade_out);
        float g = static_cast<float>(gain);
        g = std::clamp(g, 0.0f, 1.0f);
        switch (curve) {
            case 1: g = std::sin(g*1.5707963267948966f); break;
            case 2: g = std::log10(1.0f+9.0f*g); break;
            case 3: g = g*g; break;
            case 4: g = g*g*(3.0f-2.0f*g); break;
        }
        audio[2*i] *= g;
        audio[2*i+1] *= g;
    }
}

struct DeckTimeline {
    using Clock = std::chrono::steady_clock;
    using Seconds = std::chrono::duration<double>;
    double rate, reserve;
    std::size_t total, position = 0;
    bool paced, cancelled = false, transition_sent = false;
    std::chrono::time_point<Clock, Seconds> deadline;
    std::mutex mutex;
    std::condition_variable changed;

    DeckTimeline(double rate, std::size_t total, bool paced, double reserve)
        : rate(rate), reserve(reserve), total(total), paced(paced),
          deadline(std::chrono::time_point_cast<Seconds>(Clock::now()) - Seconds(reserve)) {}

    bool wait(std::unique_lock<std::mutex>& lock, Seconds extra = Seconds::zero()) {
        return changed.wait_until(lock, deadline + extra, [this] { return cancelled; });
    }
};

extern "C" {
SRB_EXPORT void* srb_deck_timeline_create(double rate, std::size_t total, int paced, double reserve) {
    if (!std::isfinite(rate) || rate <= 0 || !std::isfinite(reserve) || reserve < 0) return nullptr;
    try { return new DeckTimeline(rate, total, paced != 0, reserve); }
    catch (...) { return nullptr; }
}

SRB_EXPORT void srb_deck_timeline_destroy(void* p) { delete static_cast<DeckTimeline*>(p); }

SRB_EXPORT void srb_deck_timeline_stop(void* p) {
    auto& deck = *static_cast<DeckTimeline*>(p);
    const std::lock_guard<std::mutex> lock(deck.mutex);
    deck.cancelled = true;
    deck.changed.notify_one();
}

// -1 indicates cancellation, 1 indicates that the overlay should start.
SRB_EXPORT int srb_deck_timeline_advance(void* p, std::size_t frames, double overlap,
    int can_signal, std::size_t* position) {
    auto& deck = *static_cast<DeckTimeline*>(p);
    std::unique_lock<std::mutex> lock(deck.mutex);
    if (deck.cancelled) return -1;
    if (deck.paced) {
        deck.deadline += DeckTimeline::Seconds(frames / deck.rate);
        if (deck.wait(lock)) return -1;
    }
    deck.position += frames;
    *position = deck.position;
    overlap = std::min(std::max(0.0, overlap), deck.total / deck.rate / 2.0);
    const double remaining = static_cast<double>(deck.total) - static_cast<double>(deck.position);
    if (!can_signal || deck.transition_sent || overlap <= 0 ||
        remaining > (overlap + deck.reserve) * deck.rate) return 0;
    deck.transition_sent = true;
    return 1;
}

SRB_EXPORT int srb_deck_timeline_finish(void* p) {
    auto& deck = *static_cast<DeckTimeline*>(p);
    std::unique_lock<std::mutex> lock(deck.mutex);
    if (deck.cancelled) return 0;
    return !deck.reserve || !deck.wait(lock, DeckTimeline::Seconds(deck.reserve));
}
}

extern "C" SRB_EXPORT double srb_deck_audio(
    float* dst, const float* src, std::size_t frames, double duck, double target,
    double volume, double pos, double total, double fade_in, double fade_out, int curve) {
    duck += (target - duck) * 0.15;
    srb_scale_float(dst, src, frames * 2, static_cast<float>(duck * volume));
    if ((fade_in > 0 && pos < fade_in) || (fade_out > 0 && pos + frames >= total - fade_out)) {
        srb_player_fade(dst, frames, pos, total, fade_in, fade_out, curve);
    }
    return duck;
}


extern "C" SRB_EXPORT void srb_virtual_tone(float* out, std::size_t count, std::size_t pos,
    std::size_t tone, std::size_t pause, const double* freqs, std::size_t segments,
    std::size_t channels_per_tone, double rate, double volume, std::size_t ramp) {
    for (std::size_t i=0; i<count; ++i) {
        double value = 0.0;
        if (segments && tone+pause) {
            const auto segment = (pos+i)/(tone+pause);
            const auto offset = (pos+i)%(tone+pause);
            if (segment<segments && offset<tone) {
                for (std::size_t j=0; j<channels_per_tone; ++j)
                    value += std::sin(6.2831853071795864769*freqs[segment*channels_per_tone+j]*(double(offset)/rate));
                value /= double(channels_per_tone);
                if (ramp) value *= std::min(1.0, double(std::min(offset,tone-1-offset))/double(ramp));
                value *= volume/100.0;
            }
        }
        out[2*i]=out[2*i+1]=static_cast<float>(value);
    }
}

extern "C" SRB_EXPORT void srb_one_pole_lowpass(float* out, const float* in,
    std::size_t frames, std::size_t channels, double alpha, double* state) {
    const double beta = 1.0-alpha;
    for (std::size_t i=0; i<frames; ++i) {
        for (std::size_t ch=0; ch<channels; ++ch) {
            const auto index=i*channels+ch;
            state[ch]=alpha*double(in[index])+beta*state[ch];
            out[index]=static_cast<float>(state[ch]);
        }
    }
}

extern "C" SRB_EXPORT void srb_modulated_delay_ring(float* dst, const float* src,
    float* ring, std::size_t history, std::size_t frames, std::size_t* cursor,
    double sr, double phase, double rate, double depth, double delay, double width, double mix) {
    constexpr double pi = 3.14159265358979323846;
    auto w = *cursor;
    for (std::size_t i=0; i<frames; ++i) {
        const double p = phase+i*(2*pi*rate/sr);
        for (std::size_t ch=0; ch<2; ++ch) {
            const double d=std::clamp((delay+depth*std::sin(p+ch*pi*width/100.0))*sr/1000.0,1.0,double(history-2));
            const double read=double(history+i)-d;
            const auto low=static_cast<std::size_t>(std::floor(read));
            const double frac=read-low;
            const auto back=history+i-low;
            const auto a=(w+history-back)%history;
            const auto b=(a+1)%history;
            const float wet=static_cast<float>(ring[2*a+ch]*(1-frac)+ring[2*b+ch]*frac);
            dst[2*i+ch]=src[2*i+ch]*static_cast<float>(1-mix)+wet*static_cast<float>(mix);
        }
        ring[2*w]=src[2*i];
        ring[2*w+1]=src[2*i+1];
        w=(w+1)%history;
    }
    *cursor=w;
}

extern "C" SRB_EXPORT double srb_reverb_comb_accumulate(float* acc, const float* src,
    std::size_t n, float* buffer, std::size_t delay, std::size_t pos,
    float fb, double damp, double state) {
    std::size_t done=0;
    while (done<n) {
        const auto chunk=std::min(delay,n-done);
        for (std::size_t j=0; j<chunk; ++j) {
            const float old=buffer[pos];
            state=(1.0-damp)*static_cast<double>(old)+damp*state;
            acc[done+j]+=old;
            buffer[pos]=src[done+j]+static_cast<float>(state)*fb;
            if (++pos==delay) pos=0;
        }
        if (std::abs(state)<1e-15) state=0.0;
        done+=chunk;
    }
    return state;
}

struct ReverbFilterState {
    float* buffer;
    std::size_t delay;
    std::size_t position;
    double history;
    float feedback;

    void advance(std::size_t frames) { position = (position + frames) % delay; }

    void allpass(float* dst, const float* src, std::size_t frames) {
        srb_reverb_allpass(dst, src, frames, buffer, delay, position, feedback);
        advance(frames);
    }

    void accumulate(float* dst, const float* src, std::size_t frames, float fb, double damp) {
        history = srb_reverb_comb_accumulate(dst, src, frames, buffer, delay, position,
                                            fb, damp, history);
        advance(frames);
    }
};

extern "C" SRB_EXPORT void srb_reverb_process(
    float* dst, const float* src, std::size_t frames,
    float* predelay, std::size_t capacity, std::size_t position, std::size_t delay,
    ReverbFilterState* input_diffusers, ReverbFilterState* combs, ReverbFilterState* output_diffusers,
    float* diff0, float* diff1, float* left, float* right,
    float feedback, double damping, float normalization, float w1, float w2, float dry, float wet) {
    srb_reverb_predelay(left, src, frames, predelay, capacity, position, delay);
    input_diffusers[0].allpass(diff0, left, frames);
    input_diffusers[1].allpass(diff1, diff0, frames);
    input_diffusers[2].allpass(diff0, diff1, frames);
    input_diffusers[3].allpass(diff1, diff0, frames);

    float* accumulators[] = {left, right};
    for (std::size_t channel = 0; channel < 2; ++channel) {
        float* acc = accumulators[channel];
        std::fill_n(acc, frames, 0.0f);
        for (std::size_t i = 0; i < 8; ++i) {
            combs[channel * 8 + i].accumulate(acc, diff1, frames, feedback, damping);
        }
        srb_scale_float(acc, acc, frames, normalization);
        output_diffusers[channel * 2].allpass(diff0, acc, frames);
        output_diffusers[channel * 2 + 1].allpass(acc, diff0, frames);
    }
    srb_reverb_mix(dst, src, left, right, frames, w1, w2, dry, wet);
}

extern "C" SRB_EXPORT void srb_input_stereo_gain(float* dst, const float* src,
    std::size_t frames, std::size_t channels, float gain) {
    for (std::size_t i=0; i<frames; ++i) {
        dst[2*i]=src[i*channels]*gain;
        dst[2*i+1]=src[i*channels+(channels>1 ? 1 : 0)]*gain;
    }
}

extern "C" SRB_EXPORT void srb_stereo_to_mono(float* dst, const float* src, std::size_t frames) {
    for (std::size_t i=0; i<frames; ++i)
        dst[i]=(src[2*i]+src[2*i+1])*0.5f;
}

// Preallocated capture slots keep normal audio callbacks allocation-free.
// Grow a slot only when the driver supplies an unusually large block.
struct CaptureSlot {
    std::vector<float> data;
    std::size_t frames=0;
};
struct CaptureQueue {
    static constexpr std::size_t initial_block_frames=8192;
    std::size_t channels, capacity, head=0, count=0, offset=0;
    std::vector<CaptureSlot> slots;
    std::mutex mutex;
    std::condition_variable ready;
    bool interrupted = false;

    std::size_t head_frames() const { return count ? slots[head].frames - offset : 0; }
    std::size_t read(float* dst, std::size_t frames, std::size_t output_channels);

    CaptureQueue(std::size_t c, std::size_t n): channels(c), capacity(n), slots(n) {
        for (auto& slot: slots) slot.data.resize(initial_block_frames*c);
    }
};
extern "C" {
SRB_EXPORT void* srb_capture_create(std::size_t channels, std::size_t capacity) {
    if ((channels!=1 && channels!=2) || !capacity) return nullptr;
    try { return new CaptureQueue(channels,capacity); } catch (...) { return nullptr; }
}
SRB_EXPORT void srb_capture_destroy(void* p) { delete static_cast<CaptureQueue*>(p); }
SRB_EXPORT void srb_capture_clear(void* p) {
    auto& q=*static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    q.head=0; q.count=0; q.offset=0;
    for (auto& slot:q.slots) slot.frames=0;
}
SRB_EXPORT std::size_t srb_capture_chunks(void* p) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    return q.count;
}
SRB_EXPORT std::size_t srb_capture_head(void* p) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    return q.head_frames();
}
SRB_EXPORT int srb_capture_append(void* p, const float* src, std::size_t frames) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    if (!frames) return 1;
    if (!src || frames > static_cast<std::size_t>(-1) / (q.channels * sizeof(float))) return 0;
    const auto tail = (q.head + q.count) % q.capacity;
    auto& slot = q.slots[tail];
    const auto samples = frames * q.channels;
    try {
        if (samples > slot.data.size()) slot.data.resize(samples);
    } catch (...) {
        return 0;
    }
    if (q.count == q.capacity) {
        q.head = (q.head + 1) % q.capacity;
        --q.count;
        q.offset = 0;
    }
    std::memcpy(slot.data.data(), src, samples * sizeof(float));
    slot.frames=frames;
    ++q.count;
    q.ready.notify_one();
    return 1;
}

SRB_EXPORT std::size_t srb_capture_read(void* p, float* dst, std::size_t frames) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    return q.read(dst, frames, q.channels);
}

SRB_EXPORT std::size_t srb_capture_read_block(void* p, float* dst, std::size_t capacity) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    const auto frames = q.head_frames();
    // Return the size without consuming the block if the worker must grow its scratch.
    return frames <= capacity ? q.read(dst, frames, q.channels) : frames;
}

SRB_EXPORT void srb_capture_wait(void* p) {
    auto& q = *static_cast<CaptureQueue*>(p);
    std::unique_lock<std::mutex> lock(q.mutex);
    q.ready.wait_for(lock, std::chrono::milliseconds(50), [&q] {
        return q.count != 0 || q.interrupted;
    });
}

SRB_EXPORT void srb_capture_interrupt(void* p) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    q.interrupted = true;
    q.ready.notify_one();
}

SRB_EXPORT int srb_portaudio_input_callback(const void* input, void*, unsigned long frames,
    const PaStreamCallbackTimeInfo*, unsigned long, void* p) {
    if (input) srb_capture_append(p, static_cast<const float*>(input), frames);
    return 0; // paContinue
}

static int render_input_monitor(void* output, unsigned long frames, void* p,
                                std::size_t channels) {
    auto& q = *static_cast<CaptureQueue*>(p);
    const std::lock_guard<std::mutex> lock(q.mutex);
    auto* dst = static_cast<float*>(output);
    const auto copied = q.read(dst, frames, channels);
    if (copied < frames) {
        std::memset(dst + copied * channels, 0, (frames - copied) * channels * sizeof(float));
    }
    return 0; // paContinue
}

SRB_EXPORT int srb_portaudio_monitor_mono(const void*, void* output, unsigned long frames,
    const PaStreamCallbackTimeInfo*, unsigned long, void* p) {
    return render_input_monitor(output, frames, p, 1);
}

SRB_EXPORT int srb_portaudio_monitor_stereo(const void*, void* output, unsigned long frames,
    const PaStreamCallbackTimeInfo*, unsigned long, void* p) {
    return render_input_monitor(output, frames, p, 2);
}

}

std::size_t CaptureQueue::read(float* dst, std::size_t frames, std::size_t output_channels) {
    std::size_t done = 0;
    while (done < frames && count) {
        auto& slot = slots[head];
        const auto n = std::min(frames - done, slot.frames - offset);
        const float* src = slot.data.data() + offset * channels;
        if (output_channels == channels) {
            std::memcpy(dst + done * channels, src, n * channels * sizeof(float));
        } else {
            srb_stereo_to_mono(dst + done, src, n);
        }
        done += n;
        offset += n;
        if (offset == slot.frames) {
            slot.frames = 0;
            head = (head + 1) % capacity;
            --count;
            offset = 0;
        }
    }
    return done;
}


extern "C" SRB_EXPORT int srb_loudest_stereo_channel(const float* src, std::size_t frames) {
    float left = 0.0f, right = 0.0f;
    for (std::size_t i = 0; i < frames; ++i) {
        left += src[2*i] * src[2*i];
        right += src[2*i+1] * src[2*i+1];
    }
    return right > left ? 1 : 0;
}


extern "C" SRB_EXPORT int srb_dtmf_key(const double* p, double energy, double threshold, double total) {
    int lo = 0, hi = 4;
    for (int i = 1; i < 4; ++i) if (p[i] > p[lo]) lo = i;
    for (int i = 5; i < 8; ++i) if (p[i] > p[hi]) hi = i;
    const double a = p[lo], b = p[hi];
    if (!(energy >= threshold && a > 0 && b > 0 && a/b > .16 && a/b < 6.3 && a+b > .18*total)) return -1;
    for (int i = 0; i < 4; ++i) if (i != lo && !(a > 4*p[i])) return -1;
    for (int i = 4; i < 8; ++i) if (i != hi && !(b > 4*p[i])) return -1;
    return lo*4 + hi-4;
}


extern "C" SRB_EXPORT int srb_mf_pair_valid(double a, double b, double total, double floor) {
    return total > floor && a > .08*total && b > .08*total && a+b > .25*total;
}


extern "C" SRB_EXPORT int srb_low_mf_key(const double* p, std::size_t n, double energy, double threshold, double total) {
    if (!n || !(total > 0 && energy >= threshold)) return -1;
    std::size_t best = 0;
    for (std::size_t i = 1; i < n; ++i) if (p[i] > p[best]) best = i;
    return p[best] > .18*total ? static_cast<int>(best) : -1;
}


extern "C" SRB_EXPORT int srb_dtmf_debounce(int key, int required, int max_gap, int* state) {
    if (key == state[0]) { if (state[1] < required) ++state[1]; }
    else { state[0] = key; state[1] = 1; }
    if (state[3] <= max_gap) ++state[3];
    int result = state[3] > max_gap ? 1 : 0;
    if (state[1] >= (key >= 0 ? required : 1) && key != state[2]) {
        state[2] = key;
        if (key >= 0) { state[3] = 0; result |= 2; }
    }
    return result;
}


extern "C" SRB_EXPORT int srb_low_mf_step(double key, const double* freqs, std::size_t n, double dt, double gap, double duration, double minimum, double* state) {
    if (key != state[4]) { state[1]=0; state[3]=0; state[4]=key; }
    if (state[0]) { state[2]+=dt; if (state[2]>gap+duration) state[0]=0; }
    if (key==freqs[static_cast<std::size_t>(state[0])] && !state[3]) {
        state[1]+=dt;
        if (state[1]+1e-9>=minimum) {
            state[3]=1; state[0]+=1; state[2]=0;
            if (state[0]==n) { state[0]=0; return 1; }
        }
    }
    return 0;
}


extern "C" SRB_EXPORT std::size_t srb_dtmf_prefix_step(const int* target, const std::size_t* prefix, std::size_t n, std::size_t pos, int key) {
    if (!n) return 0;
    if (pos >= n) pos = 0;
    while (pos && target[pos] != key) pos = prefix[pos-1];
    if (target[pos] == key) ++pos;
    return pos;
}


extern "C" SRB_EXPORT int srb_local_dtmf_key(const double* p, double energy, double threshold, double total) {
    if (!(total > 0 && energy >= threshold)) return -1;
    int lo=0, hi=4;
    for (int i=1;i<4;++i) if(p[i]>p[lo]) lo=i;
    for (int i=5;i<8;++i) if(p[i]>p[hi]) hi=i;
    if (!(p[lo]>.05*total && p[hi]>.05*total)) return -1;
    for (int i=0;i<4;++i) if(i!=lo && !(p[lo]>3*p[i])) return -1;
    for (int i=4;i<8;++i) if(i!=hi && !(p[hi]>3*p[i])) return -1;
    return lo*4+hi-4;
}


extern "C" SRB_EXPORT int srb_local_dtmf_step(int key, double now, double gap, double required, double* state) {
    int flags = now-state[3]>gap ? 1 : 0;
    if (key==state[0]) state[1]+=1;
    else { state[0]=key; state[1]=1; }
    if (state[1]>=(key>=0?required:1) && key!=state[2]) {
        state[2]=key;
        if (key>=0) { state[3]=now; flags|=2; }
    }
    return flags;
}


extern "C" SRB_EXPORT int srb_dtmf_rule_match(const int* history, std::size_t n, const int* codes, const std::size_t* offsets, std::size_t count) {
    for (std::size_t i=0;i<count;++i) {
        const std::size_t len=offsets[i+1]-offsets[i];
        if (len>n) continue;
        bool match=true;
        for (std::size_t j=0;j<len;++j) if(history[n-len+j]!=codes[offsets[i]+j]) {match=false;break;}
        if(match) return static_cast<int>(i);
    }
    return -1;
}


extern "C" SRB_EXPORT void srb_remote_fade(float* dst, const float* last, std::size_t n, int entering) {
    for (std::size_t i=0;i<n;++i) {
        const double t=n>1?double(i)/double(n-1):0.0;
        const float gain=static_cast<float>(entering?t:1.0-t);
        for (std::size_t ch=0;ch<2;++ch) {
            const std::size_t j=2*i+ch;
            dst[j]=(entering?dst[j]:last[ch])*gain;
        }
    }
}


extern "C" SRB_EXPORT void srb_generate_dtmf(float* out, std::size_t n, double duration, double f1, double f2, std::size_t fade) {
    constexpr double tau=6.283185307179586476925286766559;
    if (!n) return;
    const double step=duration/double(n);
    for (std::size_t i=0;i<n;++i) {
        double gain=1.0;
        if (fade && fade<=n && fade<n-fade) {
            if (i<fade) gain=fade>1?double(i)/double(fade-1):0.0;
            else if (i>=n-fade) gain=fade>1?1.0-double(i-(n-fade))/double(fade-1):1.0;
        }
        const double time=i*step;
        out[i]=static_cast<float>((.5*std::sin(tau*f1*time)+.5*std::sin(tau*f2*time))*gain);
    }
}


extern "C" SRB_EXPORT void srb_dtmf_sequence(float* dst, const double* tones,
    std::size_t count, std::size_t frames, std::size_t gap, double duration, std::size_t fade) {
    for (std::size_t i = 0; i < count; ++i) {
        srb_generate_dtmf(dst, frames, duration, tones[2 * i], tones[2 * i + 1], fade);
        dst += frames;
        if (i + 1 != count) {
            std::fill_n(dst, gap, 0.0f);
            dst += gap;
        }
    }
}

extern "C" SRB_EXPORT void srb_generate_mf(float* out, std::size_t n, double rate, double f1, double f2) {
    constexpr double tau=6.283185307179586476925286766559;
    for (std::size_t i=0;i<n;++i) {
        const double time=double(i)/rate;
        out[i]=static_cast<float>(.35*(std::sin(tau*f1*time)+std::sin(tau*f2*time)));
    }
}


extern "C" SRB_EXPORT void srb_tone_buffer_compact(void* data, std::size_t start, std::size_t used, std::size_t itemsize) {
    if (!used || !start) return;
    auto* bytes=static_cast<unsigned char*>(data);
    std::memmove(bytes,bytes+start*itemsize,used*itemsize);
}


extern "C" SRB_EXPORT void srb_tone_buffer_append(void* dst, const void* src, std::size_t count, std::size_t itemsize) {
    if(count) std::memmove(dst,src,count*itemsize);
}


extern "C" SRB_EXPORT void srb_opus_headroom(float* dst, const float* src, std::size_t n) {
    float peak=0.0f;
    for(std::size_t i=0;i<n;++i) {
        const float v=std::isfinite(src[i])?src[i]*0.794328f:0.0f;
        dst[i]=v;
        peak=std::max(peak,std::abs(v));
    }
    if(double(peak)>0.95) {
        const float gain=static_cast<float>(0.95/double(peak));
        for(std::size_t i=0;i<n;++i) dst[i]*=gain;
    }
}

using OpusCreate = void* (*)(std::int32_t, int, int, int*);
using OpusDestroy = void (*)(void*);
using OpusControl = int (*)(void*, int, ...);
using OpusEncode = std::int32_t (*)(void*, const float*, int, unsigned char*, std::int32_t);

struct RemoteOpusEncoder {
    void* context;
    OpusDestroy destroy;
    OpusEncode encode;
    int channels;
    float prepared[960 * 2];
    ~RemoteOpusEncoder() { destroy(context); }
};

extern "C" {
SRB_EXPORT void* srb_remote_opus_create(OpusCreate create, OpusDestroy destroy, OpusControl control,
    OpusEncode encode, int channels, int bitrate) {
    constexpr int application_audio = 2049;
    constexpr int set_bitrate = 4002;
    constexpr int set_vbr = 4006;
    constexpr int set_complexity = 4010;
    constexpr int set_vbr_constraint = 4020;
    if (channels != 1 && channels != 2) return nullptr;
    int error = 0;
    auto* context = create(48000, channels, application_audio, &error);
    if (!context) return nullptr;
    if (error || control(context, set_bitrate, bitrate) || control(context, set_vbr, 1)
        || control(context, set_complexity, 10) || control(context, set_vbr_constraint, 0)) {
        destroy(context);
        return nullptr;
    }
    try { return new RemoteOpusEncoder{context, destroy, encode, channels, {}}; }
    catch (...) { destroy(context); return nullptr; }
}

SRB_EXPORT void srb_remote_opus_destroy(void* p) { delete static_cast<RemoteOpusEncoder*>(p); }

SRB_EXPORT int srb_remote_opus_encode(void* p, const float* stereo, unsigned char* dst, int capacity) {
    auto& codec = *static_cast<RemoteOpusEncoder*>(p);
    srb_opus_headroom(codec.prepared, stereo, 960 * codec.channels);
    return codec.encode(codec.context, codec.prepared, 960, dst, capacity);
}

using OpusDecode = int (*)(void*, const unsigned char*, std::int32_t, float*, int, int);
using OpusDecoderCreate = void* (*)(std::int32_t, int, int*);

struct RemoteOpusDecoder {
    void* context;
    OpusDestroy destroy;
    OpusDecode decode;
    ~RemoteOpusDecoder() { destroy(context); }
};

SRB_EXPORT void* srb_remote_opus_decoder_create(OpusDecoderCreate create, OpusDestroy destroy,
                                               OpusDecode decode, int channels) {
    if (channels != 2) return nullptr;
    int error = 0;
    auto* context = create(48000, channels, &error);
    if (!context) return nullptr;
    if (error) {
        destroy(context);
        return nullptr;
    }
    try { return new RemoteOpusDecoder{context, destroy, decode}; }
    catch (...) { destroy(context); return nullptr; }
}

SRB_EXPORT void srb_remote_opus_decoder_destroy(void* p) { delete static_cast<RemoteOpusDecoder*>(p); }

SRB_EXPORT int srb_remote_opus_decode(void* p, const unsigned char* packet, int size,
                                    float* output, int capacity) {
    auto& codec = *static_cast<RemoteOpusDecoder*>(p);
    return codec.decode(codec.context, packet, size, output, capacity, 0);
}

}



extern "C" SRB_EXPORT void srb_interleave_planar(float* dst, const float* src, std::size_t frames, int channels) {
    if(channels==1) { if(frames) std::memcpy(dst,src,frames*sizeof(float)); return; }
    for(std::size_t i=0;i<frames;++i) {
        dst[2*i]=src[i]; dst[2*i+1]=src[frames+i];
    }
}


extern "C" SRB_EXPORT void srb_scale_envelope(float* dst,const float* src,const float* gain,std::size_t frames) {
    for(std::size_t i=0;i<frames;++i) {
        dst[2*i]=src[2*i]*gain[i]; dst[2*i+1]=src[2*i+1]*gain[i];
    }
}


extern "C" SRB_EXPORT void srb_sanitize_clip(float* data,std::size_t n) {
    for(std::size_t i=0;i<n;++i) {
        const float v=data[i];
        data[i]=std::isnan(v)?0.0f:std::clamp(v,-1.0f,1.0f);
    }
}


extern "C" SRB_EXPORT void srb_programme_gain(float* out,const float* duck,std::size_t n,float pad,float previous,float toks) {
    for(std::size_t i=0;i<n;++i) {
        float g=pad*duck[i];
        g*=previous;
        g*=toks;
        out[i]=g;
    }
}

extern "C" SRB_EXPORT double srb_tone_energy_f32(const float* src, std::size_t count) {
    double energy = 0.0;
    for (std::size_t i = 0; i < count; ++i) {
        const float square = src[i] * src[i];
        energy += square;
    }
    return energy;
}

extern "C" SRB_EXPORT std::size_t srb_tone_loudest_channel_f32(const float* src, std::size_t frames, std::size_t channels) {
    std::size_t best = 0;
    double best_power = -1.0;
    for (std::size_t c = 0; c < channels; ++c) {
        double power = 0.0;
        for (std::size_t i = 0; i < frames; ++i) {
            const float x = src[i * channels + c];
            power += x * x;
        }
        if (std::isnan(power)) return c;
        if (power > best_power) { best_power = power; best = c; }
    }
    return best;
}

extern "C" SRB_EXPORT double srb_tone_prepare_f32(const float* src, const float* window, float* dst, std::size_t n) {
    if (!n) return 0.0;
    double sum = 0.0;
    for (std::size_t i = 0; i < n; ++i) sum += src[i];
    const float mean = static_cast<float>(sum / n);
    double energy = 0.0;
    for (std::size_t i = 0; i < n; ++i) {
        const float centered = src[i] - mean;
        dst[i] = centered * window[i];
        energy += centered * centered;
    }
    return energy / n;
}

extern "C" SRB_EXPORT void srb_tone_power_f32(double* dst, const float* samples, const double* real, const double* imag, std::size_t frames, std::size_t bins) {
    for (std::size_t k = 0; k < bins; ++k) {
        double re = 0.0, im = 0.0;
        for (std::size_t i = 0; i < frames; ++i) {
            re += samples[i] * real[k * frames + i];
            im += samples[i] * imag[k * frames + i];
        }
        dst[k] = re * re + im * im;
    }
}

extern "C" SRB_EXPORT double srb_peak_f64(const double* src, std::size_t n) {
    double peak = 0.0;
    for (std::size_t i = 0; i < n; ++i) {
        if (std::isnan(src[i])) return src[i];
        peak = std::max(peak, std::fabs(src[i]));
    }
    return peak;
}
extern "C" SRB_EXPORT void srb_clip_f64(double* dst, const double* src, std::size_t n) {
    for (std::size_t i = 0; i < n; ++i) dst[i] = std::clamp(src[i], -1.0, 1.0);
}

extern "C" SRB_EXPORT void srb_scale_f64(double* dst, const double* src, std::size_t n, double gain) {
    for (std::size_t i = 0; i < n; ++i) dst[i] = src[i] * gain;
}

extern "C" SRB_EXPORT void srb_dtmf_prefix_build(const int* values, std::size_t* prefix, std::size_t n) {
    if (!n) return;
    prefix[0] = 0;
    for (std::size_t i = 1; i < n; ++i) {
        std::size_t j = prefix[i - 1];
        while (j && values[i] != values[j]) j = prefix[j - 1];
        prefix[i] = j + (values[i] == values[j] ? 1 : 0);
    }
}

extern "C" SRB_EXPORT int srb_dtmf_rule_step(int* history, std::size_t* length, const int* codes, const std::size_t* offsets, std::size_t count, int key, int flags) {
    if (flags & 1) *length = 0;
    if (!(flags & 2)) return -1;
    if (*length >= 32) {
        for (std::size_t i = 0; i < 31; ++i) history[i] = history[i + 1];
        *length = 31;
    }
    history[(*length)++] = key;
    const int result = srb_dtmf_rule_match(history, *length, codes, offsets, count);
    if (result >= 0) *length = 0;
    return result;
}

extern "C" SRB_EXPORT int srb_dtmf_sequence_step(const int* target, const std::size_t* prefix, std::size_t n, std::size_t* pos, int key, int flags) {
    if (flags & 1) *pos = 0;
    if (!(flags & 2) || !n) return 0;
    if (*pos >= n) *pos = 0;
    *pos = srb_dtmf_prefix_step(target, prefix, n, *pos, key);
    if (*pos == n) { *pos = 0; return 1; }
    return 0;
}

extern "C" SRB_EXPORT void srb_scale_envelope_f64(double* dst, const double* src, const double* gain, std::size_t frames, std::size_t channels) {
    for (std::size_t i = 0; i < frames; ++i)
        for (std::size_t c = 0; c < channels; ++c)
            dst[i * channels + c] = src[i * channels + c] * gain[i];
}

extern "C" SRB_EXPORT double srb_channel_power_f64(const double* src, std::size_t frames, std::size_t channels) {
    if (!frames || !channels) return 0.0;
    double best = 0.0;
    for (std::size_t c = 0; c < channels; ++c) {
        double sum = 0.0;
        for (std::size_t i = 0; i < frames; ++i) {
            const double x = src[i * channels + c];
            sum += x * x;
        }
        if (std::isnan(sum)) return sum;
        best = std::max(best, sum / frames);
    }
    return best;
}
extern "C" SRB_EXPORT double srb_gate_rms_f64(const double* src, std::size_t n) {
    if (!n) return 0.0;
    double sum = 0.0;
    for (std::size_t i = 0; i < n; ++i) sum += src[i] * src[i];
    return std::sqrt(sum / n + 1e-12);
}

extern "C" SRB_EXPORT void srb_gain_clip_f64(double* data, std::size_t n, double gain) {
    for (std::size_t i = 0; i < n; ++i)
        data[i] = std::clamp(gain == 1.0 ? data[i] : data[i] * gain, -1.0, 1.0);
}
extern "C" SRB_EXPORT void srb_sanitize_clip_f64(double* data, std::size_t n) {
    for (std::size_t i = 0; i < n; ++i)
        data[i] = std::isnan(data[i]) ? 0.0 : std::clamp(data[i], -1.0, 1.0);
}

extern "C" SRB_EXPORT void srb_gate_envelope_f64(float* dst, const double* src, std::size_t frames, std::size_t channels, double start, double end) {
    if (!frames) return;
    const double step = (end - start) / static_cast<double>(std::max<std::size_t>(1, frames - 1));
    for (std::size_t i = 0; i < frames; ++i) {
        const float gain = static_cast<float>(frames > 1 && i == frames - 1 ? end : start + i * step);
        for (std::size_t c = 0; c < channels; ++c)
            dst[i * channels + c] = static_cast<float>(src[i * channels + c] * gain);
    }
}

extern "C" SRB_EXPORT void srb_programme_gain_f64(double* dst, const double* duck, std::size_t n, double pad, double previous, double toks) {
    for (std::size_t i = 0; i < n; ++i)
        dst[i] = ((pad * duck[i]) * previous) * toks;
}

extern "C" SRB_EXPORT float srb_remote_gain_ramp_f64(double* dst, const double* src, std::size_t frames, std::size_t channels, double start, double step) {
    float gain = 0.0f;
    for (std::size_t i = 0; i < frames; ++i) {
        gain = static_cast<float>(std::clamp(start + step * (i + 1), 0.0, 1.0));
        for (std::size_t c = 0; c < channels; ++c)
            dst[i * channels + c] = src[i * channels + c] * gain;
    }
    return gain;
}

extern "C" SRB_EXPORT int srb_relay_silence_f64(const double* audio, std::size_t frames, std::size_t channels, double threshold, double limit, int silent, std::size_t* quiet) {
    const double power = srb_channel_power_f64(audio, frames, channels);
    if (!silent) {
        *quiet = power < threshold ? *quiet + frames : 0;
        return *quiet >= limit;
    }
    if (power >= threshold) { *quiet = 0; return 0; }
    return 1;
}

extern "C" SRB_EXPORT std::int64_t srb_audible_window_f64(const double* src, std::size_t frames, std::size_t channels, std::size_t window, double threshold, int reverse) {
    if (!window || !frames || !channels) return -1;
    const std::size_t count = 1 + (frames-1)/window;
    for (std::size_t k = 0; k < count; ++k) {
        const std::size_t w = reverse ? count-1-k : k;
        const std::size_t begin = w*window;
        const std::size_t end = begin + std::min(window, frames-begin);
        double peak = 0.0;
        bool valid = true;
        for (std::size_t i = begin*channels; i < end*channels; ++i) {
            if (std::isnan(src[i])) { valid = false; break; }
            peak = std::max(peak, std::fabs(src[i]));
        }
        if (valid && peak >= threshold) return static_cast<std::int64_t>(w);
    }
    return -1;
}


extern "C" SRB_EXPORT void srb_resample_track_f64(double* dst, const double* src, std::size_t frames, std::size_t channels, std::size_t count, double scale) {
    if (!frames) return;
    for (std::size_t i = 0; i < count; ++i) {
        const double pos = std::min(static_cast<double>(i) * scale, static_cast<double>(frames - 1));
        const std::size_t left = static_cast<std::size_t>(pos);
        const std::size_t right = std::min(left + 1, frames - 1);
        const double fraction = pos - left;
        for (std::size_t c = 0; c < channels; ++c) {
            const double a = src[left * channels + c], b = src[right * channels + c];
            dst[i * channels + c] = a + (b - a) * fraction;
        }
    }
}

extern "C" SRB_EXPORT void srb_resample_track_window_f64(double* dst, const double* src, std::size_t frames, std::size_t channels, std::size_t count, double scale, std::size_t pos, std::size_t offset, std::size_t total) {
    if (!frames || !total) return;
    for (std::size_t i = 0; i < count; ++i) {
        const double p = std::min((static_cast<double>(pos) + i) * scale, static_cast<double>(total - 1));
        const std::size_t left = static_cast<std::size_t>(p);
        const std::size_t right = std::min(left + 1, total - 1);
        if (left < offset || right - offset >= frames) return;
        const double fraction = p - left;
        for (std::size_t c = 0; c < channels; ++c) {
            const double a = src[(left-offset)*channels+c], b = src[(right-offset)*channels+c];
            dst[i*channels+c] = a + (b-a)*fraction;
        }
    }
}

extern "C" SRB_EXPORT void srb_input_stereo_gain_f64(double* dst, const double* src,
    std::size_t frames, std::size_t channels, double gain) {
    for (std::size_t i=0; i<frames; ++i) {
        dst[2*i]=src[i*channels]*gain;
        dst[2*i+1]=src[i*channels+(channels>1 ? 1 : 0)]*gain;
    }
}


extern "C" SRB_EXPORT void srb_stereo_to_mono_f64(double* dst, const double* src, std::size_t frames) {
    for (std::size_t i=0; i<frames; ++i)
        dst[i]=(src[2*i]+src[2*i+1])*0.5;
}


extern "C" SRB_EXPORT void srb_interleave_planar_f64(float* dst, const double* src, std::size_t frames, int channels) {
    for (std::size_t i = 0; i < frames; ++i)
        for (int c = 0; c < channels; ++c)
            dst[i * channels + c] = static_cast<float>(src[c * frames + i]);
}

extern "C" SRB_EXPORT void srb_opus_headroom_f64(float* dst, const double* src, std::size_t n) {
    float peak = 0.0f;
    for (std::size_t i = 0; i < n; ++i) {
        const float sample = static_cast<float>(src[i]);
        const float v = std::isfinite(sample) ? sample * 0.794328f : 0.0f;
        dst[i] = v;
        peak = std::max(peak, std::abs(v));
    }
    if (double(peak) > 0.95) {
        const float gain = static_cast<float>(0.95 / double(peak));
        for (std::size_t i = 0; i < n; ++i) dst[i] *= gain;
    }
}

extern "C" SRB_EXPORT void srb_pcm16le_f64(unsigned char* dst, const double* src, std::size_t samples) {
    for (std::size_t i = 0; i < samples; ++i)
        write_pcm16le(dst + 2 * i, static_cast<float>(src[i]));
}

extern "C" SRB_EXPORT void srb_encoder_pcm16le_f64(unsigned char* dst, const double* src, std::size_t frames, std::size_t channels, float divisor) {
    if (!channels) return;
    const std::size_t right = channels == 1 ? 0 : 1;
    for (std::size_t i = 0; i < frames; ++i) {
        write_pcm16le(dst + 4*i, static_cast<float>(src[i*channels]) / divisor);
        write_pcm16le(dst + 4*i+2, static_cast<float>(src[i*channels+right]) / divisor);
    }
}
