// SPDX-License-Identifier: BSD-2-Clause-Patent
/*
 * ViolinHidInput.cpp — 24A446 arm64e IOHIDDevice multi-role input driver for
 * Xiaomi Pad 7S Pro (violin / O81A, 3200x2136):
 *   - Role 0 (kRoleTouchScreen): 10-finger NVT-36536 Touch Screen + 220-slot
 *     IOHIDEventDriver::dispatchEvent bottom-edge swipe wrapper (kFromEdgeTip).
 *   - Role 1 (kRoleButtons): PMIC Consumer Control Buttons (Vol+/Vol-/Power/Menu).
 *   - Role 2 (kRolePogoKbdPointer): Track E1 Nanosic WN8030 Pogo Keyboard (Report 1),
 *     Consumer Control (Report 2), and Precision Trackpad Relative Pointer + 2F
 *     Smooth V/H Scroll Wheel (Report 4), with dynamic DeviceUsagePairs hotplug
 *     management so iPadOS never hides the on-screen virtual keyboard when undocked.
 *
 * Reuses the single ViolinHidInput OSMetaClass subclass (ZERO new PAC vtables in
 * __DATA_CONST, preserving the 24A446 97-page __DATA_CONST hard ceiling).
 */

#include "OriginalHidDeviceABI.h"
#include "XringImuHidCore.h"
#include <mach/mach_time.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOTimerEventSource.h>
#include <IOKit/IOWorkLoop.h>
#include <libkern/OSKextLib.h>
#include <libkern/c++/OSArray.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSIterator.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSString.h>
#include <pexpert/pexpert.h>
#include <ptrauth.h>
#include <stdint.h>
#include <string.h>

extern "C" {
void kprintf(const char *fmt, ...);

/* Shared seqlock state from ViolinTouchDriver.cpp */
extern volatile uint32_t violin_touch_seq;
extern volatile uint32_t violin_touch_count;
extern volatile uint32_t violin_touch_hid_reports;
extern volatile int violin_touch_xs[10];
extern volatile int violin_touch_ys[10];
extern volatile int violin_touch_ids[10];
void violin_touch_set_sink(void (*fn)(void *), void *ctx);
void violin_touch_publish_contacts(unsigned count, const int *ids, const int *xs, const int *ys);

volatile uint32_t violin_hid_stage = 0u;
volatile uint32_t violin_hid_driver_found = 0u;
volatile uint32_t violin_hid_edge_install[3] = {}; /* [0]=outcome(3=ok), [1]=slots, [2]=badSlot */
volatile uint32_t violin_hid_edge_stats[4] = {};   /* [0]=installed, [1]=begun, [2]=fromEdge, [3]=skipped */
volatile uint32_t violin_hid_selftest_done = 0u;

/* Stage-8D: Shared PMIC Consumer Button state (Report ID 2: bit0=Menu, bit1=Power, bit2=Vol+, bit3=Vol-) */
volatile uint32_t violin_btn_hid_stage = 0u;
volatile uint32_t violin_btn_hid_reports = 0u;
volatile uint32_t violin_btn_selftest_done = 0u;
static volatile uint32_t gButtonMask = 0u;
void violin_buttons_publish(uint8_t mask);

/* Plan E Track E1: Shared Pogo Keyboard / Consumer / Precision Trackpad Pointer state */
volatile uint32_t violin_pogo_hid_stage = 0u;
volatile uint32_t violin_pogo_hid_reports = 0u;
void violin_pogo_publish_keyboard(uint8_t modifiers, const uint8_t keys6[6]);
void violin_pogo_publish_consumer(uint16_t usage0, uint16_t usage1);
void violin_pogo_publish_pointer(uint8_t buttons, int16_t dx, int16_t dy, int8_t wheel_v, int8_t wheel_h);
volatile uint32_t violin_motion_hid_stage = 0u;
volatile uint32_t violin_motion_hid_reports = 0u;
volatile uint32_t violin_motion_hid_timesync_attached = 0u;
static volatile uint32_t gMotionMatchedMask = 0u; /* bits 0..2: accel/gyro/orient -> stage=5 only when 0x7 */
OSObject *violin_hid_24a446_vendor_defined_event(uint64_t timeStamp, uint32_t usagePage, uint32_t usage,
                                                 uint32_t version, uint8_t *data, uint32_t length,
                                                 uint32_t options);
void violin_hid_publish_motion(int32_t ax_mg, int32_t ay_mg, int32_t az_mg,
                               int32_t gx_ddps, int32_t gy_ddps, int32_t gz_ddps,
                               int32_t tilt_x_ddeg, int32_t tilt_y_ddeg, int32_t tilt_z_ddeg);
void violin_hid_publish_motion_cm(int32_t ax_mg, int32_t ay_mg, int32_t az_mg,
                                  int32_t gx_ddps, int32_t gy_ddps, int32_t gz_ddps,
                                  int32_t tilt_x_ddeg, int32_t tilt_y_ddeg, int32_t tilt_z_ddeg,
                                  uint32_t cm_orient);
void violin_hid_set_motion_active(bool active);
uint32_t violin_hid_get_motion_active(void);
void violin_pogo_set_docked(bool docked);
} // extern "C"

#define VIOLIN_TOUCH_FINGERS 10

/* Keyboard + Consumer (Reports 1 & 2) ensures generic HID personality matching,
 * followed by 10-finger Touch Screen digitizer (Report 3, 0..32767 normalized X/Y). */
static const unsigned char kKeyboardDescriptor[] = {
    0x05,0x01,0x09,0x06,0xa1,0x01,0x85,0x01,
    0x05,0x07,0x19,0xe0,0x29,0xe7,0x15,0x00,0x25,0x01,
    0x75,0x01,0x95,0x08,0x81,0x02,
    0x75,0x08,0x95,0x01,0x81,0x03,
    0x19,0x00,0x29,0x65,0x15,0x00,0x25,0x65,
    0x75,0x08,0x95,0x06,0x81,0x00,
    0x85,0x02,0x05,0x0c,0x09,0x40,0x09,0x30,0x09,0xe9,0x09,0xea,0x15,0x00,0x25,0x01,
    0x75,0x01,0x95,0x04,0x81,0x02,
    0x75,0x04,0x95,0x01,0x81,0x03,0xc0
};

/* Stage-8D Consumer Buttons descriptor (0x0C/0x01 Report ID 2 FIRST, minimal keyboard
 * collection Report ID 1 second ONLY for IOHIDEventDriver matching; enforceButtonProperties
 * strips 0x01/0x06 from DeviceUsagePairs so iPadOS keeps the on-screen keyboard visible). */
static const unsigned char kButtonsDescriptor[] = {
    0x05,0x0c,0x09,0x01,0xa1,0x01,0x85,0x02,
    0x09,0x40,0x09,0x30,0x09,0xe9,0x09,0xea,
    0x15,0x00,0x25,0x01,0x75,0x01,0x95,0x04,0x81,0x02,
    0x75,0x04,0x95,0x01,0x81,0x03,0xc0,
    0x05,0x01,0x09,0x06,0xa1,0x01,0x85,0x01,
    0x05,0x07,0x19,0xe0,0x29,0xe7,0x15,0x00,0x25,0x01,
    0x75,0x01,0x95,0x08,0x81,0x02,
    0x75,0x08,0x95,0x01,0x81,0x03,
    0x19,0x00,0x29,0x65,0x15,0x00,0x25,0x65,
    0x75,0x08,0x95,0x06,0x81,0x00,0xc0
};

/* Plan E Track E1 Pogo Keyboard + Consumer Control + Relative Pointer/Scroll descriptor:
 *   1. Consumer Control (0x0C/0x01, Report ID 2, 5 bytes: ID + 2 x uint16 usages 0..0x03FF)
 *      placed FIRST so default PrimaryUsagePage=0x0C / PrimaryUsage=0x01.
 *   2. Mouse / Pointer (0x01/0x02, Report ID 4, 8 bytes: ID + 5 buttons + int16 dx +
 *      int16 dy + int8 vertical Wheel 0x38 + int8 horizontal AC Pan 0x0C/0x0238).
 *   3. Keyboard (0x01/0x06, Report ID 1, 9 bytes: ID + 8 modifiers E0..E7 + reserved +
 *      6KRO key array 0x00..0xFF). Excluded from DeviceUsagePairs while undocked! */
