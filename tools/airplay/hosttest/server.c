/*
 * A screen-mirroring receiver for this computer: the vendored UxPlay library started the way native_bridge.cpp starts
 * it, with stand-ins for what Android provides. hosttest.py runs it and reads its output.
 *
 *   hosttest_server [--port N] [--pin] [--hold] [--debug] [--few-files]
 *                                                    port 0 (the default) takes a free one; --hold keeps other senders
 *                                                    out while one is connected; --few-files leaves 4 files to open
 *   hosttest_server --fairplay-key KEYMSG EKEY       prints the key the library gets from a sender's 164-byte
 *                                                    fp-setup message and 72-byte ekey (all in hex), then exits
 *
 * On stdout, one line per event: "ready port=N", then what the callbacks below print. "stop" on stdin (or its end)
 * stops the receiver, prints "stopped ms=N", destroys it, prints "destroyed" and exits 0. The library's log and the
 * sanitizers' reports go to stderr.
 */
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <openssl/evp.h>

#include "raop.h"
#include "dnssd.h"
#include "dnssdint.h"
#include "logger.h"
#include "pairing.h"
#include "playfair/playfair.h"

/* A server left behind by an interrupted run ends by itself. */
#define MAX_LIFE_SECS 180

/* One write per line: the callbacks run on the library's threads. */
static void say(const char *fmt, ...) {
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    int len = vsnprintf(line, sizeof(line) - 1, fmt, ap);
    va_end(ap);
    if (len < 0) return;
    if (len > (int) sizeof(line) - 2) len = sizeof(line) - 2;
    line[len++] = '\n';
    ssize_t written = write(STDOUT_FILENO, line, (size_t) len);
    (void) written;
}

/* The start of the data's SHA-256, for the test to compare with what it sent. */
static const char *digest(const void *data, int len, char out[17]) {
    unsigned char md[EVP_MAX_MD_SIZE] = {0};
    EVP_Digest(data, (size_t) len, md, NULL, EVP_sha256(), NULL);
    for (int i = 0; i < 8; i++) snprintf(out + 2 * i, 3, "%02x", md[i]);
    return out;
}

/* netutils.c's bind() (see CMakeLists.txt): the same port, on loopback only. */
int hosttest_bind(int fd, const struct sockaddr *addr, socklen_t len) {
    struct sockaddr_storage local;
    memset(&local, 0, sizeof(local));
    memcpy(&local, addr, len);
    if (addr->sa_family == AF_INET6) {
        ((struct sockaddr_in6 *) &local)->sin6_addr = in6addr_loopback;
    } else {
        ((struct sockaddr_in *) &local)->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    }
    return bind(fd, (struct sockaddr *) &local, len);
}

/* ---------- dnssd: only what the library reads for /info; nothing is advertised ---------- */

struct dnssd_s {
    const char *name;
    char hw_addr[6];
    uint64_t features;
    char *pk;
};

const char *dnssd_get_raop_txt(dnssd_t *dnssd, int *length) { *length = 0; return NULL; }
const char *dnssd_get_airplay_txt(dnssd_t *dnssd, int *length) { *length = 0; return NULL; }
const char *dnssd_get_name(dnssd_t *dnssd, int *length) { *length = (int) strlen(dnssd->name); return dnssd->name; }
const char *dnssd_get_hw_addr(dnssd_t *dnssd, int *length) { *length = 6; return dnssd->hw_addr; }
uint64_t dnssd_get_airplay_features(dnssd_t *dnssd) { return dnssd->features; }
void dnssd_set_pk(dnssd_t *dnssd, char *pk) { dnssd->pk = pk; }

/* ---------- callbacks: the set android_callbacks_fill() installs ---------- */

typedef struct {
    bool require_pin;
    char *registered[16];
    int registered_count;
    pthread_mutex_t lock;
    pthread_cond_t ready;
} ctx_t;

