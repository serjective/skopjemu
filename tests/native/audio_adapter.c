// Deterministic ABI tests: callbacks release storage independently of playback.
// Only the SDK calls below are substituted; the adapter is the production C.
#define AudioQueueEnqueueBuffer test_enqueue
#define AudioQueueGetCurrentTime test_current_time
#define AudioQueueStop test_stop
#define AudioQueueDispose test_dispose
#define AudioQueueDisposeTimeline test_dispose_timeline
#include "../../native/audio.c"
#include <stdio.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "audio check failed at line %d: %s\n", __LINE__, #condition); \
    exit(1); } } while (0)

static double sample_time;
static OSStatus clock_error;
static bool timeline_jump, fail_enqueue, fail_dispose;
static AudioQueueBufferRef last_buffer;
OSStatus test_enqueue(AudioQueueRef queue, AudioQueueBufferRef buffer,
                      UInt32 packets, const AudioStreamPacketDescription *descriptions) {
    (void)queue; (void)packets; (void)descriptions;
    last_buffer = buffer;
    return fail_enqueue ? -1 : 0;
}
OSStatus test_current_time(AudioQueueRef queue, AudioQueueTimelineRef timeline,
                           AudioTimeStamp *timestamp, Boolean *discontinuity) {
    (void)queue; (void)timeline;
    if (clock_error) return clock_error;
    timestamp->mSampleTime = sample_time;
    timestamp->mFlags = kAudioTimeStampSampleTimeValid;
    *discontinuity = timeline_jump;
    return 0;
}
OSStatus test_stop(AudioQueueRef queue, Boolean immediate) {
    (void)queue; CHECK(immediate); sample_time = 0; return 0;
}
OSStatus test_dispose(AudioQueueRef queue, Boolean immediate) {
    (void)queue; CHECK(immediate); return fail_dispose ? -1 : 0;
}
OSStatus test_dispose_timeline(AudioQueueRef queue, AudioQueueTimelineRef timeline) {
    (void)queue; (void)timeline; return 0;
}
int main(void) {
    Audio *audio = sk_audio_create();
    CHECK(audio);
    audio->queue = (AudioQueueRef)(uintptr_t)1; // opaque sentinel, never sent to the SDK
    AudioQueueBuffer buffers[buffer_count];
    uint8_t data[buffer_count][block_bytes];
    uint8_t pcm[block_bytes];
    memset(pcm, 0x5a, sizeof(pcm));
    for (unsigned slot = 0; slot < buffer_count; ++slot) {
        const AudioQueueBuffer value = {.mAudioData = data[slot], .mAudioDataBytesCapacity = block_bytes,
                                       .mUserData = (void *)(uintptr_t)slot};
        memcpy(&buffers[slot], &value, sizeof(value));
        audio->buffers[slot] = &buffers[slot];
    }
    CHECK(sk_audio_clear(audio) == 0);
    CHECK(sk_audio_enqueue(audio, pcm, block_bytes - 1) == -1);
    fail_enqueue = true;
    CHECK(sk_audio_enqueue(audio, pcm, block_bytes) == -1);
    CHECK(audio->submitted == 0); // failed enqueue releases its reservation
    fail_enqueue = false;
    for (unsigned slot = 0; slot < buffer_count; ++slot)
        CHECK(sk_audio_enqueue(audio, pcm, block_bytes) == 1);
    CHECK(sk_audio_enqueue(audio, pcm, block_bytes) == 0); // bounded native storage
    CHECK(memcmp(data[0], pcm, block_bytes) == 0);
    memset(pcm, 0, sizeof(pcm));
    CHECK(data[0][0] == 0x5a); // copied ownership, not the caller's storage
    returned(audio, audio->queue, last_buffer);
    sk_audio_observation observation;
    audio->started = true;
    clock_error = kAudioQueueErr_InvalidRunState; // hardware has not started yet
    CHECK(sk_audio_observe(audio, &observation) == 1);
    clock_error = 0;
    CHECK(sk_audio_observe(audio, &observation) == 0);
    CHECK(observation.played_frames == 0); // callback is not proof of presentation
    CHECK(sk_audio_enqueue(audio, pcm, block_bytes) == 1);
    sample_time = -48; // a valid pre-roll time means zero samples presented
    CHECK(sk_audio_observe(audio, &observation) == 0 && observation.played_frames == 0);
    sample_time = 127.75;
    CHECK(sk_audio_observe(audio, &observation) == 0 && observation.played_frames == 127);
    timeline_jump = true;
    sample_time = 1e9; // hardware keeps advancing through silence after underrun
    CHECK(sk_audio_observe(audio, &observation) == 0 && observation.discontinuity);
    CHECK(observation.played_frames == observation.submitted_frames);
    CHECK(sk_audio_clear(audio) == 0);
    CHECK(sk_audio_observe(audio, &observation) == 0 && observation.submitted_frames == 0);
    fail_dispose = true;
    CHECK(sk_audio_close(audio) == -1);
    returned(audio, audio->queue, &buffers[0]); // context still alive after failed disposal
    fail_dispose = false;
    CHECK(sk_audio_close(audio) == 0);
    CHECK(sk_audio_close(NULL) == 0);
    puts("audio adapter: copied blocks, bounded slots, timeline, failed disposal ownership");
    return 0;
}
