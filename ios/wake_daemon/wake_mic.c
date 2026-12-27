/* wake_mic.c - root daemon microphone capture + TCP wake control (iOS arm64, no SDK headers) */

typedef unsigned char uint8_t;
typedef unsigned short uint16_t;
typedef unsigned int uint32_t;
typedef int int32_t;
typedef unsigned long size_t;

#ifndef NULL
#define NULL ((void *)0)
#endif

typedef uint32_t UInt32;
typedef int32_t OSStatus;
typedef double Float64;
typedef void *AudioQueueRef;
typedef void *CFRunLoopRef;
typedef void *CFStringRef;

typedef void (*AudioQueueInputCallback)(void *inUserData, AudioQueueRef inAQ,
                                        void *inBuffer, const void *inStartTime,
                                        UInt32 inNumberPacketDescriptions,
                                        const void *inPacketDescs);

typedef struct AudioQueueBuffer {
    AudioQueueRef mAudioQueue;
    UInt32 mBufferCapacity;
    void *mAudioData;
    UInt32 mAudioDataByteSize;
    void *mUserData;
    UInt32 mPacketDescriptionCapacity;
    void *mPacketDescriptions;
    UInt32 mPacketDescriptionCount;
} AudioQueueBuffer, *AudioQueueBufferRef;

typedef struct AudioStreamBasicDescription {
    Float64 mSampleRate;
    UInt32 mFormatID;
    UInt32 mFormatFlags;
    UInt32 mBytesPerPacket;
    UInt32 mFramesPerPacket;
    UInt32 mBytesPerFrame;
    UInt32 mChannelsPerFrame;
    UInt32 mBitsPerChannel;
    UInt32 mReserved;
} AudioStreamBasicDescription;

/* AudioToolbox */
extern OSStatus AudioQueueNewInput(const AudioStreamBasicDescription *,
                                   AudioQueueInputCallback, void *, void *,
                                   void *, UInt32, AudioQueueRef *);
extern OSStatus AudioQueueAllocateBuffer(AudioQueueRef, UInt32, AudioQueueBufferRef *);
extern OSStatus AudioQueueEnqueueBuffer(AudioQueueRef, AudioQueueBufferRef, UInt32, const void *);
extern OSStatus AudioQueueStart(AudioQueueRef, const void *);
extern OSStatus AudioQueueStop(AudioQueueRef, int);
extern OSStatus AudioQueueDispose(AudioQueueRef, int);

/* libSystem / POSIX */
extern void *memcpy(void *, const void *, size_t);
extern size_t strlen(const char *);
extern int snprintf(char *, size_t, const char *, ...);
extern int socket(int, int, int);
extern int connect(int, const void *, unsigned int);
extern long send(int, const void *, unsigned long, int);
extern long recv(int, void *, unsigned long, int);
extern int close(int);
extern int fcntl(int, int, ...);
extern int poll(void *, unsigned int, int);
extern int getsockopt(int, int, int, void *, unsigned int *);
extern int usleep(unsigned int);
extern unsigned int sleep(unsigned int);
extern int open(const char *, int, ...);
extern long write(int, const void *, size_t);
extern long time(long *);
extern int posix_spawn(int *, const char *, const void *, const void *,
                       char *const [], char *const []);
extern int waitpid(int, int *, int);
extern int *__error(void);
extern char **environ;

typedef void (*sighandler_t)(int);
extern sighandler_t signal(int, sighandler_t);

/* Constants (Darwin arm64) */
#define SIGPIPE_NUM 13
#define SIG_IGN_PTR ((sighandler_t)(void *)1)
#define ERRNO_VALUE (*__error())

#define AF_INET_NUM 2
#define SOCK_STREAM_NUM 1
#define F_GETFL_NUM 3
#define F_SETFL_NUM 4
#define O_NONBLOCK_NUM 0x0004
#define O_WRONLY_NUM 0x0001
#define O_CREAT_NUM 0x0200
#define O_TRUNC_NUM 0x0400
#define EAGAIN_NUM 35
#define EINPROGRESS_NUM 36
#define EALREADY_NUM 37
#define EINTR_NUM 4
#define POLLOUT_NUM 0x0004
#define SOL_SOCKET_NUM 0xffff
#define SO_ERROR_NUM 0x1007

#define PC_PORT 8898
#define AUDIO_BUFFERS 4
#define AUDIO_BUFFER_BYTES 3200
#define MAX_FRAME_BYTES 16384
#define WAKE_COOLDOWN_SEC 8

#define HTONS_16(x) ((uint16_t)((((uint16_t)(x) & 0x00FFu) << 8) | (((uint16_t)(x) >> 8) & 0x00FFu)))

struct sockaddr_in_local {
    uint8_t sin_len;
    uint8_t sin_family;
    uint16_t sin_port;
    uint32_t sin_addr;
    char sin_zero[8];
};