static void audio_process(void *cls, raop_ntp_t *ntp, audio_decode_struct *data) {
    char sha[17];
    if (!data->data || data->data_len <= 0) return;
    say("audio bytes=%d ct=%d sha=%s", data->data_len, data->ct, digest(data->data, data->data_len, sha));
}

static void video_process(void *cls, raop_ntp_t *ntp, video_decode_struct *data) {
    char sha[17];
    if (!data->data || data->data_len <= 0) return;
    /* the library marks a frame it could not decrypt by setting byte 0 (of the start code) to 1 */
    if (data->data[0]) {
        say("video-undecryptable bytes=%d", data->data_len);
        return;
    }
    say("video bytes=%d h265=%d sha=%s", data->data_len, data->is_h265, digest(data->data, data->data_len, sha));
}

static void conn_init(void *cls) { say("connection opened"); }
static void conn_destroy(void *cls) { say("connection closed"); }
static void conn_reset(void *cls, int reason) { say("connection reset=%d", reason); }
static void mirror_video_running(void *cls, bool running) { say(running ? "mirror started" : "mirror ended"); }

static void display_pin(void *cls, char *pin) {
    if (((ctx_t *) cls)->require_pin) say("pin code=%s", pin);
}

static void register_client(void *cls, const char *device_id, const char *pk, const char *name) {
    ctx_t *ctx = cls;
    if (ctx->registered_count >= 16) return;
    for (int i = 0; i < ctx->registered_count; i++) {
        if (!strcmp(ctx->registered[i], pk)) return;
    }
    ctx->registered[ctx->registered_count++] = strdup(pk);
    say("registered device=%s", device_id);
}

static bool check_register(void *cls, const char *pk) {
    ctx_t *ctx = cls;
    for (int i = 0; i < ctx->registered_count; i++) {
        if (!strcmp(ctx->registered[i], pk)) return true;
    }
    return false;
}

static void audio_get_format(void *cls, unsigned char *ct, unsigned short *spf, bool *screen, bool *media,
                             uint64_t *format) {
    say("audio-format ct=%d spf=%d screen=%d", *ct, *spf, *screen);
}
static void video_report_size(void *cls, float *w_src, float *h_src, float *w, float *h) {
    say("video-size %.0fx%.0f", *w, *h);
}
static void audio_set_volume(void *cls, float volume) { say("volume db=%.1f", volume); }
static double audio_set_client_volume(void *cls) { return -15.0; }
static void audio_set_metadata(void *cls, const void *buf, int len) { say("metadata bytes=%d", len); }
static void audio_set_coverart(void *cls, const void *buf, int len) { say("coverart bytes=%d", len); }
static void audio_set_progress(void *cls, uint32_t *start, uint32_t *curr, uint32_t *end) {
    say("progress %u/%u/%u", *start, *curr, *end);
}
static void audio_remote_control_id(void *cls, const char *dacp_id, const char *remote) { say("remote-control"); }
static int video_set_codec(void *cls, video_codec_t codec) { return 0; }
static void video_reset(void *cls, reset_type_t type) { say("video-reset type=%d", type); }
static void conn_feedback(void *cls) { say("feedback"); }
static void ignore(void *cls) { }

/* Video hand-over (HLS) is off in the app; none of these should be reached. */
static void video_play(void *cls, const char *location, const float start) { say("hls play"); }
static void video_scrub(void *cls, const float position) { say("hls scrub"); }
static void video_rate(void *cls, const float rate) { say("hls rate"); }
static void video_stop(void *cls) { say("hls stop"); }
static float video_playlist_remove(void *cls) { return 0.0f; }
static void video_acquire_playback_info(void *cls, playback_info_t *info) {
    say("hls playback-info");
    memset(info, 0, sizeof(*info));
}
/* As in the app: holds the /play answer, and the server's only thread with it, up to 10 s for a player to be ready. */
static void video_wait_ready(void *cls) {
    ctx_t *ctx = cls;
    struct timespec until;
    clock_gettime(CLOCK_REALTIME, &until);
    until.tv_sec += 10;
    pthread_mutex_lock(&ctx->lock);
    while (pthread_cond_timedwait(&ctx->ready, &ctx->lock, &until) != ETIMEDOUT) { }
    pthread_mutex_unlock(&ctx->lock);
}