static const unsigned char kPogoDescriptor[] = {
    /* Collection 1: Consumer Control (0x0C / 0x01), Report ID 2 (5 bytes) */
    0x05, 0x0c,             /* Usage Page (Consumer) */
    0x09, 0x01,             /* Usage (Consumer Control) */
    0xa1, 0x01,             /* Collection (Application) */
    0x85, 0x02,             /*   Report ID (2) */
    0x19, 0x00,             /*   Usage Minimum (0x0000) */
    0x2a, 0xff, 0x03,       /*   Usage Maximum (0x03FF) */
    0x15, 0x00,             /*   Logical Minimum (0) */
    0x26, 0xff, 0x03,       /*   Logical Maximum (1023) */
    0x75, 0x10,             /*   Report Size (16) */
    0x95, 0x02,             /*   Report Count (2) */
    0x81, 0x00,             /*   Input (Data, Array, Absolute) */
    0xc0,                   /* End Collection */

    /* Collection 2: Mouse / Pointer (0x01 / 0x02), Report ID 4 (8 bytes) */
    0x05, 0x01,             /* Usage Page (Generic Desktop) */
    0x09, 0x02,             /* Usage (Mouse) */
    0xa1, 0x01,             /* Collection (Application) */
    0x85, 0x04,             /*   Report ID (4) */
    0x09, 0x01,             /*   Usage (Pointer) */
    0xa1, 0x00,             /*   Collection (Physical) */
    0x05, 0x09,             /*     Usage Page (Button) */
    0x19, 0x01,             /*     Usage Minimum (Button 1) */
    0x29, 0x05,             /*     Usage Maximum (Button 5) */
    0x15, 0x00,             /*     Logical Minimum (0) */
    0x25, 0x01,             /*     Logical Maximum (1) */
    0x75, 0x01,             /*     Report Size (1) */
    0x95, 0x05,             /*     Report Count (5) */
    0x81, 0x02,             /*     Input (Data, Variable, Absolute) */
    0x75, 0x03,             /*     Report Size (3) */
    0x95, 0x01,             /*     Report Count (1) */
    0x81, 0x03,             /*     Input (Constant) */
    0x05, 0x01,             /*     Usage Page (Generic Desktop) */
    0x09, 0x30,             /*     Usage (X) */
    0x09, 0x31,             /*     Usage (Y) */
    0x16, 0x01, 0x80,       /*     Logical Minimum (-32767) */
    0x26, 0xff, 0x7f,       /*     Logical Maximum (32767) */
    0x75, 0x10,             /*     Report Size (16) */
    0x95, 0x02,             /*     Report Count (2) */
    0x81, 0x06,             /*     Input (Data, Variable, Relative) */
    0x09, 0x38,             /*     Usage (Wheel) */
    0x15, 0x81,             /*     Logical Minimum (-127) */
    0x25, 0x7f,             /*     Logical Maximum (127) */
    0x75, 0x08,             /*     Report Size (8) */
    0x95, 0x01,             /*     Report Count (1) */
    0x81, 0x06,             /*     Input (Data, Variable, Relative) */
    0x05, 0x0c,             /*     Usage Page (Consumer) */
    0x0a, 0x38, 0x02,       /*     Usage (AC Pan 0x0238) */
    0x15, 0x81,             /*     Logical Minimum (-127) */
    0x25, 0x7f,             /*     Logical Maximum (127) */
    0x75, 0x08,             /*     Report Size (8) */
    0x95, 0x01,             /*     Report Count (1) */
    0x81, 0x06,             /*     Input (Data, Variable, Relative) */
    0xc0,                   /*   End Collection (Physical) */
    0xc0,                   /* End Collection (Application) */

    /* Collection 3: Keyboard (0x01 / 0x06), Report ID 1 (9 bytes) */
    0x05, 0x01,             /* Usage Page (Generic Desktop) */
    0x09, 0x06,             /* Usage (Keyboard) */
    0xa1, 0x01,             /* Collection (Application) */
    0x85, 0x01,             /*   Report ID (1) */
    0x05, 0x07,             /*   Usage Page (Keyboard/Keypad) */
    0x19, 0xe0,             /*   Usage Minimum (Left Control 0xE0) */
    0x29, 0xe7,             /*   Usage Maximum (Right GUI 0xE7) */
    0x15, 0x00,             /*   Logical Minimum (0) */
    0x25, 0x01,             /*   Logical Maximum (1) */
    0x75, 0x01,             /*   Report Size (1) */
    0x95, 0x08,             /*   Report Count (8) */
    0x81, 0x02,             /*   Input (Data, Variable, Absolute) */
    0x75, 0x08,             /*   Report Size (8) */
    0x95, 0x01,             /*   Report Count (1) */
    0x81, 0x03,             /*   Input (Constant) */
    0x19, 0x00,             /*   Usage Minimum (0x00) */
    0x2a, 0xff, 0x00,       /*   Usage Maximum (0x00FF) */
    0x15, 0x00,             /*   Logical Minimum (0) */
    0x26, 0xff, 0x00,       /*   Logical Maximum (255) */
    0x75, 0x08,             /*   Report Size (8) */
    0x95, 0x06,             /*   Report Count (6) */
    0x81, 0x00,             /*   Input (Data, Array, Absolute) */
    0xc0                    /* End Collection */
};

#define VIOLIN_FINGER_DESC \
    0x09,0x22,0xa1,0x02, 0x09,0x42,0x15,0x00,0x25,0x01,0x75,0x01,0x95,0x01,0x81,0x02, \
    0x09,0x47,0x81,0x02, 0x75,0x06,0x95,0x01,0x81,0x03, \
    0x09,0x51,0x75,0x08,0x95,0x01,0x15,0x00,0x26,0xff,0x00,0x81,0x02, \
    0x05,0x01,0x09,0x30,0x15,0x00,0x26,0xff,0x7f,0x75,0x10,0x95,0x01,0x81,0x02, \
    0x09,0x31,0x81,0x02, 0x05,0x0d,0xc0,

static const unsigned char kTouchDescriptor[] = {
    0x05,0x0d,0x09,0x04,0xa1,0x01,0x85,0x03,
    VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC
    VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC VIOLIN_FINGER_DESC
    0x09,0x54,0x75,0x08,0x95,0x01,0x15,0x00,0x26,0xff,0x00,0x81,0x02,0xc0
};

namespace violin_pogo_queue {

enum EvtKind : uint8_t {
    kEvtSetDocked = 1u,
    kEvtKeyboard  = 2u,
    kEvtConsumer  = 3u,
    kEvtPointer   = 4u,
};

struct QueuedEvent {
    uint8_t kind;
    uint8_t len;
    bool docked;
    unsigned char bytes[9];
};

static constexpr uint32_t kQueueCap = 64u;
static volatile uint32_t gLock = 0u;
static QueuedEvent gRing[kQueueCap] = {};
static uint32_t gHead = 0u;
static uint32_t gTail = 0u;
static uint32_t gCount = 0u;

static inline void lockAcquire()
{
    while (__atomic_exchange_n(&gLock, 1u, __ATOMIC_ACQUIRE) != 0u) {
        __asm__ volatile("yield" ::: "memory");
    }
}

static inline void lockRelease()
{
    __atomic_store_n(&gLock, 0u, __ATOMIC_RELEASE);
}

static inline int16_t clampS16(int32_t v)
{
    if (v > 32767) return 32767;
    if (v < -32767) return -32767;
    return static_cast<int16_t>(v);
}

static inline int8_t clampS8(int32_t v)
{
    if (v > 127) return 127;
    if (v < -127) return -127;
    return static_cast<int8_t>(v);
}

static inline int16_t rdS16LE(const unsigned char *p)
{
    uint16_t u = static_cast<uint16_t>(static_cast<uint16_t>(p[0]) |
                                       static_cast<uint16_t>(static_cast<uint16_t>(p[1]) << 8u));
    return (u <= 0x7FFFu) ? static_cast<int16_t>(u)
                          : static_cast<int16_t>(-static_cast<int32_t>(static_cast<uint16_t>(~u)) - 1);
}

static void pushEvent(const QueuedEvent &ev)
{
    lockAcquire();
    if (gCount >= kQueueCap) {
        /* Coalesce consecutive relative pointer moves with identical button mask if full */
        uint32_t lastIdx = (gTail + kQueueCap - 1u) % kQueueCap;
        QueuedEvent &last = gRing[lastIdx];
        if (ev.kind == kEvtPointer && last.kind == kEvtPointer && last.bytes[1] == ev.bytes[1]) {
            int16_t dx = clampS16(static_cast<int32_t>(rdS16LE(&last.bytes[2])) +
                                  static_cast<int32_t>(rdS16LE(&ev.bytes[2])));
            int16_t dy = clampS16(static_cast<int32_t>(rdS16LE(&last.bytes[4])) +
                                  static_cast<int32_t>(rdS16LE(&ev.bytes[4])));
            int8_t wv = clampS8(static_cast<int32_t>(static_cast<int8_t>(last.bytes[6])) +
                                static_cast<int32_t>(static_cast<int8_t>(ev.bytes[6])));
            int8_t wh = clampS8(static_cast<int32_t>(static_cast<int8_t>(last.bytes[7])) +
                                static_cast<int32_t>(static_cast<int8_t>(ev.bytes[7])));
            uint16_t udx = static_cast<uint16_t>(dx);
            uint16_t udy = static_cast<uint16_t>(dy);
            last.bytes[2] = static_cast<unsigned char>(udx & 0xFFu);
            last.bytes[3] = static_cast<unsigned char>((udx >> 8u) & 0xFFu);
            last.bytes[4] = static_cast<unsigned char>(udy & 0xFFu);
            last.bytes[5] = static_cast<unsigned char>((udy >> 8u) & 0xFFu);
            last.bytes[6] = static_cast<unsigned char>(static_cast<uint8_t>(wv));
            last.bytes[7] = static_cast<unsigned char>(static_cast<uint8_t>(wh));
            lockRelease();
            return;
        }
        /* Otherwise drop oldest entry so critical release / undock edges always succeed */
        gHead = (gHead + 1u) % kQueueCap;
        gCount--;
    }
    gRing[gTail] = ev;
    gTail = (gTail + 1u) % kQueueCap;
    gCount++;
    lockRelease();
}

static bool popEvent(QueuedEvent *out)
{
    bool ok = false;
    lockAcquire();
    if (gCount > 0u) {
        *out = gRing[gHead];
        gHead = (gHead + 1u) % kQueueCap;
        gCount--;
        ok = true;
    }
    lockRelease();
    return ok;
}

} // namespace violin_pogo_queue

namespace violin_motion_state {

struct Snapshot {
    int32_t ax_mg;
    int32_t ay_mg;
    int32_t az_mg;
    int32_t gx_ddps;
    int32_t gy_ddps;
    int32_t gz_ddps;
    int32_t tilt_x_ddeg;
    int32_t tilt_y_ddeg;
    int32_t tilt_z_ddeg;
    uint8_t cm_orient;
};

static volatile uint32_t gSeq = 0u;
static volatile uint32_t gHasSample = 0u;
static volatile uint32_t gActive = 0u;
static Snapshot gLatest = { 0, -1000, 0, 0, 0, 0, 0, -900, 0, static_cast<uint8_t>(XRING_CM_ORIENT_PORTRAIT) };

static void publish(const Snapshot &s)
{
    uint32_t seq = __atomic_load_n(&gSeq, __ATOMIC_RELAXED);
    __atomic_store_n(&gSeq, seq + 1u, __ATOMIC_RELEASE);
    __asm__ volatile("dmb ish" ::: "memory");
    gLatest = s;
    __asm__ volatile("dmb ish" ::: "memory");
    __atomic_store_n(&gHasSample, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&gSeq, seq + 2u, __ATOMIC_RELEASE);
}

static uint32_t setActive(bool active)
{
    return __atomic_exchange_n(&gActive, active ? 1u : 0u, __ATOMIC_ACQ_REL);
}

static bool readLatest(Snapshot &out, uint32_t &seqOut)
{
    for (unsigned tries = 0u; tries < 4u; ++tries) {
        uint32_t s0 = __atomic_load_n(&gSeq, __ATOMIC_ACQUIRE);
        if (s0 & 1u) continue;
        __asm__ volatile("dmb ish" ::: "memory");
        Snapshot snap = gLatest;
        __asm__ volatile("dmb ish" ::: "memory");
        uint32_t s1 = __atomic_load_n(&gSeq, __ATOMIC_ACQUIRE);
        if (s0 == s1) {
            out = snap;
            seqOut = s0;
            return true;
        }
    }
    return false;
}

} // namespace violin_motion_state

