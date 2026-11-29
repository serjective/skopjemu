#pragma once
#include <stdint.h>
// 0 idle, 1 readable, 3 hangup, -1 error. Timeout is 0..10 milliseconds;
// EOF still waits for this interval. Zero polls without sleeping, never forever.
int32_t sk_poll_stdin(int32_t eof, int32_t timeout_ms);
