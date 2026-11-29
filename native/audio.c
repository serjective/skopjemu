#include "audio.h"
#include <AudioToolbox/AudioToolbox.h>
#include <CoreAudio/CoreAudio.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "audio callback slot publication must be lock-free");

enum { sample_rate = 48000, channels = 2, sample_bytes = 2,
       block_frames = sample_rate / 100, block_bytes = block_frames * channels * sample_bytes,
       buffer_count = 12 };
typedef struct {
    AudioQueueRef queue;
    AudioQueueTimelineRef timeline;
    AudioQueueBufferRef buffers[buffer_count];
    _Atomic uint32_t available;
    AudioDeviceID device;
    uint64_t submitted;
    bool started;
} Audio;

static AudioDeviceID default_output(void) {
    AudioDeviceID device = kAudioObjectUnknown;
    UInt32 bytes = sizeof(device);
    const AudioObjectPropertyAddress property = {
        kAudioHardwarePropertyDefaultOutputDevice, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &property, 0, NULL, &bytes, &device))
        return kAudioObjectUnknown;
    return device;
}
static void returned(void *opaque, AudioQueueRef queue, AudioQueueBufferRef buffer) {
    (void)queue;
    Audio *audio = opaque;
    // AudioQueueOutputCallback releases storage, not a presentation timestamp.
    // mUserData is an integer slot cookie, never a guest/PCM pointer.
    unsigned slot = (unsigned)(uintptr_t)buffer->mUserData;
    atomic_fetch_or_explicit(&audio->available, UINT32_C(1) << slot, memory_order_release);
}
int32_t sk_audio_close(void *opaque) {
    Audio *audio = opaque;
    if (!audio) return 0;
    if (audio->queue) {
        // Called only by the owner, never from a callback. Synchronous disposal
        // drains callbacks before their context and buffer metadata are freed.
        AudioQueueStop(audio->queue, true);
        if (audio->timeline) {
            if (AudioQueueDisposeTimeline(audio->queue, audio->timeline)) return -1;
            audio->timeline = NULL;
        }
        if (AudioQueueDispose(audio->queue, true)) return -1;
    }
    free(audio);
    return 0;
}
void *sk_audio_create(void) {
    Audio *audio = calloc(1, sizeof(*audio));
    if (!audio) return NULL;
    atomic_init(&audio->available, 0);
    return audio;
}
int32_t sk_audio_open(void *opaque) {
    Audio *audio = opaque;
    if (!audio) return -1;
    audio->device = default_output();
    if (audio->device == kAudioObjectUnknown) return -1;
    const AudioStreamBasicDescription format = {
        .mSampleRate = sample_rate, .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kLinearPCMFormatFlagIsSignedInteger | kLinearPCMFormatFlagIsPacked,
        .mBytesPerPacket = channels * sample_bytes, .mFramesPerPacket = 1,
        .mBytesPerFrame = channels * sample_bytes, .mChannelsPerFrame = channels,
        .mBitsPerChannel = sample_bytes * 8
    };
    if (AudioQueueNewOutput(&format, returned, audio, NULL, NULL, 0, &audio->queue)) {
        return -1;
    }
    // Pin the opened queue to the observed default. Yugo detects route changes
    // and recreates it, so a timeline from one device never describes another.
    CFStringRef uid = NULL;
    UInt32 bytes = sizeof(uid);
    const AudioObjectPropertyAddress property = {
        kAudioDevicePropertyDeviceUID, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    OSStatus error = AudioObjectGetPropertyData(audio->device, &property, 0, NULL, &bytes, &uid);
    if (!error && uid) error = AudioQueueSetProperty(audio->queue, kAudioQueueProperty_CurrentDevice, &uid, sizeof(uid));
    if (uid) CFRelease(uid);
    if (error || !uid || AudioQueueCreateTimeline(audio->queue, &audio->timeline)) {
        return -1;
    }
    for (unsigned slot = 0; slot < buffer_count; ++slot) {
        if (AudioQueueAllocateBuffer(audio->queue, block_bytes, &audio->buffers[slot])) {
            return -1;
        }
        audio->buffers[slot]->mUserData = (void *)(uintptr_t)slot;
    }
    atomic_store_explicit(&audio->available, (UINT32_C(1) << buffer_count) - 1, memory_order_release);
    return 0;
}
int32_t sk_audio_enqueue(void *opaque, const uint8_t *bytes, int32_t count) {
    Audio *audio = opaque;
    if (!audio || !bytes || count != block_bytes) return -1;
    uint32_t available = atomic_load_explicit(&audio->available, memory_order_acquire);
    if (!available) return 0;
    unsigned slot = (unsigned)__builtin_ctz(available);
    uint32_t mask = UINT32_C(1) << slot;
    atomic_fetch_and_explicit(&audio->available, ~mask, memory_order_acq_rel);
    AudioQueueBufferRef buffer = audio->buffers[slot];
    memcpy(buffer->mAudioData, bytes, block_bytes);
    buffer->mAudioDataByteSize = block_bytes;
    if (AudioQueueEnqueueBuffer(audio->queue, buffer, 0, NULL)) {
        atomic_fetch_or_explicit(&audio->available, mask, memory_order_release);
        return -1;
    }
    audio->submitted += block_frames;
    return 1;
}
int32_t sk_audio_start(void *opaque) {
    Audio *audio = opaque;
    if (AudioQueueStart(audio->queue, NULL)) return -1;
    audio->started = true;
    return 0;
}
int32_t sk_audio_pause(void *opaque) {
    Audio *audio = opaque;
    return AudioQueuePause(audio->queue) ? -1 : 0;
}
int32_t sk_audio_clear(void *opaque) {
    Audio *audio = opaque;
    if (AudioQueueStop(audio->queue, true)) return -1;
    audio->started = false;
    audio->submitted = 0;
    atomic_store_explicit(&audio->available, (UINT32_C(1) << buffer_count) - 1, memory_order_release);
    return 0;
}
int32_t sk_audio_observe(void *opaque, sk_audio_observation *observation) {
    Audio *audio = opaque;
    memset(observation, 0, sizeof(*observation));
    observation->submitted_frames = audio->submitted;
    if (!audio->started) return 0;
    AudioTimeStamp timestamp = {0};
    Boolean discontinuity = false;
    OSStatus error = AudioQueueGetCurrentTime(audio->queue, audio->timeline, &timestamp, &discontinuity);
    // AudioQueueStart initiates asynchronously. Until the hardware starts,
    // GetCurrentTime can return InvalidRunState; the owner bounds this wait.
    if (error == kAudioQueueErr_InvalidRunState) return 1;
    if (error) return -1;
    if (!(timestamp.mFlags & kAudioTimeStampSampleTimeValid)) return 1;
    // The timeline is in the requested PCM rate, including Core Audio's host
    // rate conversion. It can advance through silence after a queue underrun.
    double played = timestamp.mSampleTime > 0 ? timestamp.mSampleTime : 0;
    observation->played_frames = played >= (double)audio->submitted ? audio->submitted : (uint64_t)played;
    observation->discontinuity = discontinuity ? 1 : 0;
    return 0;
}
int32_t sk_audio_route_current(void *opaque) {
    Audio *audio = opaque;
    if (default_output() != audio->device) return 0;
    UInt32 alive = 0, bytes = sizeof(alive);
    const AudioObjectPropertyAddress property = {
        kAudioDevicePropertyDeviceIsAlive, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    return !AudioObjectGetPropertyData(audio->device, &property, 0, NULL, &bytes, &alive) && alive != 0;
}