namespace violin_edge {

enum { kSlots = 256, kDispatch = 198, kAppendChild = 15, kGetTimeStamp = 16, kGetType = 18, kGetInteger = 23, kSetInteger = 24, kGetFixed = 25, kContacts = 256 };
enum : uint32_t { kOrientation = 10, kDigitizer = 11, kAccelerometer = 13, kGyro = 20, kX = 0xB0000, kY = 0xB0001, kIndex = 0xB0005, kMask = 0xB0007, kTouch = 0xB0009, kMaskTouch = 2, kFromEdgeTip = 0x800 };
enum : uint16_t { kDivDispatch = 0x1134, kDivAppendChild = 0x2c9e, kDivGetTimeStamp = 0xf7f8, kDivGetType = 0x8758, kDivGetInteger = 0x02c5, kDivSetInteger = 0x130e, kDivGetFixed = 0xf637, kVptrDiscriminator = 0xcda1 };

/* 48 panel pixels on 3200 x 2136 (violin) in IOFixed 0..65536 coordinates */
static constexpr int32_t kEdgeX = 48 * 65536 / 3200;
static constexpr int32_t kEdgeY = 48 * 65536 / 2136;

static void (*originalDispatch)(IOService *, OSObject *, IOOptionBits) = nullptr;
static void **patchedVtable = nullptr;
static bool fromEdge[kContacts] = {};

static void **vtableOf(void *object)
{
    return reinterpret_cast<void **>(
        ptrauth_auth_data(*reinterpret_cast<void **>(object),
                          ptrauth_key_process_independent_data,
                          ptrauth_blend_discriminator(object, kVptrDiscriminator)));
}

template <typename R, typename... A>
static R call(void *object, unsigned slot, uint16_t diversity, A... args)
{
    void **entry = vtableOf(object) + slot;
    void *function = ptrauth_auth_and_resign(
        *entry,
        ptrauth_key_function_pointer, ptrauth_blend_discriminator(entry, diversity),
        ptrauth_key_function_pointer, 0);
    return reinterpret_cast<R (*)(void *, A...)>(function)(object, args...);
}

static bool mark(void *child)
{
    if (call<uint32_t, IOOptionBits>(child, kGetType, kDivGetType, 0) != kDigitizer) return false;
    const uint32_t index = static_cast<uint32_t>(call<int32_t, uint32_t, IOOptionBits>(child, kGetInteger, kDivGetInteger, kIndex, 0));
    if (index >= kContacts) {
        violin_hid_edge_stats[3] = violin_hid_edge_stats[3] + 1u;
        return false;
    }
    const uint32_t mask = static_cast<uint32_t>(call<int32_t, uint32_t, IOOptionBits>(child, kGetInteger, kDivGetInteger, kMask, 0));
    const bool touch = call<int32_t, uint32_t, IOOptionBits>(child, kGetInteger, kDivGetInteger, kTouch, 0) != 0;
    if ((mask & kMaskTouch) && touch) {
        const int32_t x = call<int32_t, uint32_t, IOOptionBits>(child, kGetFixed, kDivGetFixed, kX, 0);
        const int32_t y = call<int32_t, uint32_t, IOOptionBits>(child, kGetFixed, kDivGetFixed, kY, 0);
        fromEdge[index] = (x < kEdgeX) || (x > 65536 - kEdgeX) || (y < kEdgeY) || (y > 65536 - kEdgeY);
        violin_hid_edge_stats[1] = violin_hid_edge_stats[1] + 1u;
        if (fromEdge[index]) violin_hid_edge_stats[2] = violin_hid_edge_stats[2] + 1u;
    }
    const bool edged = fromEdge[index];
    if (edged) {
        call<void, uint32_t, int32_t, IOOptionBits>(child, kSetInteger, kDivSetInteger, kMask, static_cast<int32_t>(mask | kFromEdgeTip), 0);
    }
    if (!touch && (mask & kMaskTouch)) fromEdge[index] = false;
    return edged;
}

static void dispatch(IOService *self, OSObject *event, IOOptionBits options)
{
    if (event) {
        const uint32_t evType = call<uint32_t, IOOptionBits>(event, kGetType, kDivGetType, 0);
        if (evType == kDigitizer) {
            OSArray *children = *reinterpret_cast<OSArray **>(reinterpret_cast<uint8_t *>(event) + 24);
            if (children && OSDynamicCast(OSArray, children) && children->getCount()) {
                bool any = false;
                for (unsigned i = 0; i < children->getCount(); ++i) {
                    OSObject *child = children->getObject(i);
                    if (child && child->metaCast("IOHIDEvent")) any |= mark(child);
                    else violin_hid_edge_stats[3] = violin_hid_edge_stats[3] + 1u;
                }
                if (any) {
                    const uint32_t mask = static_cast<uint32_t>(call<int32_t, uint32_t, IOOptionBits>(event, kGetInteger, kDivGetInteger, kMask, 0));
                    call<void, uint32_t, int32_t, IOOptionBits>(event, kSetInteger, kDivSetInteger, kMask, static_cast<int32_t>(mask | kFromEdgeTip), 0);
                }
            } else if (!children) {
                mark(event);
            }
        } else if (xring_imu_hid_event_needs_timesync(evType)) {
            uint64_t ts = call<uint64_t>(event, kGetTimeStamp, kDivGetTimeStamp);
            if (ts == 0u) ts = mach_absolute_time();
            uint8_t tsPayload[XRING_HID_TIMESYNC_PAYLOAD_BYTES];
            (void)xring_imu_hid_encode_timesync_payload(tsPayload, ts);
            OSObject *tsChild = violin_hid_24a446_vendor_defined_event(
                ts, XRING_HID_PAGE_APPLE_VENDOR_SENSOR, XRING_HID_USAGE_APPLE_TIMESYNC_TS,
                0u, tsPayload, XRING_HID_TIMESYNC_PAYLOAD_BYTES, 0u);
            if (tsChild) {
                call<void, OSObject *>(event, kAppendChild, kDivAppendChild, tsChild);
                tsChild->release();
                __atomic_add_fetch(&violin_motion_hid_timesync_attached, 1u, __ATOMIC_RELAXED);
            }
        }
    }
    originalDispatch(self, event, options);
}

/* Exact 220-slot PAC diversity table of 24A446 IOHIDEventDriver (IOHIDFamily-2238.120.5) */
static const uint16_t kSlotDiversity[] = {
    0x3771,0x56b7,0xbaa2,0x3607,0x2e4a,0x3a87,0x89a9,0xfffc,0xfc74,0x5635,0xbe60,0x32e5,
    0x9209,0x4a6a,0xedc5,0x5c68,0x6a10,0x7a2a,0xaf75,0x137e,0x0655,0x43aa,0x12e9,0x4578,
    0x4275,0xff53,0x1814,0x122e,0x13f6,0x1d35,0xacb1,0x7eb0,0x1262,0x82eb,0x164e,0x37a5,
    0xb659,0x6c51,0xa20f,0xb3b6,0x6bcb,0x5a20,0x5062,0x00d7,0x7c85,0x8a26,0x3539,0x688b,
    0x1e60,0x1955,0x0689,0xc256,0xa383,0xf021,0x1f0a,0xb4bb,0x8ffc,0xb5b9,0x8764,0x5d96,
    0x80d9,0x0c9c,0x5d0a,0xcbcc,0x617d,0x848a,0x2312,0x3540,0xc257,0x3025,0x9fc2,0x5038,
    0xc666,0x6cc3,0x550c,0xa19a,0xa51b,0x4577,0x573c,0x1a4e,0x6c3d,0xb049,0xc4b2,0xc90d,
    0x7d59,0x4897,0x3c68,0xb085,0x4529,0x639f,0xccfb,0x55eb,0xe933,0xaec3,0x5ec5,0x5219,
    0xc6b2,0x8a43,0x4a20,0xd9f2,0x981a,0xa27f,0xc4f9,0x6b87,0x60a1,0x7e78,0x36aa,0x86ef,
    0x9be9,0x7318,0x93b7,0x638e,0x61a6,0x9175,0x136b,0xdb58,0x4a31,0x0988,0x5393,0xabe0,
    0x0ad9,0x6c99,0xd52d,0xe213,0x308f,0xd78d,0x3a1d,0xa390,0x240b,0x1b89,0x8d3c,0x2652,
    0x7f14,0x0759,0x63c4,0x800f,0x9cc2,0x02ac,0x785f,0xcc6b,0x82cd,0x808e,0x37ce,0xa4c7,
    0xe8de,0xa343,0x4bc0,0xf8a6,0xac7f,0x7974,0xea1b,0x4b35,0x9eb4,0x595a,0x5b2b,0x699e,
    0x2b52,0xf40e,0x0ddb,0x0f88,0x8700,0x36c3,0x058e,0xf16e,0x3a71,0xda1e,0x10b6,0x8654,
    0x96c3,0x4cb5,0x19b8,0x6518,0x5717,0xd2bf,0x09fa,0xad91,0xd335,0x4902,0xae57,0xaad9,
    0x5299,0xe604,0x8660,0x0189,0xc3de,0x41f6,0x5c1e,0xb54e,0xef25,0x4bdd,0xefa8,0x9835,
    0xae71,0x67cf,0xa85e,0x7b4f,0x4abb,0xc0d0,0x1134,0x7eca,0xf128,0xc748,0xa49a,0xde1d,
    0x90ba,0xea29,0xce88,0xc62d,0x0078,0x0dce,0x454b,0xc58b,0xe23b,0x2684,0xcca1,0xfe11,
    0x69fc,0xaaca,0x6518,0x7547,
};
static constexpr unsigned kDriverSlots = sizeof(kSlotDiversity) / sizeof(kSlotDiversity[0]);
static_assert(kDriverSlots == 220u, "24A446 IOHIDEventDriver slot count");

static void install(IORegistryEntry *driver)
{
    if (!driver) return;
    if (kSlotDiversity[kDispatch] != kDivDispatch) return;
    const OSMetaClass *meta = driver->getMetaClass();
    const char *name = meta ? meta->getClassName() : nullptr;
    if (!name || (strcmp(name, "IOHIDEventDriver") && strcmp(name, "AppleUserHIDEventService"))) {
        violin_hid_edge_install[0] = 1u;
        kprintf("[VIOLIN_HID] edge::install skipped class=%s\n", name ? name : "<null>");
        return;
    }
    void **table = vtableOf(driver);
    if (patchedVtable && originalDispatch) {
        if (table != patchedVtable) {
            __asm__ volatile("dmb ish" ::: "memory");
            *reinterpret_cast<void **>(driver) = ptrauth_sign_unauthenticated(
                patchedVtable, ptrauth_key_process_independent_data,
                ptrauth_blend_discriminator(driver, kVptrDiscriminator));
        }
        return;
    }
    void **copy = static_cast<void **>(IOMalloc(kDriverSlots * sizeof(void *)));
    if (!copy) return;

    unsigned copied = 0u;
    violin_hid_edge_install[2] = kSlots;
    for (unsigned i = 0u; i < kDriverSlots; ++i) {
        void *entry = table[i];
        void *function = entry ? ptrauth_strip(entry, ptrauth_key_function_pointer) : nullptr;
        if (!entry || ptrauth_sign_unauthenticated(
                function, ptrauth_key_function_pointer,
                ptrauth_blend_discriminator(&table[i], kSlotDiversity[i])) != entry) {
            violin_hid_edge_install[2] = i;
            copied = 0u;
            break;
        }
        if (i == kDispatch) {
            originalDispatch = reinterpret_cast<void (*)(IOService *, OSObject *, IOOptionBits)>(
                ptrauth_sign_unauthenticated(function, ptrauth_key_function_pointer, 0));
            function = ptrauth_strip(reinterpret_cast<void *>(&dispatch), ptrauth_key_function_pointer);
        }
        copy[i] = ptrauth_sign_unauthenticated(
            function, ptrauth_key_function_pointer,
            ptrauth_blend_discriminator(&copy[i], kSlotDiversity[i]));
        copied = i + 1u;
    }
    violin_hid_edge_install[1] = copied;
    if (copied != kDriverSlots || !originalDispatch) {
        violin_hid_edge_install[0] = 2u;
        originalDispatch = nullptr;
        IOFree(copy, kDriverSlots * sizeof(void *));
        kprintf("[VIOLIN_HID] edge::install FAIL bad_slot=%u\n", violin_hid_edge_install[2]);
        return;
    }
    patchedVtable = copy;
    violin_hid_edge_install[0] = 3u;
    __asm__ volatile("dmb ish" ::: "memory");
    *reinterpret_cast<void **>(driver) = ptrauth_sign_unauthenticated(
        copy, ptrauth_key_process_independent_data,
        ptrauth_blend_discriminator(driver, kVptrDiscriminator));
    violin_hid_edge_stats[0] = 1u;
    kprintf("[VIOLIN_HID] edge::install PASS class=%s slots=%u\n", name, copied);
}

} // namespace violin_edge

