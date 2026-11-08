/*
 * ups-macos-bridge: show the apcupsd-managed UPS to macOS (menu bar icon,
 * System Settings > Energy > UPS Options) without touching the UPS USB device.
 *
 * apcupsd owns the USB connection exclusively, so macOS's own UPS driver
 * (ioupsd) cannot see the UPS. This program reads apcupsd's status over its
 * NIS port with apcaccess (read-only) and publishes it as a macOS power source
 * through IOKit's IOPSCreatePowerSource / IOPSSetPowerSourceDetails, the same
 * calls ioupsd uses.
 *
 * Safety: when apcupsd's data is missing, stale or flagged COMMLOST, the power
 * source is withdrawn rather than left showing old values. The icon going away
 * is the visible sign that UPS readings have stopped.
 *
 * Build:  clang -O2 -Wall -o ups-macos-bridge ups-macos-bridge.c \
 *           -framework IOKit -framework CoreFoundation
 */
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* Exported by IOKit, not declared in the public SDK headers. */
typedef struct OpaqueIOPSPowerSourceID *IOPSPowerSourceID;
IOReturn IOPSCreatePowerSource(IOPSPowerSourceID *outPS);
IOReturn IOPSSetPowerSourceDetails(IOPSPowerSourceID ps, CFDictionaryRef details);
IOReturn IOPSReleasePowerSource(IOPSPowerSourceID ps);

#define APCACCESS   "@PREFIX@/sbin/apcaccess -u -h 127.0.0.1:3551 2>/dev/null"
#define POLL_SECS   5
#define MAX_AGE_DEFAULT 150 /* seconds; apcupsd USB mode refreshes within ~60 s.
                               Override with env UPS_BRIDGE_MAX_AGE. */
static long MAX_AGE = MAX_AGE_DEFAULT;

/* apcupsd STATFLAG bits */
#define F_ONLINE    0x008
#define F_ONBATT    0x010
#define F_COMMLOST  0x100

/* Apple's UPS power-source keys (IOPSKeys.h) */
#define K_NAME      "Name"
#define K_TYPE      "Type"
#define K_TRANSPORT "Transport Type"
#define K_STATE     "Power Source State"
#define K_CUR       "Current Capacity"
#define K_MAX       "Max Capacity"
#define K_TTE       "Time to Empty"
#define K_TTF       "Time to Full Charge"
#define K_PRESENT   "Is Present"
#define K_CHARGING  "Is Charging"
#define K_CHARGED   "Is Charged"
#define K_VID       "Vendor ID"
#define K_PID       "Product ID"
#define K_SERIAL    "Hardware Serial Number"

static volatile sig_atomic_t stop;
static void on_signal(int s) { (void)s; stop = 1; }

static void logmsg(const char *fmt, ...) {
    char ts[32]; time_t t = time(NULL);
    strftime(ts, sizeof ts, "%Y-%m-%d %H:%M:%S", localtime(&t));
    fprintf(stderr, "%s ", ts);
    va_list ap; va_start(ap, fmt); vfprintf(stderr, fmt, ap); va_end(ap);
    fputc('\n', stderr);
}

typedef struct {
    char model[64], serial[64], status[64];
    double charge, timeleft;
    unsigned long statflag;
    long age;          /* seconds since apcupsd last read the UPS; -1 unknown */
    int have_charge, have_flag;
} ups_t;

static void trim(char *s) {
    size_t n = strlen(s);
    while (n && (s[n-1] == ' ' || s[n-1] == '\n' || s[n-1] == '\r')) s[--n] = 0;
}

/* "2026-11-07 23:58:04 +0000" -> epoch seconds, or -1 */
static long parse_date(const char *v) {
    struct tm tm = {0}; int sign = 1, hh = 0, mm = 0;
    const char *rest = strptime(v, "%Y-%m-%d %H:%M:%S", &tm);
    if (!rest) return -1;
    while (*rest == ' ') rest++;
    if (*rest == '+' || *rest == '-') {
        sign = (*rest == '-') ? -1 : 1;
        if (sscanf(rest + 1, "%2d%2d", &hh, &mm) != 2) return -1;
    }
    return (long)timegm(&tm) - sign * (hh * 3600 + mm * 60);
}

/* Returns 0 on success. */
static int read_ups(ups_t *u) {
    memset(u, 0, sizeof *u); u->age = -1;
    FILE *p = popen(APCACCESS, "r");
    if (!p) return -1;
    char line[256]; int lines = 0;
    while (fgets(line, sizeof line, p)) {
        if (strlen(line) < 12 || line[9] != ':') continue;
        char key[10]; memcpy(key, line, 9); key[9] = 0; trim(key);
        char *val = line + 11; trim(val);
        lines++;
        if (!strcmp(key, "MODEL"))         snprintf(u->model, sizeof u->model, "%s", val);
        else if (!strcmp(key, "SERIALNO")) snprintf(u->serial, sizeof u->serial, "%s", val);
        else if (!strcmp(key, "STATUS"))   snprintf(u->status, sizeof u->status, "%s", val);
        else if (!strcmp(key, "BCHARGE"))  { u->charge = atof(val); u->have_charge = 1; }
        else if (!strcmp(key, "TIMELEFT")) u->timeleft = atof(val);
        else if (!strcmp(key, "STATFLAG")) { u->statflag = strtoul(val, NULL, 16); u->have_flag = 1; }
        else if (!strcmp(key, "DATE"))     { long d = parse_date(val); if (d > 0) u->age = (long)time(NULL) - d; }
    }
    int rc = pclose(p);
    return (rc == 0 && lines > 0) ? 0 : -1;
}