struct pollfd_local {
    int fd;
    short events;
    short revents;
};

static AudioQueueRef g_queue = NULL;
static int g_paused = 0;
static int g_sock = -1; /* accessed with __atomic builtins */
static unsigned long long g_sent_packets = 0;
static unsigned long long g_dropped_packets = 0;
static long g_last_wake = 0;

static void log_stdout(const char *s) {
    size_t left = strlen(s);
    while (left > 0) {
        long n = write(1, s, left);
        if (n <= 0) {
            return;
        }
        s += n;
        left -= (size_t)n;
    }
}

static void close_socket_fd(int fd) {
    if (fd >= 0) {
        int expected = fd;
        if (__atomic_compare_exchange_n(&g_sock, &expected, -1, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            close(fd);
        }
    }
}

/* Must stay fast (<2ms): no connect, no sleep, bounded nonblocking sends only. */
static void send_pcm_frame(const void *pcm, UInt32 bytes) {
    if (pcm == NULL || bytes == 0 || bytes > MAX_FRAME_BYTES) {
        __atomic_add_fetch(&g_dropped_packets, 1ULL, __ATOMIC_RELAXED);
        return;
    }

    int fd = __atomic_load_n(&g_sock, __ATOMIC_ACQUIRE);
    if (fd < 0) {
        __atomic_add_fetch(&g_dropped_packets, 1ULL, __ATOMIC_RELAXED);
        return;
    }

    uint8_t packet[MAX_FRAME_BYTES + 4];
    packet[0] = (uint8_t)(bytes & 0xFFu);
    packet[1] = (uint8_t)((bytes >> 8) & 0xFFu);
    packet[2] = (uint8_t)((bytes >> 16) & 0xFFu);
    packet[3] = (uint8_t)((bytes >> 24) & 0xFFu);
    memcpy(packet + 4, pcm, (size_t)bytes);

    size_t total = (size_t)bytes + 4u;
    size_t off = 0;
    int attempts = 0;

    while (off < total && attempts < 8) {
        attempts++;
        long n = send(fd, packet + off, (unsigned long)(total - off), 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n < 0 && ERRNO_VALUE == EAGAIN_NUM && off == 0) {
            /* Nothing hit the wire: safe to drop this whole frame. */
            __atomic_add_fetch(&g_dropped_packets, 1ULL, __ATOMIC_RELAXED);
            return;
        }
        /* Partial frame cannot continue safely, or fatal error / send <= 0. */
        close_socket_fd(fd);
        __atomic_add_fetch(&g_dropped_packets, 1ULL, __ATOMIC_RELAXED);
        return;
    }

    if (off != total) {
        close_socket_fd(fd);
        __atomic_add_fetch(&g_dropped_packets, 1ULL, __ATOMIC_RELAXED);
        return;
    }

    __atomic_add_fetch(&g_sent_packets, 1ULL, __ATOMIC_RELAXED);
}

static void AudioInputCallback(void *inUserData, AudioQueueRef inAQ,
                               void *inBuffer, const void *inStartTime,
                               UInt32 inNumberPacketDescriptions,
                               const void *inPacketDescs) {
    (void)inUserData;
    (void)inStartTime;
    (void)inNumberPacketDescriptions;
    (void)inPacketDescs;

    AudioQueueBufferRef buf = (AudioQueueBufferRef)inBuffer;
    if (buf != NULL) {
        send_pcm_frame(buf->mAudioData, buf->mAudioDataByteSize);
    }

    if (buf != NULL && inAQ != NULL) {
        AudioQueueEnqueueBuffer(inAQ, (AudioQueueBufferRef)inBuffer, 0, NULL);
    }
}


/* --- AVAudioSession activation via Objective-C runtime (fix silent AudioQueue stall) --- */
extern void *objc_getClass(const char *);
extern void *sel_registerName(const char *);
extern void *objc_msgSend(void);

static void activate_audio_session(void) {
    void *cls_nsstr = objc_getClass("NSString");
    void *sel_str = sel_registerName("stringWithUTF8String:");
    typedef void *(*msg_str_t)(void *, void *, const char *);
    void *cat = ((msg_str_t)objc_msgSend)(cls_nsstr, sel_str, "AVAudioSessionCategoryPlayAndRecord");

    void *cls_sess = objc_getClass("AVAudioSession");
    void *sel_shared = sel_registerName("sharedInstance");
    typedef void *(*msg_0_t)(void *, void *);
    void *sess = cls_sess ? ((msg_0_t)objc_msgSend)(cls_sess, sel_shared) : NULL;

    char ok1 = 0, ok2 = 0;
    if (sess) {
        void *sel_cat = sel_registerName("setCategory:withOptions:error:");
        typedef char (*msg_cat_t)(void *, void *, void *, unsigned long, void *);
        ok1 = ((msg_cat_t)objc_msgSend)(sess, sel_cat, cat, 8UL, NULL);

        void *sel_act = sel_registerName("setActive:error:");
        typedef char (*msg_act_t)(void *, void *, char, void *);
        ok2 = ((msg_act_t)objc_msgSend)(sess, sel_act, (char)1, NULL);
    }
    char lbuf[128];
    int ln = snprintf(lbuf, sizeof(lbuf), "[audio] AVAudioSession PlayAndRecord cat_ok=%d active_ok=%d\n", (int)ok1, (int)ok2);
    if (ln > 0) write(1, lbuf, (size_t)ln);
}

static OSStatus setup_audio(void) {
    activate_audio_session();
    AudioStreamBasicDescription asbd;
    asbd.mSampleRate = 16000.0;
    asbd.mFormatID = 0x6C70636Du; /* 'lpcm' */
    asbd.mFormatFlags = 12;       /* SignedInteger(4) | Packed(8) */
    asbd.mBytesPerPacket = 2;
    asbd.mFramesPerPacket = 1;
    asbd.mBytesPerFrame = 2;
    asbd.mChannelsPerFrame = 1;
    asbd.mBitsPerChannel = 16;
    asbd.mReserved = 0;

    AudioQueueRef q = NULL;
    OSStatus st = AudioQueueNewInput(&asbd, AudioInputCallback, NULL,
                                     NULL, NULL, 0, &q);
    if (st != 0 || q == NULL) {
        return st != 0 ? st : -1;
    }

    AudioQueueBufferRef bufs[AUDIO_BUFFERS];
    for (int i = 0; i < AUDIO_BUFFERS; i++) {
        bufs[i] = NULL;
        st = AudioQueueAllocateBuffer(q, AUDIO_BUFFER_BYTES, &bufs[i]);
        if (st != 0 || bufs[i] == NULL) {
            AudioQueueDispose(q, 1);
            return st != 0 ? st : -1;
        }
    }

    for (int i = 0; i < AUDIO_BUFFERS; i++) {
        st = AudioQueueEnqueueBuffer(q, bufs[i], 0, NULL);
        if (st != 0) {
            AudioQueueDispose(q, 1);
            return st;
        }
    }

    st = AudioQueueStart(q, NULL);
    if (st != 0) {
        AudioQueueDispose(q, 1);
        return st;
    }

    g_queue = q;
    g_paused = 0;
    return 0;
}

static int connect_to_pc_nonblocking(void) {
    int fd = socket(AF_INET_NUM, SOCK_STREAM_NUM, 0);
    if (fd < 0) {
        return -1;
    }

    int flags = fcntl(fd, F_GETFL_NUM, 0);
    if (flags >= 0) {
        fcntl(fd, F_SETFL_NUM, flags | O_NONBLOCK_NUM);
    } else {
        fcntl(fd, F_SETFL_NUM, O_NONBLOCK_NUM);
    }

    struct sockaddr_in_local sa;
    for (int i = 0; i < 8; i++) {
        sa.sin_zero[i] = 0;
    }
    sa.sin_len = (uint8_t)sizeof(struct sockaddr_in_local);
    sa.sin_family = AF_INET_NUM;
    sa.sin_port = HTONS_16(PC_PORT);
    /* 目标地址默认 127.0.0.1（本机端口转发）；如需直连局域网电脑，
       把下面四组 octet 换成电脑局域网 IP 对应字节（注意小端序）。 */
    sa.sin_addr = ((uint32_t)127u) | ((uint32_t)0u << 8) |
                  ((uint32_t)0u << 16) | ((uint32_t)1u << 24);

    int rc = connect(fd, &sa, (unsigned int)sizeof(sa));
    if (rc != 0) {
        int e = ERRNO_VALUE;
        if (e != EINPROGRESS_NUM && e != EALREADY_NUM && e != EINTR_NUM) {
            close(fd);
            return -1;
        }

        struct pollfd_local pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT_NUM;
        pfd.revents = 0;
        rc = poll(&pfd, 1, 300);
        if (rc <= 0) {
            close(fd);
            return -1;
        }

        int soerr = 0;
        unsigned int slen = (unsigned int)sizeof(soerr);
        if (getsockopt(fd, SOL_SOCKET_NUM, SO_ERROR_NUM, &soerr, &slen) != 0 || soerr != 0) {
            close(fd);
            return -1;
        }
    }

    return fd;
}

static void do_wake_action(void) {
    long now = time(NULL);
    if (g_last_wake != 0 && (now - g_last_wake) < WAKE_COOLDOWN_SEC) {
        return;
    }
    g_last_wake = now;

    int pid = 0;
    char *argv[] = {
        "uiopen",
        "--bundleid",
        "com.daos.companion",
        NULL
    };
    int sp_rc = posix_spawn(&pid, "/var/jb/usr/bin/uiopen",
                            NULL, NULL, argv, environ);
    if (sp_rc == 0 && pid > 0) {
        int status = 0;
        while (waitpid(pid, &status, 0) < 0 && ERRNO_VALUE == EINTR_NUM) {
        }
    }

    int wfd = open("/var/tmp/daos_wake_last.txt",
                   O_WRONLY_NUM | O_CREAT_NUM | O_TRUNC_NUM, 0644);
    if (wfd >= 0) {
        char tbuf[64];
        int tn = snprintf(tbuf, sizeof(tbuf), "%ld\n", now);
        if (tn > 0) {
            write(wfd, tbuf, (size_t)tn);
        }
        close(wfd);
    }

    char line[128];
    int n = snprintf(line, sizeof(line), "[wake] W handled, spawn_rc=%d pid=%d\n", sp_rc, pid);
    if (n > 0) {
        write(1, line, (size_t)n);
    }
}

static void handle_command_char(char c) {
    if (c == 'W') {
        do_wake_action();
    } else if (c == 'S') {
        if (g_queue != NULL && !g_paused) {
            OSStatus st = AudioQueueStop(g_queue, 0);
            g_paused = 1;
            char line[96];
            int n = snprintf(line, sizeof(line), "[audio] paused by 'S', st=%d\n", st);
            if (n > 0) {
                write(1, line, (size_t)n);
            }
        }
    } else if (c == 'R') {
        if (g_queue != NULL && g_paused) {
            OSStatus st = AudioQueueStart(g_queue, NULL);
            g_paused = 0;
            char line[96];
            int n = snprintf(line, sizeof(line), "[audio] resumed by 'R', st=%d\n", st);
            if (n > 0) {
                write(1, line, (size_t)n);
            }
        }
    }
}

static void poll_socket_recv(int fd) {
    char buf[512];
    for (int iter = 0; iter < 16; iter++) {
        long n = recv(fd, buf, sizeof(buf), 0);
        if (n > 0) {
            for (long i = 0; i < n; i++) {
                handle_command_char(buf[i]);
            }
            continue;
        }
        if (n == 0) {
            close_socket_fd(fd);
            log_stdout("[net] peer closed TCP connection\n");
            return;
        }
        if (ERRNO_VALUE == EAGAIN_NUM || ERRNO_VALUE == EINTR_NUM) {
            return;
        }
        close_socket_fd(fd);
        log_stdout("[net] recv error, socket closed\n");
        return;
    }
}

int main(void) {
    signal(SIGPIPE_NUM, SIG_IGN_PTR);

    OSStatus st;
    for (;;) {
        st = setup_audio();
        if (st == 0) {
            break;
        }
        char line[96];
        int n = snprintf(line, sizeof(line), "[audio] setup failed st=%d, retry in 3s\n", st);
        if (n > 0) {
            write(1, line, (size_t)n);
        }
        sleep(3);
    }
    log_stdout("[audio] 16kHz s16le mono AudioQueue started, 4x3200B buffers\n");

    long last_conn_try = 0;
    long last_heartbeat = 0;

    for (;;) {
        long now = time(NULL);

        int fd = __atomic_load_n(&g_sock, __ATOMIC_ACQUIRE);
        if (fd < 0) {
            if (last_conn_try == 0 || (now - last_conn_try) >= 3) {
                last_conn_try = now;
                int new_fd = connect_to_pc_nonblocking();
                if (new_fd >= 0) {
                    __atomic_store_n(&g_sock, new_fd, __ATOMIC_RELEASE);
                    log_stdout("[net] connected to PC:8898\n");
                } else {
                    log_stdout("[net] connect failed, retry in 3s\n");
                }
            }
        } else {
            poll_socket_recv(fd);
        }

        now = time(NULL);
        if (last_heartbeat == 0 || (now - last_heartbeat) >= 5) {
            last_heartbeat = now;
            unsigned long long sent = __atomic_load_n(&g_sent_packets, __ATOMIC_RELAXED);
            unsigned long long dropped = __atomic_load_n(&g_dropped_packets, __ATOMIC_RELAXED);
            int connected = __atomic_load_n(&g_sock, __ATOMIC_ACQUIRE) >= 0 ? 1 : 0;
            char line[192];
            int n = snprintf(line, sizeof(line),
                             "[hb] tcp=%s paused=%d sent=%llu dropped=%llu\n",
                             connected ? "connected" : "disconnected",
                             g_paused, sent, dropped);
            if (n > 0) {
                write(1, line, (size_t)n);
            }
        }

        usleep(50000); /* main loop period: 50ms */
    }
}