class ViolinHidInput : public IOHIDDevice {
    OSDeclareDefaultStructors(ViolinHidInput)

public:
    enum Role : uint8_t {
        kRoleTouchScreen    = 0u,
        kRoleButtons        = 1u,
        kRolePogoKbdPointer = 2u,
        kRoleMotionAccel    = 3u,
        kRoleMotionGyro     = 4u,
        kRoleMotionOrient   = 5u,
    };

private:
    IOWorkLoop *inputLoop = nullptr;
    IOTimerEventSource *pollTimer = nullptr;
    IORegistryEntry *cachedEventDriver = nullptr;
    Role role = kRoleTouchScreen;
    bool eventDriverFound = false;
    bool deferredFlushed = false;
    bool selftestEnabled = false;
    bool pogoDocked = false;
    bool pogoKbdActive = false;
    bool pogoConsumerActive = false;
    bool pogoButtonsActive = false;
    unsigned selftestStep = 0u;
    uint8_t lastButtonMask = 0u;
    uint32_t lastSeq = 0u;
    uint32_t lastMotionSeq = 0xFFFFFFFFu;
    int prevIds[VIOLIN_TOUCH_FINGERS] = {-1,-1,-1,-1,-1,-1,-1,-1,-1,-1};
    int prevX[VIOLIN_TOUCH_FINGERS] = {};
    int prevY[VIOLIN_TOUCH_FINGERS] = {};

    static IORegistryEntry *findEventDriver(IORegistryEntry *parent, unsigned depth)
    {
        if (!parent || !depth) return nullptr;
        OSIterator *it = parent->getChildIterator(gIOServicePlane);
        if (!it) return nullptr;
        IORegistryEntry *found = nullptr;
        while (OSObject *child = it->getNextObject()) {
            IORegistryEntry *entry = OSDynamicCast(IORegistryEntry, child);
            if (!entry) continue;
            found = entry->metaCast("IOHIDEventDriver") ? entry : findEventDriver(entry, depth - 1u);
            if (found) break;
        }
        it->release();
        return found;
    }

    static uint32_t readPropU32(IORegistryEntry *entry, const char *key)
    {
        if (!entry) return 0xFFFFFFFFu;
        OSObject *obj = entry->copyProperty(key);
        if (!obj) return 0xFFFFFFFFu;
        OSNumber *num = OSDynamicCast(OSNumber, obj);
        uint32_t val = num ? num->unsigned32BitValue() : 0xFFFFFFFEu;
        obj->release();
        return val;
    }

    static bool appendUsagePair(OSArray *pairs, uint32_t usagePage, uint32_t usage)
    {
        if (!pairs) return false;
        OSDictionary *pair = OSDictionary::withCapacity(2u);
        OSNumber *up = OSNumber::withNumber(static_cast<unsigned long long>(usagePage), 32u);
        OSNumber *u = OSNumber::withNumber(static_cast<unsigned long long>(usage), 32u);
        bool ok = false;
        if (pair && up && u) {
            pair->setObject("DeviceUsagePage", up);
            pair->setObject("DeviceUsage", u);
            ok = pairs->setObject(pair);
        }
        OSSafeReleaseNULL(u);
        OSSafeReleaseNULL(up);
        OSSafeReleaseNULL(pair);
        return ok;
    }

    static void enforceDigitizerProperties(IORegistryEntry *drv)
    {
        if (!drv) return;
        const uint32_t prePage = readPropU32(drv, "PrimaryUsagePage");
        const uint32_t preUsage = readPropU32(drv, "PrimaryUsage");

        drv->setProperty("PrimaryUsagePage", 0x0DULL, 32u);
        drv->setProperty("PrimaryUsage", 0x04ULL, 32u);
        drv->setProperty("Built-In", true);
        drv->setProperty("DisplayIntegrated", true);
        drv->setProperty("DigitizerCollectionDispatch", true);

        /* Replace DeviceUsagePairs with pure Digitizer/Touch Screen (0x0D/0x04) so
         * iPadOS 27 backboardd does not classify this event service as a 1/6 keyboard. */
        OSArray *pairs = OSArray::withCapacity(1u);
        if (pairs && appendUsagePair(pairs, 0x0Du, 0x04u)) {
            drv->setProperty("DeviceUsagePairs", pairs);
        }
        OSSafeReleaseNULL(pairs);

        const uint32_t postPage = readPropU32(drv, "PrimaryUsagePage");
        const uint32_t postUsage = readPropU32(drv, "PrimaryUsage");
        kprintf("[VIOLIN_HID] drv_usage pre=(0x%x/0x%x) post=(0x%x/0x%x)\n",
                prePage, preUsage, postPage, postUsage);
    }

    static void enforceButtonProperties(IORegistryEntry *drv)
    {
        if (!drv) return;
        const uint32_t prePage = readPropU32(drv, "PrimaryUsagePage");
        const uint32_t preUsage = readPropU32(drv, "PrimaryUsage");

        drv->setProperty("PrimaryUsagePage", 0x0CULL, 32u);
        drv->setProperty("PrimaryUsage", 0x01ULL, 32u);
        drv->setProperty("Built-In", true);

        /* Pure Consumer Control (0x0C/0x01) — EXCLUDE 0x01/0x06 Keyboard so iPadOS
         * never hides the on-screen virtual keyboard! */
        OSArray *pairs = OSArray::withCapacity(1u);
        if (pairs && appendUsagePair(pairs, 0x0Cu, 0x01u)) {
            drv->setProperty("DeviceUsagePairs", pairs);
        }
        OSSafeReleaseNULL(pairs);

        const uint32_t postPage = readPropU32(drv, "PrimaryUsagePage");
        const uint32_t postUsage = readPropU32(drv, "PrimaryUsage");
        kprintf("[VIOLIN_BTN_HID] drv_usage pre=(0x%x/0x%x) post=(0x%x/0x%x)\n",
                prePage, preUsage, postPage, postUsage);
    }

    static xring_hid_role_t toCoreRole(Role r)
    {
        return static_cast<xring_hid_role_t>(static_cast<uint8_t>(r));
    }

    static bool isMotionRole(Role r)
    {
        return (r == kRoleMotionAccel) || (r == kRoleMotionGyro) || (r == kRoleMotionOrient);
    }

    static void applyUsagePlan(IORegistryEntry *entry, const xring_hid_role_usage_plan_t &plan, bool isDriver)
    {
        if (!entry) return;
        entry->setProperty("PrimaryUsagePage", static_cast<uint64_t>(plan.primary_page), 32u);
        entry->setProperty("PrimaryUsage", static_cast<uint64_t>(plan.primary_usage), 32u);
        entry->setProperty("Built-In", true);

        OSArray *pairs = OSArray::withCapacity(plan.pair_count > 0u ? plan.pair_count : 1u);
        if (pairs) {
            bool ok = true;
            for (uint32_t i = 0u; i < plan.pair_count && i < 4u && ok; ++i) {
                ok = appendUsagePair(pairs, plan.pairs[i].usage_page, plan.pairs[i].usage);
            }
            if (ok && plan.pair_count > 0u) {
                entry->setProperty("DeviceUsagePairs", pairs);
            }
        }
        OSSafeReleaseNULL(pairs);

        if (isDriver && plan.strip_keyboard_props) {
            entry->removeProperty("Keyboard");
            entry->removeProperty("HIDKeyboardKeysDefined");
        }
    }

    void updatePogoDockedProperties(bool docked, const char *reason)
    {
        pogoDocked = docked;
        xring_hid_role_usage_plan_t plan = {};
        if (xring_hid_compute_usage_plan(XRING_HID_ROLE_POGO, eventDriverFound, docked, &plan) == 0) {
            applyUsagePlan(this, plan, false);
            if (cachedEventDriver) {
                IORegistryEntry *iface = cachedEventDriver->copyParentEntry(gIOServicePlane);
                if (iface && iface != this) {
                    applyUsagePlan(iface, plan, false);
                }
                OSSafeReleaseNULL(iface);
                applyUsagePlan(cachedEventDriver, plan, true);
            }
        }
        kprintf("[VIOLIN_POGO_HID] docked=%u kbd_pair=%u (%s)\n",
                docked ? 1u : 0u, docked ? 1u : 0u, reason ? reason : "update");
    }