static void put_str(CFMutableDictionaryRef d, const char *k, const char *v) {
    CFStringRef ks = CFStringCreateWithCString(NULL, k, kCFStringEncodingUTF8);
    CFStringRef vs = CFStringCreateWithCString(NULL, v, kCFStringEncodingUTF8);
    if (ks && vs) CFDictionarySetValue(d, ks, vs);
    if (ks) CFRelease(ks); if (vs) CFRelease(vs);
}
static void put_int(CFMutableDictionaryRef d, const char *k, int v) {
    CFStringRef ks = CFStringCreateWithCString(NULL, k, kCFStringEncodingUTF8);
    CFNumberRef n = CFNumberCreate(NULL, kCFNumberIntType, &v);
    CFDictionarySetValue(d, ks, n); CFRelease(ks); CFRelease(n);
}
static void put_bool(CFMutableDictionaryRef d, const char *k, int v) {
    CFStringRef ks = CFStringCreateWithCString(NULL, k, kCFStringEncodingUTF8);
    CFDictionarySetValue(d, ks, v ? kCFBooleanTrue : kCFBooleanFalse); CFRelease(ks);
}

int main(void) {
    signal(SIGTERM, on_signal); signal(SIGINT, on_signal); signal(SIGHUP, on_signal);
    setvbuf(stderr, NULL, _IOLBF, 0);
    const char *ma = getenv("UPS_BRIDGE_MAX_AGE");
    if (ma && atol(ma) > 0) MAX_AGE = atol(ma);
    logmsg("starting (poll %ds, max data age %lds)", POLL_SECS, MAX_AGE);

    IOPSPowerSourceID ps = NULL;
    char last[160] = "";

    while (!stop) {
        ups_t u; char why[96] = "";
        if (read_ups(&u) != 0)                   snprintf(why, sizeof why, "apcupsd not answering");
        else if (!u.have_flag || !u.have_charge) snprintf(why, sizeof why, "apcupsd reply missing STATFLAG/BCHARGE");
        else if (u.statflag & F_COMMLOST)        snprintf(why, sizeof why, "apcupsd reports COMMLOST");
        else if (u.age < 0)                      snprintf(why, sizeof why, "no DATE from apcupsd");
        else if (u.age > MAX_AGE)                snprintf(why, sizeof why, "UPS data is %lds old", u.age);
        else if (!(u.statflag & (F_ONLINE | F_ONBATT))) snprintf(why, sizeof why, "UPS neither online nor on battery (%s)", u.status);

        if (why[0]) {
            if (ps) { IOPSReleasePowerSource(ps); ps = NULL; }
            /* log once per reason, not every poll (the age in the text keeps changing) */
            char key[40]; snprintf(key, sizeof key, "w:%.30s", why);
            char *digit = strpbrk(key, "0123456789"); if (digit) *digit = 0;
            if (strcmp(last, key)) { logmsg("withdrawn from macOS: %s", why); snprintf(last, sizeof last, "%s", key); }
        } else {
            int onbatt = (u.statflag & F_ONBATT) != 0;
            int pct = (int)(u.charge + 0.5); if (pct < 0) pct = 0; if (pct > 100) pct = 100;
            int mins = (int)(u.timeleft + 0.5);

            CFMutableDictionaryRef d = CFDictionaryCreateMutable(NULL, 0,
                &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
            put_str(d, K_NAME, u.model[0] ? u.model : "UPS");
            put_str(d, K_TYPE, "UPS");
            put_str(d, K_TRANSPORT, "USB");
            put_int(d, K_VID, 0x051d);   /* APC */
            put_int(d, K_PID, 0x0003);
            if (u.serial[0]) put_str(d, K_SERIAL, u.serial);
            put_str(d, K_STATE, onbatt ? "Battery Power" : "AC Power");
            put_int(d, K_CUR, pct);
            put_int(d, K_MAX, 100);
            put_int(d, K_TTE, mins > 0 ? mins : -1);
            put_int(d, K_TTF, -1);
            put_bool(d, K_PRESENT, 1);
            put_bool(d, K_CHARGING, !onbatt && pct < 100);
            put_bool(d, K_CHARGED, !onbatt && pct >= 100);

            IOReturn r = kIOReturnSuccess;
            if (!ps) r = IOPSCreatePowerSource(&ps);
            if (r == kIOReturnSuccess && ps) r = IOPSSetPowerSourceDetails(ps, d);
            CFRelease(d);

            char now[160];
            snprintf(now, sizeof now, "%s, %d%%, %d min left", onbatt ? "on battery" : "on mains", pct, mins);
            if (r != kIOReturnSuccess) {
                snprintf(now, sizeof now, "IOKit error 0x%x", r);
                if (ps) { IOPSReleasePowerSource(ps); ps = NULL; }
            }
            /* log state changes only (mains/battery, publish errors, recovery) */
            char key[160];
            snprintf(key, sizeof key, "%s", r != kIOReturnSuccess ? now : (onbatt ? "batt" : "mains"));
            if (strcmp(last, key)) { logmsg("published to macOS: %s", now); snprintf(last, sizeof last, "%s", key); }
        }
        for (int i = 0; i < POLL_SECS && !stop; i++) sleep(1);
    }
    if (ps) IOPSReleasePowerSource(ps);
    logmsg("stopped");
    return 0;
}