static void fill_callbacks(raop_callbacks_t *cbs, ctx_t *ctx) {
    memset(cbs, 0, sizeof(*cbs));
    cbs->cls = ctx;
    cbs->audio_process = audio_process;
    cbs->video_process = video_process;
    cbs->video_pause = ignore;
    cbs->video_resume = ignore;
    cbs->conn_feedback = conn_feedback;
    cbs->conn_reset = conn_reset;
    cbs->video_reset = video_reset;
    cbs->conn_init = conn_init;
    cbs->conn_destroy = conn_destroy;
    cbs->audio_flush = ignore;
    cbs->video_flush = ignore;
    cbs->audio_set_client_volume = audio_set_client_volume;
    cbs->audio_set_volume = audio_set_volume;
    cbs->audio_set_metadata = audio_set_metadata;
    cbs->audio_set_coverart = audio_set_coverart;
    cbs->audio_stop_coverart_rendering = ignore;
    cbs->audio_remote_control_id = audio_remote_control_id;
    cbs->audio_set_progress = audio_set_progress;
    cbs->audio_get_format = audio_get_format;
    cbs->video_report_size = video_report_size;
    cbs->mirror_video_running = mirror_video_running;
    cbs->display_pin = display_pin;
    cbs->video_set_codec = video_set_codec;
    cbs->on_video_play = video_play;
    cbs->on_video_wait_ready = video_wait_ready;
    cbs->on_video_scrub = video_scrub;
    cbs->on_video_rate = video_rate;
    cbs->on_video_stop = video_stop;
    cbs->on_video_acquire_playback_info = video_acquire_playback_info;
    cbs->on_video_playlist_remove = video_playlist_remove;
    if (ctx->require_pin) {
        cbs->check_register = check_register;
        cbs->register_client = register_client;
    }
}

/* ---------- main ---------- */

static void log_line(void *cls, int level, const char *msg) { fprintf(stderr, "log %d: %s\n", level, msg); }

static bool unhex(const char *hex, unsigned char *out, size_t len) {
    if (strlen(hex) != 2 * len) return false;
    for (size_t i = 0; i < len; i++) {
        unsigned int byte;
        if (sscanf(hex + 2 * i, "%2x", &byte) != 1) return false;
        out[i] = (unsigned char) byte;
    }
    return true;
}

static int fairplay_key(const char *keymsg_hex, const char *ekey_hex) {
    unsigned char keymsg[164], ekey[72], key[16] = {0};
    if (!unhex(keymsg_hex, keymsg, sizeof(keymsg)) || !unhex(ekey_hex, ekey, sizeof(ekey)) || keymsg[12] > 3) {
        fprintf(stderr, "--fairplay-key wants 164 and 72 bytes in hex, the first with a mode of 0 to 3\n");
        return 2;
    }
    playfair_decrypt(keymsg, ekey, key);
    char hex[33];
    for (int i = 0; i < 16; i++) snprintf(hex + 2 * i, 3, "%02x", key[i]);
    say("%s", hex);
    return 0;
}

/* Returns at "stop" or the end of stdin; "disconnect" does what the app's "stop mirroring" does. read(), not stdio: a
   library thread that calls exit() would otherwise wait for the stdin lock this thread holds. */