    bool ensureEventDriver()
    {
        if (!eventDriverFound) {
            IORegistryEntry *drv = findEventDriver(this, 4u);
            if (drv) {
                eventDriverFound = true;
                cachedEventDriver = drv;
                IORegistryEntry *iface = drv->copyParentEntry(gIOServicePlane);
                if (role == kRoleButtons) {
                    enforceButtonProperties(drv);
                    violin_btn_hid_stage = 5u;
                } else if (role == kRolePogoKbdPointer) {
                    const uint32_t prePage = readPropU32(drv, "PrimaryUsagePage");
                    const uint32_t preUsage = readPropU32(drv, "PrimaryUsage");
                    xring_hid_role_usage_plan_t plan = {};
                    if (xring_hid_compute_usage_plan(XRING_HID_ROLE_POGO, true, pogoDocked, &plan) == 0) {
                        applyUsagePlan(this, plan, false);
                        if (iface && iface != this) {
                            applyUsagePlan(iface, plan, false);
                        }
                        applyUsagePlan(drv, plan, true);
                    }
                    violin_pogo_hid_stage = 5u;
                    kprintf("[VIOLIN_POGO_HID] drv_usage pre=(0x%x/0x%x) post=(0x%x/0x%x) docked=%u\n",
                            prePage, preUsage,
                            readPropU32(drv, "PrimaryUsagePage"),
                            readPropU32(drv, "PrimaryUsage"),
                            pogoDocked ? 1u : 0u);
                } else if (isMotionRole(role)) {
                    xring_hid_role_usage_plan_t plan = {};
                    if (xring_hid_compute_usage_plan(toCoreRole(role), true, false, &plan) == 0) {
                        applyUsagePlan(this, plan, false);
                        if (iface && iface != this) {
                            applyUsagePlan(iface, plan, false);
                        }
                        applyUsagePlan(drv, plan, true);
                    }
                    violin_edge::install(drv);
                    const uint32_t mBit = 1u << (static_cast<uint32_t>(role) - static_cast<uint32_t>(kRoleMotionAccel));
                    const uint32_t mMask = __atomic_or_fetch(&gMotionMatchedMask, mBit, __ATOMIC_ACQ_REL);
                    if ((mMask & 0x7u) == 0x7u) {
                        __atomic_store_n(&violin_motion_hid_stage, 5u, __ATOMIC_RELEASE);
                    } else if (__atomic_load_n(&violin_motion_hid_stage, __ATOMIC_ACQUIRE) < 4u) {
                        __atomic_store_n(&violin_motion_hid_stage, 4u, __ATOMIC_RELEASE);
                    }
                    kprintf("[VIOLIN_MOTION_HID] matched role=%u %s page=0x%x usage=0x%x\n",
                            static_cast<unsigned>(role),
                            drv->getMetaClass() ? drv->getMetaClass()->getClassName() : "<unknown>",
                            readPropU32(drv, "PrimaryUsagePage"),
                            readPropU32(drv, "PrimaryUsage"));
                } else {
                    violin_hid_driver_found = 1u;
                    enforceDigitizerProperties(drv);
                    violin_edge::install(drv);
                }
                OSSafeReleaseNULL(iface);
            }
        }
        return eventDriverFound;
    }

    IOReturn dispatchRawReport(const unsigned char *bytes, size_t len)
    {
        IOBufferMemoryDescriptor *buf = IOBufferMemoryDescriptor::withBytes(bytes, len, kIODirectionNone);
        IOReturn rc = buf ? handleReport(buf, 0u, 0u) : kIOReturnNoMemory;
        OSSafeReleaseNULL(buf);
        uint32_t n = __atomic_add_fetch(&violin_pogo_hid_reports, 1u, __ATOMIC_RELAXED);
        if (n <= 12u || rc != kIOReturnSuccess) {
            kprintf("[VIOLIN_POGO_HID] report #%u id=%u len=%u rc=0x%x docked=%u\n",
                    n, static_cast<unsigned>(bytes[0]), static_cast<unsigned>(len),
                    static_cast<unsigned>(rc), pogoDocked ? 1u : 0u);
        }
        return rc;
    }

    static void pogoNotify(void *ctx)
    {
        auto *self = static_cast<ViolinHidInput *>(ctx);
        if (self && self->inputLoop) {
            self->inputLoop->runAction(&ViolinHidInput::pogoAction, self);
        }
    }

