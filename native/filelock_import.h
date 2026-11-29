#pragma once
#include <sys/file.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/statvfs.h>
#include <unistd.h>
#include <dirent.h>
#include <stdio.h>
#include <stdlib.h>
#include <limits.h>
#include <signal.h>
#include <sys/socket.h>
#include <poll.h>
#include <sys/un.h>
// Readiness with a nanosecond timeout for the idle machine worker, which must
// also keep sub-millisecond device deadlines (src/host/descriptor; poll(2)
// takes whole milliseconds).
#include <sys/event.h>
// Locate read-only application resources beside the launched executable.
#include <mach-o/dyld.h>