static void wait_for_stop(raop_t *raop) {
    char line[64];
    size_t used = 0;
    char c;
    while (read(STDIN_FILENO, &c, 1) == 1) {
        if (c != '\n') {
            if (used < sizeof(line) - 1) line[used++] = c;
            continue;
        }
        line[used] = '\0';
        used = 0;
        if (!strcmp(line, "stop")) return;
        if (!strcmp(line, "disconnect")) {
            raop_remove_known_connections(raop);
            continue;
        }
        fprintf(stderr, "unknown command: %s\n", line);
    }
}

static long now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long) t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

int main(int argc, char **argv) {
    unsigned short port = 0;
    bool debug = false;
    bool few_files = false;
    int nohold = 1;
    static ctx_t ctx;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--port") && i + 1 < argc) {
            port = (unsigned short) atoi(argv[++i]);
        } else if (!strcmp(argv[i], "--pin")) {
            ctx.require_pin = true;
        } else if (!strcmp(argv[i], "--hold")) {
            nohold = 0;
        } else if (!strcmp(argv[i], "--debug")) {
            debug = true;
        } else if (!strcmp(argv[i], "--few-files")) {
            few_files = true;
        } else if (!strcmp(argv[i], "--fairplay-key") && i + 2 < argc) {
            return fairplay_key(argv[i + 1], argv[i + 2]);
        } else {
            fprintf(stderr, "usage: hosttest_server [--port N] [--pin] [--hold] [--debug] [--few-files] | --fairplay-key KEYMSG EKEY\n");
            return 2;
        }
    }
    alarm(MAX_LIFE_SECS);
    signal(SIGPIPE, SIG_IGN);   /* as in every Android app process */
    pthread_mutex_init(&ctx.lock, NULL);
    pthread_cond_init(&ctx.ready, NULL);

    raop_callbacks_t callbacks;
    fill_callbacks(&callbacks, &ctx);
    raop_t *raop = raop_init(&callbacks);
    if (!raop) return 3;
    raop_set_log_level(raop, debug ? LOGGER_DEBUG : LOGGER_ERR);
    raop_set_log_callback(raop, log_line, NULL);

    /* nohold as in the app's default settings (allow_new_conn): a new sender replaces the one connected; --hold is the
       other setting. No key file: the pairing key then comes from the device id. */
    if (raop_init2(raop, nohold, "02:00:00:00:00:01", "") < 0) return 3;
    if (ctx.require_pin) {
        int pin = random_pin();
        if (pin < 0) return 3;
        raop_set_plist(raop, "pin", pin + 10000);
    }
    dnssd_t dnssd = { .name = "Host test", .hw_addr = {2, 0, 0, 0, 0, 1} };
    dnssd.features = strtoul(FEATURES_1, NULL, 16) | (uint64_t) 1 << 42;   /* bit 42: H.265 */
    raop_set_dnssd(raop, &dnssd);

    raop_set_plist(raop, "hls", 0);
    raop_set_lang(raop, "en");
    raop_set_plist(raop, "maxFPS", 60);
    raop_set_plist(raop, "overscanned", 0);
    raop_set_plist(raop, "width", 1920);
    raop_set_plist(raop, "height", 1080);
    raop_set_plist(raop, "refreshRate", 60);

    if (raop_start_httpd(raop, &port) < 0) {
        fprintf(stderr, "no port\n");
        return 3;
    }
    raop_set_port(raop, port);
    if (few_files) {   /* the lowest number that is free now, and the next three */
        int next = dup(STDIN_FILENO);
        struct rlimit limit = { .rlim_cur = next + 4, .rlim_max = next + 4 };
        close(next);
        if (next < 0 || setrlimit(RLIMIT_NOFILE, &limit) < 0) return 3;
    }
    say("ready port=%d", port);

    wait_for_stop(raop);
    long start = now_ms();
    raop_stop_httpd(raop);
    say("stopped ms=%ld", now_ms() - start);
    raop_destroy(raop);
    say("destroyed");
    for (int i = 0; i < ctx.registered_count; i++) free(ctx.registered[i]);
    return 0;
}