    static IOReturn pogoAction(OSObject *owner, void *, void *, void *, void *)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (self) self->pogoDrain();
        return kIOReturnSuccess;
    }

    void pogoDrain()
    {
        if (!ensureEventDriver()) return;
        violin_pogo_queue::QueuedEvent ev = {};
        while (violin_pogo_queue::popEvent(&ev)) {
            if (ev.kind == violin_pogo_queue::kEvtSetDocked) {
                if (ev.docked) {
                    if (!pogoDocked) {
                        updatePogoDockedProperties(true, "set_docked");
                    }
                } else {
                    /* Undock: send all-keys-up, consumer-up & buttons-up before stripping 0x01/0x06 */
                    if (pogoDocked || pogoKbdActive) {
                        static const unsigned char kAllKeysUp[9] = { 1u, 0u, 0u, 0u, 0u, 0u, 0u, 0u, 0u };
                        (void)dispatchRawReport(kAllKeysUp, sizeof(kAllKeysUp));
                        pogoKbdActive = false;
                    }
                    if (pogoConsumerActive) {
                        static const unsigned char kAllConsUp[5] = { 2u, 0u, 0u, 0u, 0u };
                        (void)dispatchRawReport(kAllConsUp, sizeof(kAllConsUp));
                        pogoConsumerActive = false;
                    }
                    if (pogoDocked || pogoButtonsActive) {
                        static const unsigned char kAllBtnsUp[8] = { 4u, 0u, 0u, 0u, 0u, 0u, 0u, 0u };
                        (void)dispatchRawReport(kAllBtnsUp, sizeof(kAllBtnsUp));
                        pogoButtonsActive = false;
                    }
                    if (pogoDocked) {
                        updatePogoDockedProperties(false, "undock");
                    }
                }
            } else if (ev.kind == violin_pogo_queue::kEvtKeyboard && ev.len == 9u) {
                bool anyKey = (ev.bytes[1] != 0u);
                for (unsigned i = 3u; i < 9u && !anyKey; ++i) {
                    anyKey = (ev.bytes[i] != 0u);
                }
                if (!pogoDocked) {
                    updatePogoDockedProperties(true, "kbd_report");
                }
                pogoKbdActive = anyKey;
                (void)dispatchRawReport(ev.bytes, 9u);
            } else if (ev.kind == violin_pogo_queue::kEvtConsumer && ev.len == 5u) {
                pogoConsumerActive = (ev.bytes[1] != 0u || ev.bytes[2] != 0u ||
                                      ev.bytes[3] != 0u || ev.bytes[4] != 0u);
                (void)dispatchRawReport(ev.bytes, 5u);
            } else if (ev.kind == violin_pogo_queue::kEvtPointer && ev.len == 8u) {
                pogoButtonsActive = ((ev.bytes[1] & 0x1Fu) != 0u);
                (void)dispatchRawReport(ev.bytes, 8u);
            }
        }
    }

    static void buttonsNotify(void *ctx)
    {
        auto *self = static_cast<ViolinHidInput *>(ctx);
        if (self && self->inputLoop) {
            self->inputLoop->runAction(&ViolinHidInput::buttonsAction, self);
        }
    }

    static IOReturn buttonsAction(OSObject *owner, void *, void *, void *, void *)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (self) self->buttonsSend();
        return kIOReturnSuccess;
    }

    void buttonsSend()
    {
        if (!ensureEventDriver()) return;
        const uint8_t mask = static_cast<uint8_t>(__atomic_load_n(&gButtonMask, __ATOMIC_ACQUIRE) & 0x0Fu);
        if (mask == lastButtonMask && violin_btn_hid_reports > 0u) return;
        lastButtonMask = mask;
        unsigned char report[2] = { 2u, mask };
        IOBufferMemoryDescriptor *buf = IOBufferMemoryDescriptor::withBytes(report, sizeof(report), kIODirectionNone);
        IOReturn rc = buf ? handleReport(buf, 0u, 0u) : kIOReturnNoMemory;
        OSSafeReleaseNULL(buf);
        uint32_t n = __atomic_add_fetch(&violin_btn_hid_reports, 1u, __ATOMIC_RELAXED);
        if (n <= 12u || rc != kIOReturnSuccess) {
            kprintf("[VIOLIN_BTN_HID] report #%u mask=0x%x rc=0x%x\n",
                    n, static_cast<unsigned>(mask), static_cast<unsigned>(rc));
        }
    }

    static void touchNotify(void *ctx)
    {
        auto *self = static_cast<ViolinHidInput *>(ctx);
        if (self && self->inputLoop) {
            self->inputLoop->runAction(&ViolinHidInput::touchAction, self);
        }
    }

    static IOReturn touchAction(OSObject *owner, void *, void *, void *, void *)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (self) self->touchSend();
        return kIOReturnSuccess;
    }

    void touchSend()
    {
        if (!ensureEventDriver()) return;
        uint32_t before = violin_touch_seq;
        if ((before & 1u) || before == lastSeq) return;
        __asm__ volatile("dmb ish" ::: "memory");
        unsigned count = violin_touch_count;
        if (count > VIOLIN_TOUCH_FINGERS) count = VIOLIN_TOUCH_FINGERS;
        int ids[VIOLIN_TOUCH_FINGERS], xs[VIOLIN_TOUCH_FINGERS], ys[VIOLIN_TOUCH_FINGERS];
        for (unsigned i = 0u; i < count; ++i) {
            ids[i] = violin_touch_ids[i];
            xs[i] = violin_touch_xs[i];
            ys[i] = violin_touch_ys[i];
        }
        __asm__ volatile("dmb ish" ::: "memory");
        if (violin_touch_seq != before) return;
        lastSeq = before;

        unsigned char report[1 + VIOLIN_TOUCH_FINGERS * 6 + 1] = {3};
        unsigned slot = 0u;
        int nextIds[VIOLIN_TOUCH_FINGERS], nextX[VIOLIN_TOUCH_FINGERS], nextY[VIOLIN_TOUCH_FINGERS];
        for (unsigned i = 0u; i < count && slot < VIOLIN_TOUCH_FINGERS; ++i, ++slot) {
            int x = xs[i]; if (x < 0) x = 0; if (x > 32767) x = 32767;
            int y = ys[i]; if (y < 0) y = 0; if (y > 32767) y = 32767;
            unsigned char *f = report + 1u + slot * 6u;
            f[0] = 3u; /* Tip Switch | Touch Valid */
            f[1] = static_cast<unsigned char>(ids[i] & 0xFF);
            f[2] = static_cast<unsigned char>(x & 0xFF);
            f[3] = static_cast<unsigned char>((x >> 8) & 0xFF);
            f[4] = static_cast<unsigned char>(y & 0xFF);
            f[5] = static_cast<unsigned char>((y >> 8) & 0xFF);
            nextIds[slot] = ids[i];
            nextX[slot] = x;
            nextY[slot] = y;
        }
        const unsigned downCount = slot;
        for (unsigned j = 0u; j < VIOLIN_TOUCH_FINGERS; ++j) {
            const int id = prevIds[j];
            if (id < 0) continue;
            bool kept = false;
            for (unsigned i = 0u; i < downCount && !kept; ++i) {
                kept = ((ids[i] & 0xFF) == (id & 0xFF));
            }
            if (kept || slot >= VIOLIN_TOUCH_FINGERS) continue;
            unsigned char *f = report + 1u + slot * 6u;
            f[0] = 2u; /* Tip Up | Touch Valid */
            f[1] = static_cast<unsigned char>(id & 0xFF);
            f[2] = static_cast<unsigned char>(prevX[j] & 0xFF);
            f[3] = static_cast<unsigned char>((prevX[j] >> 8) & 0xFF);
            f[4] = static_cast<unsigned char>(prevY[j] & 0xFF);
            f[5] = static_cast<unsigned char>((prevY[j] >> 8) & 0xFF);
            ++slot;
        }
        for (unsigned j = 0u; j < VIOLIN_TOUCH_FINGERS; ++j) {
            prevIds[j] = (j < downCount) ? nextIds[j] : -1;
            if (j < downCount) { prevX[j] = nextX[j]; prevY[j] = nextY[j]; }
        }
        if (slot == 0u) return;
        report[1u + VIOLIN_TOUCH_FINGERS * 6u] = static_cast<unsigned char>(slot);
        IOBufferMemoryDescriptor *buf = IOBufferMemoryDescriptor::withBytes(report, sizeof(report), kIODirectionNone);
        IOReturn rc = buf ? handleReport(buf, 0u, 0u) : kIOReturnNoMemory;
        OSSafeReleaseNULL(buf);
        uint32_t n = __atomic_add_fetch(&violin_touch_hid_reports, 1u, __ATOMIC_RELAXED);
        if (n <= 8u || rc != kIOReturnSuccess) {
            kprintf("[VIOLIN_HID] report #%u slots=%u rc=0x%x edge=(%u,%u,%u)\n",
                    n, slot, static_cast<unsigned>(rc),
                    violin_hid_edge_stats[0], violin_hid_edge_stats[1], violin_hid_edge_stats[2]);
        }
    }

    static void motionNotify(void *ctx)
    {
        auto *self = static_cast<ViolinHidInput *>(ctx);
        if (self && self->inputLoop) {
            self->inputLoop->runAction(&ViolinHidInput::motionAction, self);
        }
    }

    static IOReturn motionAction(OSObject *owner, void *, void *, void *, void *)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (self) self->handleMotionNotify();
        return kIOReturnSuccess;
    }

    static void motionStateNotify(void *ctx)
    {
        auto *self = static_cast<ViolinHidInput *>(ctx);
        if (self && self->inputLoop) {
            self->inputLoop->runAction(&ViolinHidInput::motionStateAction, self);
        }
    }

    static IOReturn motionStateAction(OSObject *owner, void *, void *, void *, void *)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (self) self->handleMotionStateSync();
        return kIOReturnSuccess;
    }

    void handleMotionNotify()
    {
        if (!isMotionRole(role) || !ensureEventDriver()) return;
        motionSend(false);
        if (pollTimer) {
            if (__atomic_load_n(&violin_motion_state::gActive, __ATOMIC_ACQUIRE) != 0u) {
                pollTimer->setTimeoutMS(XRING_HID_MOTION_ACTIVE_POLL_MS);
            } else {
                pollTimer->cancelTimeout();
            }
        }
    }

    void handleMotionStateSync()
    {
        if (!isMotionRole(role)) return;
        if (!eventDriverFound) return; /* Preserve 200 ms matching poll until IOHIDEventDriver attaches */
        if (__atomic_load_n(&violin_motion_state::gActive, __ATOMIC_ACQUIRE) != 0u) {
            motionSend(true);
            if (pollTimer) {
                pollTimer->setTimeoutMS(XRING_HID_MOTION_ACTIVE_POLL_MS);
            }
        } else {
            if (pollTimer) {
                pollTimer->cancelTimeout();
            }
        }
    }

    void motionSend(bool force)
    {
        if (!isMotionRole(role) || !ensureEventDriver()) return;
        violin_motion_state::Snapshot snap = {};
        uint32_t seq = 0u;
        if (!violin_motion_state::readLatest(snap, seq)) return;
        const bool hasSample = (__atomic_load_n(&violin_motion_state::gHasSample, __ATOMIC_ACQUIRE) != 0u);
        const bool active    = (__atomic_load_n(&violin_motion_state::gActive, __ATOMIC_ACQUIRE) != 0u);
        if (!xring_motion_should_emit_on_notify(true, force, active, hasSample, seq, lastMotionSeq)) {
            return;
        }
        lastMotionSeq = seq;
        uint8_t report[XRING_HID_ORIENT_CM_REPORT_BYTES] = {};
        size_t reportLen = XRING_HID_MOTION_REPORT_BYTES;
        int encRc = -1;
        if (role == kRoleMotionAccel) {
            encRc = xring_imu_hid_encode_accel_report(report, snap.ax_mg, snap.ay_mg, snap.az_mg);
            reportLen = XRING_HID_MOTION_REPORT_BYTES;
        } else if (role == kRoleMotionGyro) {
            encRc = xring_imu_hid_encode_gyro_report(report, snap.gx_ddps, snap.gy_ddps, snap.gz_ddps);
            reportLen = XRING_HID_MOTION_REPORT_BYTES;
        } else if (role == kRoleMotionOrient) {
            encRc = xring_imu_build_orient_report(report, snap.cm_orient,
                                                  snap.tilt_x_ddeg, snap.tilt_y_ddeg, snap.tilt_z_ddeg);
            reportLen = XRING_HID_ORIENT_CM_REPORT_BYTES;
        }
        if (encRc != 0) return;
        IOBufferMemoryDescriptor *buf = IOBufferMemoryDescriptor::withBytes(report, reportLen, kIODirectionNone);
        IOReturn rc = buf ? handleReport(buf, 0u, 0u) : kIOReturnNoMemory;
        OSSafeReleaseNULL(buf);
        uint32_t n = __atomic_add_fetch(&violin_motion_hid_reports, 1u, __ATOMIC_RELAXED);
        if (n <= 12u || rc != kIOReturnSuccess) {
            kprintf("[VIOLIN_MOTION_HID] report #%u role=%u len=%u cm=0x%x rc=0x%x ts_attached=%u\n",
                    n, static_cast<unsigned>(role), static_cast<unsigned>(reportLen),
                    static_cast<unsigned>(xring_imu_cm_usage_from_orient(snap.cm_orient)),
                    static_cast<unsigned>(rc),
                    __atomic_load_n(&violin_motion_hid_timesync_attached, __ATOMIC_RELAXED));
        }
    }

    static void tick(OSObject *owner, IOTimerEventSource *src)
    {
        auto *self = OSDynamicCast(ViolinHidInput, owner);
        if (!self) return;
        if (!self->ensureEventDriver()) {
            if (!self->deferredFlushed) {
                self->deferredFlushed = true;
                kprintf("[VIOLIN_HID] flushing deferred matches for IOHIDEventDriver\n");
                IOService::startDeferredMatches();
            }
            const uint32_t retryMs = (isMotionRole(self->role) || self->role == kRolePogoKbdPointer) ? 200u : 500u;
            src->setTimeoutMS(retryMs);
            return;
        }
        if (self->role == kRolePogoKbdPointer) {
            self->pogoDrain();
            src->setTimeoutMS(1000u);
            return;
        }
        if (isMotionRole(self->role)) {
            const bool active    = (__atomic_load_n(&violin_motion_state::gActive, __ATOMIC_ACQUIRE) != 0u);
            const bool hasSample = (__atomic_load_n(&violin_motion_state::gHasSample, __ATOMIC_ACQUIRE) != 0u);
            const uint32_t curSeq = __atomic_load_n(&violin_motion_state::gSeq, __ATOMIC_ACQUIRE);
            const xring_motion_tick_decision_t dec = xring_motion_eval_tick(
                true, active, hasSample, curSeq, self->lastMotionSeq);
            if (dec.send_report) {
                self->motionSend(active);
            }
            if (dec.next_timeout_ms > 0u) {
                src->setTimeoutMS(dec.next_timeout_ms);
            }
            return;
        }
        if (self->role == kRoleButtons) {
            if (self->selftestEnabled && violin_btn_selftest_done == 0u) {
                /* Safe Volume+ / Volume- press-release cycle (never Power!) to verify Consumer HID path in QEMU */
                static const uint8_t kSeq[4] = { 0x04u, 0x00u, 0x08u, 0x00u };
                if (self->selftestStep < 4u) {
                    violin_buttons_publish(kSeq[self->selftestStep++]);
                    src->setTimeoutMS(50u);
                    return;
                }
                violin_btn_selftest_done = 1u;
                kprintf("[VIOLIN_BTN_HID] SELFTEST PASS reports=%u\n", violin_btn_hid_reports);
            }
            src->setTimeoutMS(1000u);
            return;
        }
        if (self->selftestEnabled && violin_hid_selftest_done == 0u) {
            /* Inject a 6-step synthetic bottom-edge swipe up to verify full PAC path in QEMU */
            static const int kYs[6] = {32600, 31500, 29000, 25000, 20000, 14000};
            if (self->selftestStep < 6u) {
                int id = 1, x = 16384, y = kYs[self->selftestStep++];
                violin_touch_publish_contacts(1u, &id, &x, &y);
                src->setTimeoutMS(50u);
                return;
            } else {
                violin_touch_publish_contacts(0u, nullptr, nullptr, nullptr);
                violin_hid_selftest_done = 1u;
                kprintf("[VIOLIN_HID] SELFTEST PASS reports=%u edge_install=%u edge_stats=(%u,%u,%u,%u)\n",
                        violin_touch_hid_reports, violin_hid_edge_install[0],
                        violin_hid_edge_stats[0], violin_hid_edge_stats[1],
                        violin_hid_edge_stats[2], violin_hid_edge_stats[3]);
            }
        }
        src->setTimeoutMS(1000u);
    }

public:
    void setRole(Role r) { role = r; }
    void setButtonOnly(bool enable) { role = enable ? kRoleButtons : kRoleTouchScreen; }
    void notifyButtons() { buttonsNotify(this); }
    void notifyPogo() { pogoNotify(this); }
    void notifyMotion() { motionNotify(this); }
    void notifyMotionStateChange() { motionStateNotify(this); }
    IOWorkLoop *getWorkLoop() const override { return inputLoop; }

    OSString *newTransportString() const override
    {
        if (isMotionRole(role)) return OSString::withCString("SPU");
        if (role == kRolePogoKbdPointer) return OSString::withCString("I2C");
        if (role == kRoleButtons) return OSString::withCString("SPMI");
        return OSString::withCString("SPI");
    }

    OSString *newProductString() const override
    {
        if (role == kRoleMotionAccel) return OSString::withCString("Violin Motion Accelerometer");
        if (role == kRoleMotionGyro) return OSString::withCString("Violin Motion Gyrometer");
        if (role == kRoleMotionOrient) return OSString::withCString("Violin Device Orientation");
        if (role == kRolePogoKbdPointer) return OSString::withCString("Violin Nanosic Pogo Keyboard");
        if (role == kRoleButtons) return OSString::withCString("Violin PMIC Buttons");
        return OSString::withCString("Violin NVT-36536 Touch");
    }

    IOReturn newReportDescriptor(IOMemoryDescriptor **out) const override
    {
        if (!out) return kIOReturnBadArgument;
        if (role == kRolePogoKbdPointer) {
            *out = IOBufferMemoryDescriptor::withBytes(kPogoDescriptor, sizeof(kPogoDescriptor), kIODirectionNone);
            return *out ? kIOReturnSuccess : kIOReturnNoMemory;
        }
        if (role == kRoleButtons) {
            *out = IOBufferMemoryDescriptor::withBytes(kButtonsDescriptor, sizeof(kButtonsDescriptor), kIODirectionNone);
            return *out ? kIOReturnSuccess : kIOReturnNoMemory;
        }
        if (role == kRoleMotionAccel) {
            *out = IOBufferMemoryDescriptor::withBytes(XRING_HID_DESC_MOTION_ACCEL, sizeof(XRING_HID_DESC_MOTION_ACCEL), kIODirectionNone);
            return *out ? kIOReturnSuccess : kIOReturnNoMemory;
        }
        if (role == kRoleMotionGyro) {
            *out = IOBufferMemoryDescriptor::withBytes(XRING_HID_DESC_MOTION_GYRO, sizeof(XRING_HID_DESC_MOTION_GYRO), kIODirectionNone);
            return *out ? kIOReturnSuccess : kIOReturnNoMemory;
        }
        if (role == kRoleMotionOrient) {
            *out = IOBufferMemoryDescriptor::withBytes(XRING_HID_DESC_MOTION_ORIENT, sizeof(XRING_HID_DESC_MOTION_ORIENT), kIODirectionNone);
            return *out ? kIOReturnSuccess : kIOReturnNoMemory;
        }
        /* Put Touch Screen (0x0D/0x04) FIRST so IOHIDDevice & IOHIDInterface publish
         * PrimaryUsagePage=0x0D / PrimaryUsage=0x04; keep kKeyboardDescriptor second
         * only so 24A446 IOHIDEventDriver's built-in personality matches IOHIDInterface. */
        unsigned char combined[sizeof(kTouchDescriptor) + sizeof(kKeyboardDescriptor)];
        memcpy(combined, kTouchDescriptor, sizeof(kTouchDescriptor));
        memcpy(combined + sizeof(kTouchDescriptor), kKeyboardDescriptor, sizeof(kKeyboardDescriptor));
        *out = IOBufferMemoryDescriptor::withBytes(combined, sizeof(combined), kIODirectionNone);
        return *out ? kIOReturnSuccess : kIOReturnNoMemory;
    }

    bool start(IOService *provider) override
    {
        inputLoop = IOWorkLoop::workLoop();
        if (!inputLoop) return false;
        if (!setProperty("HIDDefaultBehavior", true)) return false;
        setProperty("Built-In", true);
        if (role == kRoleTouchScreen) {
            setProperty("DisplayIntegrated", true);
            setProperty("DigitizerCollectionDispatch", true);
            setProperty("ReportInterval", 8333ULL, 32u);
        } else if (role == kRolePogoKbdPointer) {
            setProperty("ReportInterval", 4000ULL, 32u);
        } else if (isMotionRole(role)) {
            setProperty("ReportInterval", 10000ULL, 32u);
        }

        unsigned st = 0u;
        if (role == kRoleButtons) {
            selftestEnabled = PE_parse_boot_argn("violin-btn-selftest", &st, sizeof(st)) && st == 1u;
        } else if (role == kRoleTouchScreen) {
            selftestEnabled = PE_parse_boot_argn("violin-hid-selftest", &st, sizeof(st)) && st == 1u;
        }

        if (!IOHIDDevice::start(provider)) return false;
        /*
         * CRITICAL (sensors@1.2): Do NOT strip {0x01, 0x06} from `this` inside start()!
         * IOHIDInterface::matchPropertyTable() delegates directly to provider->matchPropertyTable()
         * (this). Keeping {0x01, 0x06} intact here lets IOHIDEventDriver match Pogo and all 3 Motion
         * roles identically to Touch & PMIC Buttons; ensureEventDriver() then strips {0x01, 0x06}
         * from this, IOHIDInterface, and IOHIDEventDriver immediately after attachment.
         */
        const char *tag = isMotionRole(role)            ? "VIOLIN_MOTION_HID"
                        : (role == kRolePogoKbdPointer) ? "VIOLIN_POGO_HID"
                        : (role == kRoleButtons)        ? "VIOLIN_BTN_HID"
                                                        : "VIOLIN_HID";
        kprintf("[%s] dev_usage page=0x%x usage=0x%x\n",
                tag, readPropU32(this, "PrimaryUsagePage"), readPropU32(this, "PrimaryUsage"));
        pollTimer = IOTimerEventSource::timerEventSource(this, &ViolinHidInput::tick);
        if (!pollTimer || inputLoop->addEventSource(pollTimer) != kIOReturnSuccess) {
            OSSafeReleaseNULL(pollTimer);
            IOHIDDevice::stop(provider);
            return false;
        }
        if (role == kRoleTouchScreen) {
            violin_touch_set_sink(&ViolinHidInput::touchNotify, this);
        }
        const uint32_t initPollMs = (isMotionRole(role) || role == kRolePogoKbdPointer) ? 200u : 500u;
        pollTimer->setTimeoutMS(initPollMs);
        return true;
    }

    void stop(IOService *provider) override
    {
        if (role == kRoleTouchScreen) {
            violin_touch_set_sink(nullptr, nullptr);
        }
        cachedEventDriver = nullptr;
        if (pollTimer) {
            pollTimer->cancelTimeout();
            if (inputLoop) inputLoop->removeEventSource(pollTimer);
            OSSafeReleaseNULL(pollTimer);
        }
        IOHIDDevice::stop(provider);
    }

    void free() override
    {
        OSSafeReleaseNULL(inputLoop);
        IOHIDDevice::free();
    }
};

OSDefineMetaClassAndStructors(ViolinHidInput, IOHIDDevice)

extern "C" {
void violin_hid_input_static_init(void) __asm__("__GLOBAL__sub_I_ViolinHidInput.cpp");

static IOService *gViolinHidDev = nullptr;
static ViolinHidInput *gViolinBtnHidDev = nullptr;
static ViolinHidInput *gViolinPogoHidDev = nullptr;
static ViolinHidInput *gViolinMotionAccelDev = nullptr;
static ViolinHidInput *gViolinMotionGyroDev = nullptr;
static ViolinHidInput *gViolinMotionOrientDev = nullptr;

void violin_buttons_publish(uint8_t mask)
{
    __atomic_store_n(&gButtonMask, static_cast<uint32_t>(mask & 0x0Fu), __ATOMIC_RELEASE);
    ViolinHidInput *btn = __atomic_load_n(&gViolinBtnHidDev, __ATOMIC_ACQUIRE);
    if (btn != nullptr) {
        btn->notifyButtons();
    }
}

void violin_pogo_set_docked(bool docked)
{
    violin_pogo_queue::QueuedEvent ev = {};
    ev.kind = violin_pogo_queue::kEvtSetDocked;
    ev.len = 0u;
    ev.docked = docked;
    violin_pogo_queue::pushEvent(ev);
    ViolinHidInput *pogo = __atomic_load_n(&gViolinPogoHidDev, __ATOMIC_ACQUIRE);
    if (pogo != nullptr) {
        pogo->notifyPogo();
    }
}

void violin_pogo_publish_keyboard(uint8_t modifiers, const uint8_t keys6[6])
{
    violin_pogo_queue::QueuedEvent ev = {};
    ev.kind = violin_pogo_queue::kEvtKeyboard;
    ev.len = 9u;
    ev.bytes[0] = 1u;
    ev.bytes[1] = modifiers;
    ev.bytes[2] = 0u;
    if (keys6 != nullptr) {
        for (unsigned i = 0u; i < 6u; ++i) {
            ev.bytes[3u + i] = keys6[i];
        }
    }
    violin_pogo_queue::pushEvent(ev);
    ViolinHidInput *pogo = __atomic_load_n(&gViolinPogoHidDev, __ATOMIC_ACQUIRE);
    if (pogo != nullptr) {
        pogo->notifyPogo();
    }
}

void violin_pogo_publish_consumer(uint16_t usage0, uint16_t usage1)
{
    violin_pogo_queue::QueuedEvent ev = {};
    ev.kind = violin_pogo_queue::kEvtConsumer;
    ev.len = 5u;
    ev.bytes[0] = 2u;
    ev.bytes[1] = static_cast<unsigned char>(usage0 & 0xFFu);
    ev.bytes[2] = static_cast<unsigned char>((usage0 >> 8u) & 0xFFu);
    ev.bytes[3] = static_cast<unsigned char>(usage1 & 0xFFu);
    ev.bytes[4] = static_cast<unsigned char>((usage1 >> 8u) & 0xFFu);
    violin_pogo_queue::pushEvent(ev);
    ViolinHidInput *pogo = __atomic_load_n(&gViolinPogoHidDev, __ATOMIC_ACQUIRE);
    if (pogo != nullptr) {
        pogo->notifyPogo();
    }
}

void violin_pogo_publish_pointer(uint8_t buttons, int16_t dx, int16_t dy, int8_t wheel_v, int8_t wheel_h)
{
    uint16_t udx = static_cast<uint16_t>(dx);
    uint16_t udy = static_cast<uint16_t>(dy);
    violin_pogo_queue::QueuedEvent ev = {};
    ev.kind = violin_pogo_queue::kEvtPointer;
    ev.len = 8u;
    ev.bytes[0] = 4u;
    ev.bytes[1] = static_cast<unsigned char>(buttons & 0x1Fu);
    ev.bytes[2] = static_cast<unsigned char>(udx & 0xFFu);
    ev.bytes[3] = static_cast<unsigned char>((udx >> 8u) & 0xFFu);
    ev.bytes[4] = static_cast<unsigned char>(udy & 0xFFu);
    ev.bytes[5] = static_cast<unsigned char>((udy >> 8u) & 0xFFu);
    ev.bytes[6] = static_cast<unsigned char>(static_cast<uint8_t>(wheel_v));
    ev.bytes[7] = static_cast<unsigned char>(static_cast<uint8_t>(wheel_h));
    violin_pogo_queue::pushEvent(ev);
    ViolinHidInput *pogo = __atomic_load_n(&gViolinPogoHidDev, __ATOMIC_ACQUIRE);
    if (pogo != nullptr) {
        pogo->notifyPogo();
    }
}

void violin_hid_input_init(IOService *nub)
{
    if (gViolinHidDev != nullptr) return;
    unsigned en = 1u;
    PE_parse_boot_argn("violin-hid", &en, sizeof(en));
    if (en == 0u) {
        kprintf("[VIOLIN_HID] disabled by boot-arg violin-hid=0\n");
        return;
    }

    violin_hid_stage = 1u;
    OSReturn fRc = OSKextLoadKextWithIdentifier("com.apple.iokit.IOHIDFamily");
    OSReturn dRc = OSKextLoadKextWithIdentifier("com.apple.iokit.IOHIDEventDriver");
    kprintf("[VIOLIN_HID] kext_load IOHIDFamily=0x%x IOHIDEventDriver=0x%x\n",
            static_cast<unsigned>(fRc), static_cast<unsigned>(dRc));
    if (fRc != kOSReturnSuccess) return;

    violin_hid_stage = 2u;
    void *loadHandle = OSMetaClass::preModLoad("com.apple.iokit.IOHIDFamily");
    if (!loadHandle) {
        kprintf("[VIOLIN_HID] FAIL: preModLoad NULL\n");
        return;
    }
    violin_hid_input_static_init();
    OSReturn postRc = OSMetaClass::postModLoad(loadHandle);
    kprintf("[VIOLIN_HID] metaclass postModLoad rc=0x%x\n", static_cast<unsigned>(postRc));
    if (postRc != kOSReturnSuccess) return;

    violin_hid_stage = 3u;
    IOService *prov = nub ? nub : IOService::getPlatform();
    if (!prov) return;
    auto *dev = new ViolinHidInput;
    if (!dev || !dev->init() || !dev->attach(prov) || !dev->start(prov)) {
        kprintf("[VIOLIN_HID] FAIL: alloc/attach/start failed dev=%p\n", dev);
        if (dev) { dev->detach(prov); dev->release(); }
        return;
    }
    dev->registerService();
    gViolinHidDev = dev;
    violin_hid_stage = 4u;
    kprintf("[VIOLIN_HID] PASS: ViolinHidInput registered (%p) on %s\n",
            dev, prov->getName() ? prov->getName() : "<nub>");

    /* Stage-8D: Register second button-only Consumer Control instance (0x0C/0x01) */
    violin_btn_hid_stage = 1u;
    auto *btnDev = new ViolinHidInput;
    if (btnDev) {
        btnDev->setRole(ViolinHidInput::kRoleButtons);
        if (btnDev->init() && btnDev->attach(prov) && btnDev->start(prov)) {
            btnDev->registerService();
            __atomic_store_n(&gViolinBtnHidDev, btnDev, __ATOMIC_RELEASE);
            violin_btn_hid_stage = 4u;
            kprintf("[VIOLIN_BTN_HID] PASS: ViolinHidInput buttons registered (%p) on %s\n",
                    btnDev, prov->getName() ? prov->getName() : "<nub>");
        } else {
            btnDev->detach(prov);
            btnDev->release();
            kprintf("[VIOLIN_BTN_HID] FAIL: buttons attach/start failed\n");
        }
    }

    /* Plan E Track E1: Register 3rd Pogo Keyboard/Consumer/Pointer instance (0 extra PAC vtables) */
    violin_pogo_hid_stage = 1u;
    auto *pogoDev = new ViolinHidInput;
    if (pogoDev) {
        pogoDev->setRole(ViolinHidInput::kRolePogoKbdPointer);
        if (pogoDev->init() && pogoDev->attach(prov) && pogoDev->start(prov)) {
            pogoDev->registerService();
            __atomic_store_n(&gViolinPogoHidDev, pogoDev, __ATOMIC_RELEASE);
            violin_pogo_hid_stage = 4u;
            kprintf("[VIOLIN_POGO_HID] PASS: ViolinHidInput pogo registered (%p) on %s\n",
                    pogoDev, prov->getName() ? prov->getName() : "<nub>");
        } else {
            pogoDev->detach(prov);
            pogoDev->release();
            kprintf("[VIOLIN_POGO_HID] FAIL: pogo attach/start failed\n");
        }
    }

    /* Stage 1 Auto-Rotation: Register 3 Motion HID instances (0 extra PAC vtables) */
    violin_motion_hid_stage = 1u;
    struct { ViolinHidInput::Role role; ViolinHidInput **slot; const char *label; } kMotionSpecs[3] = {
        { ViolinHidInput::kRoleMotionAccel,  &gViolinMotionAccelDev,  "accel"  },
        { ViolinHidInput::kRoleMotionGyro,   &gViolinMotionGyroDev,   "gyro"   },
        { ViolinHidInput::kRoleMotionOrient, &gViolinMotionOrientDev, "orient" },
    };
    unsigned motionOk = 0u;
    for (unsigned i = 0u; i < 3u; ++i) {
        auto *mDev = new ViolinHidInput;
        if (mDev) {
            mDev->setRole(kMotionSpecs[i].role);
            if (mDev->init() && mDev->attach(prov) && mDev->start(prov)) {
                mDev->registerService();
                __atomic_store_n(kMotionSpecs[i].slot, mDev, __ATOMIC_RELEASE);
                ++motionOk;
                kprintf("[VIOLIN_MOTION_HID] PASS: %s registered (%p) on %s\n",
                        kMotionSpecs[i].label, mDev, prov->getName() ? prov->getName() : "<nub>");
            } else {
                mDev->detach(prov);
                mDev->release();
                kprintf("[VIOLIN_MOTION_HID] FAIL: %s attach/start failed\n", kMotionSpecs[i].label);
            }
        }
    }
    if (motionOk == 3u) {
        violin_motion_hid_stage = 4u;
    }
}

void violin_hid_set_motion_active(bool active)
{
    uint32_t next = active ? 1u : 0u;
    uint32_t prev = violin_motion_state::setActive(active);
    if (prev == next) {
        return;
    }
    ViolinHidInput *devs[3] = {
        __atomic_load_n(&gViolinMotionAccelDev, __ATOMIC_ACQUIRE),
        __atomic_load_n(&gViolinMotionGyroDev, __ATOMIC_ACQUIRE),
        __atomic_load_n(&gViolinMotionOrientDev, __ATOMIC_ACQUIRE),
    };
    for (unsigned i = 0u; i < 3u; ++i) {
        if (devs[i] != nullptr) {
            devs[i]->notifyMotionStateChange();
        }
    }
}

uint32_t violin_hid_get_motion_active(void)
{
    return __atomic_load_n(&violin_motion_state::gActive, __ATOMIC_ACQUIRE);
}

void violin_hid_publish_motion_cm(int32_t ax_mg, int32_t ay_mg, int32_t az_mg,
                                  int32_t gx_ddps, int32_t gy_ddps, int32_t gz_ddps,
                                  int32_t tilt_x_ddeg, int32_t tilt_y_ddeg, int32_t tilt_z_ddeg,
                                  uint32_t cm_orient)
{
    uint32_t safeCm = (cm_orient < XRING_CM_ORIENT_COUNT)
                          ? cm_orient
                          : xring_imu_cm_orient_from_accel_mg(ax_mg, ay_mg, az_mg);
    violin_motion_state::Snapshot s = {
        ax_mg, ay_mg, az_mg,
        gx_ddps, gy_ddps, gz_ddps,
        tilt_x_ddeg, tilt_y_ddeg, tilt_z_ddeg,
        static_cast<uint8_t>(safeCm)
    };
    violin_motion_state::publish(s);
    ViolinHidInput *devs[3] = {
        __atomic_load_n(&gViolinMotionAccelDev, __ATOMIC_ACQUIRE),
        __atomic_load_n(&gViolinMotionGyroDev, __ATOMIC_ACQUIRE),
        __atomic_load_n(&gViolinMotionOrientDev, __ATOMIC_ACQUIRE),
    };
    for (unsigned i = 0u; i < 3u; ++i) {
        if (devs[i] != nullptr) {
            devs[i]->notifyMotion();
        }
    }
}

void violin_hid_publish_motion(int32_t ax_mg, int32_t ay_mg, int32_t az_mg,
                               int32_t gx_ddps, int32_t gy_ddps, int32_t gz_ddps,
                               int32_t tilt_x_ddeg, int32_t tilt_y_ddeg, int32_t tilt_z_ddeg)
{
    violin_hid_publish_motion_cm(ax_mg, ay_mg, az_mg,
                                 gx_ddps, gy_ddps, gz_ddps,
                                 tilt_x_ddeg, tilt_y_ddeg, tilt_z_ddeg,
                                 xring_imu_cm_orient_from_accel_mg(ax_mg, ay_mg, az_mg));
}
} // extern "C"
