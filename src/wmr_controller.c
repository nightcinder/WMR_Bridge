/*
 * Copyright (C) 2017 BlueKitchen GmbH
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions
 * are met:
 *
 * 1. Redistributions of source code must retain the above copyright
 *    notice, this list of conditions and the following disclaimer.
 * 2. Redistributions in binary form must reproduce the above copyright
 *    notice, this list of conditions and the following disclaimer in the
 *    documentation and/or other materials provided with the distribution.
 * 3. Neither the name of the copyright holders nor the names of
 *    contributors may be used to endorse or promote products derived
 *    from this software without specific prior written permission.
 * 4. Any redistribution, use, or modification is done solely for
 *    personal benefit and not for any commercial purpose or for
 *    monetary gain.
 *
 * THIS SOFTWARE IS PROVIDED BY BLUEKITCHEN GMBH AND CONTRIBUTORS
 * ``AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
 * LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS
 * FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL BLUEKITCHEN
 * GMBH OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT,
 * INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
 * BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS
 * OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED
 * AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
 * OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF
 * THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
 * SUCH DAMAGE.
 *
 * Please inquire about commercial licensing options at 
 * contact@bluekitchen-gmbh.com
 *
 */

#define BTSTACK_FILE__ "wmr_controller.c"

#include <stdio.h>
#include <string.h>
#include "btstack_config.h"
#include "btstack.h"
#include "btstack_tlv.h"
#include "wmr_cfg.h"
#include "wmr_cfgmgr.h"
#include "wmr_controller.h"
#include "wmr_controller_driver.h"
#include "wmr_decode.h"
#include "wmr_discovery.h"
#include "wmr_levers.h"
#include "wmr_linkdiag.h"
#include "wmr_linkwait.h"
#include "wmr_log.h"
#include "wmr_psvr2.h"
#include "wmr_switch.h"
#include "wmr_transport.h"

typedef struct {
    const char *name;
    const char *override;             /* compile-time address, or NULL */
    wmr_addr_source_t source;         /* where `address` came from; NONE = unknown */
    bd_addr_t   address;
    wmr_model_t model;                /* WMR until discovery/name says otherwise */
    bool        address_confirmed;    /* the address has been connected to (or has a link key) */
    uint16_t    cid;                  /* 0 = no connection tracked */
    bool        disconnecting;        /* a disconnect was requested; HID or ACL is still closing */
    hci_con_handle_t handle;          /* HCI_CON_HANDLE_INVALID = no Classic link tracked */
    bool        encrypted;            /* the current ACL link is encrypted */
    bool        connected;
    bool        descriptor_available;
    uint32_t    idle_power_off_ms;    /* idle power-off time; 0 = no cooldown running */
    unsigned long reports;
    unsigned long other_reports;   /* neither input nor config reports: not forwarded */
} controller_t;

#ifdef WMR_CFG_LEFT_ADDRESS
#define LEFT_OVERRIDE WMR_CFG_LEFT_ADDRESS
#else
#define LEFT_OVERRIDE NULL
#endif
#ifdef WMR_CFG_RIGHT_ADDRESS
#define RIGHT_OVERRIDE WMR_CFG_RIGHT_ADDRESS
#else
#define RIGHT_OVERRIDE NULL
#endif

static controller_t controllers[WMR_NUM_CONTROLLERS] = {
    [WMR_HAND_LEFT]  = {.name = "LEFT",  .override = LEFT_OVERRIDE,
                        .handle = HCI_CON_HANDLE_INVALID},
    [WMR_HAND_RIGHT] = {.name = "RIGHT", .override = RIGHT_OVERRIDE,
                        .handle = HCI_CON_HANDLE_INVALID},
};

static uint8_t descriptor_storage[WMR_CFG_HID_DESCRIPTOR_STORAGE];
static wmr_report_sink_t report_sink;
static bool stack_ready;

/* Inbound reconnects and outgoing connects are refused for a while after an idle
 * power-off, so a controller that is still shutting down cannot bounce the link back up.
 * The subtraction is wrap-safe for the one-minute window. */
static bool idle_reconnect_blocked(controller_t *c){
    if (!c->idle_power_off_ms) return false;
    if (btstack_run_loop_get_time_ms() - c->idle_power_off_ms <
        WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS) return true;
    c->idle_power_off_ms = 0;
    return false;
}

/* True from the start of a connection attempt (outgoing or accepted
 * incoming) until its HID descriptor arrives or it fails. Only one attempt
 * is allowed at a time so the controllers do not race each other. */
static bool connect_pending;

/* ---- Contention-2 V1: staggered start (docs/CONTENTION_LEVERS.md) - */

#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
#define STAGGER_GATE_MS      30000u
#define STAGGER_RETRY_MS     500u

/* V1 mode: 0 = off, 1 = LEFT first, 2 = RIGHT first. In the release build this is the
 * compile-time WMR_CFG_STAGGER_FIRST_HAND; in the LEVERS image wmr_levers owns it so
 * the console can cycle it without a reflash. */
static unsigned stagger_mode(void){
    return wmr_levers_stagger();
}
static bool stagger_active(void){
    return stagger_mode() != 0;
}
static unsigned stagger_first(void){
    return stagger_mode() - 1u;
}
static unsigned stagger_second(void){
    return 1u - stagger_first();
}

/* The gate opens 30 s after the first input report of the first hand. It is latched:
 * once open, a later disconnect does not close it again. */
static bool     stagger_released;
static bool     stagger_first_reported;
static uint32_t stagger_first_report_ms;

/* A request that arrived while the gate was closed. Outgoing connects and discovery
 * connects are retried through connect_hand_impl(); an incoming HID channel is kept queued
 * and accepted only after the gate opens. */
static bool     stagger_pending_connect;
static uint16_t stagger_pending_incoming_cid;
static bool     stagger_hold_logged[WMR_NUM_CONTROLLERS];

static btstack_timer_source_t stagger_timer;
static bool stagger_timer_armed;

static void stagger_timer_fire(btstack_timer_source_t *timer);
static void stagger_retry_pending(void);
#endif

/* ---- Contention-2 V2/V3: per-link Classic policy ------------------------- */

#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
typedef enum {
    POLICY_IDLE = 0,
    POLICY_WRITE,
    POLICY_READ
} policy_state_t;

typedef struct {
    policy_state_t    state;
    hci_con_handle_t  handle;
    bool              awaiting;      /* one HCI command outstanding */
    uint32_t          sent_ms;
} link_policy_t;

static link_policy_t policies[WMR_NUM_CONTROLLERS];
static btstack_timer_source_t policy_timer;
static bool policy_timer_armed;

static void policy_timer_fire(btstack_timer_source_t *timer);
static void policy_pump(void);
static void policy_link_opened(unsigned hand, hci_con_handle_t handle, const bd_addr_t address);
#endif

/* ---- Discovery state (docs/DISCOVERY.md) -------------------------------- */

typedef enum {
    DISC_IDLE = 0,
    DISC_INQUIRY,       /* inquiry running */
    DISC_NAMES,         /* asking devices without a name in the inquiry response */
    DISC_CONNECT        /* connecting (and pairing) the controllers just found */
} disc_phase_t;

static wmr_discovery_t disc;
static disc_phase_t disc_phase;
static unsigned disc_round;
static unsigned disc_round_results;     /* disc.results at the start of this round */
static unsigned disc_connect_mask;      /* hands found in this round, still to connect */
static unsigned disc_pair_mask;         /* hands learned in this run, not connected yet */
static unsigned disc_pair_attempts[WMR_NUM_CONTROLLERS];
static bool     disc_pair_wait;         /* the next timer tick is a pairing retry */
static uint32_t disc_pair_retry_ms;     /* delay before that retry (0x09 waits longer) */
static btstack_timer_source_t disc_timer;
static bool disc_incoming_rejected;
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
static bool disc_reserve_radio;         /* hold connected hands back while a hand is missing */
static bool disc_hold_logged;           /* the radio-reservation message is logged once per run */
static bool disc_reserve_limit_logged;  /* the end of the bounded reservation is logged once */
static bool disc_release_wait;          /* an ACL drop is in flight before the inquiry starts */
static bool disc_connect_release;       /* an ACL drop is in flight before the next page */
#endif

#if WMR_CFG_DISCOVERY_RESERVE_RADIO
/* An inquiry round with a hand still missing owns the Classic radio: the inquiry and its
 * remote name requests must not share it with a streaming or self-connecting controller.
 * The reservation is bounded (WMR_CFG_DISCOVERY_RESERVE_ROUNDS): an absent controller never
 * answers, and holding the working hand off for every remaining round leaves the bridge
 * with no usable controller (2026-10-28 18:54 log). */
static bool disc_radio_reserved(void){
    if (!disc_reserve_radio || disc_round > WMR_CFG_DISCOVERY_RESERVE_ROUNDS) return false;
    return wmr_discovery_round_holds_radio(true,
              disc_phase == DISC_INQUIRY || disc_phase == DISC_NAMES);
}
#endif

static controller_t *controller_for_address(const bd_addr_t address);

/* Discovery's connect phase pages the controllers itself. The ESP32 has two Classic ACL
 * slots, and the 2026-10-26 field log shows the second outgoing pairing connect failing
 * immediately with HCI 0x09 (connection limit exceeded) while the first hand streams. The
 * other slot is most likely held by the other controller paging the bridge at the same
 * time. Reject incoming Classic links only while that phase runs, so controllers cannot
 * take the slot the pairing page needs; normal auto-reconnect resumes when the run ends. */
static int disc_accept_classic_connection(bd_addr_t address, hci_link_type_t link_type){
    if (link_type != HCI_LINK_TYPE_ACL) return 1;
    controller_t *c = controller_for_address(address);
    if (c && c->disconnecting){
        WMR_LOGI("pair", "refusing incoming %s link while its disconnect completes",
                 c->name);
        return 0;
    }
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    /* Every inquiry round that still has a hand missing runs on a quiet radio: every
     * incoming link is refused until the round ends, known or not. A known hand is
     * disconnected at the round start, so this keeps it from reopening the slot; an unknown
     * controller is found by the inquiry instead and connected in the connect phase. */
    if (disc_radio_reserved()){
        if (!disc_hold_logged){
            disc_hold_logged = true;
            WMR_LOGI("pair", "refusing incoming links while an inquiry round has the radio; "
                     "controllers reconnect afterwards");
        }
        return 0;
    }
#endif
    if (disc_phase != DISC_CONNECT) return 1;
    if (!disc_incoming_rejected){
        disc_incoming_rejected = true;
        WMR_LOGI("pair", "rejecting incoming controller links while discovery connects the "
                 "hands (the radio has no spare ACL slot for pairing)");
    }
    return 0;
}

/* One remote name request at a time, for discovery or for an unknown incoming connection. */
typedef enum { NAME_NONE = 0, NAME_FOR_DISCOVERY, NAME_FOR_INCOMING } name_purpose_t;
static name_purpose_t name_purpose;
static bd_addr_t name_address;
/* Unknown incoming connection held (not accepted yet) while its name is requested. */
static uint16_t incoming_cid;
static hci_con_handle_t incoming_con_handle;

/* An incoming Classic ACL from an address that is not LEFT or RIGHT. It is either a new
 * controller that will open a HID channel, or a stray device that would otherwise hold one
 * of the controller's few ACL slots forever. More than one can arrive at once, so every
 * link gets its own deadline in a slot: a second stray link must not replace the first
 * one's watchdog and leave that ACL holding a slot. */
#define UNKNOWN_ACL_SLOTS   2
#define UNKNOWN_ACL_TICK_MS 250u
typedef struct {
    hci_con_handle_t handle;
    uint32_t since_ms;
    bool used;
} unknown_acl_slot_t;
static unknown_acl_slot_t unknown_acl_slots[UNKNOWN_ACL_SLOTS];
static btstack_timer_source_t unknown_acl_timer;
static bool unknown_acl_timer_armed;

static controller_t *controller_for_cid(uint16_t cid){
    if (!cid) return NULL;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].cid == cid) return &controllers[i];
    }
    return NULL;
}

static controller_t *controller_for_address(const bd_addr_t address){
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].source != WMR_ADDR_NONE &&
            memcmp(controllers[i].address, address, sizeof(bd_addr_t)) == 0) return &controllers[i];
    }
    return NULL;
}

static controller_t *controller_for_handle(hci_con_handle_t handle){
    /* 0x0000 is a valid ACL handle, so only 0xFFFF means "not tracked". */
    if (handle == HCI_CON_HANDLE_INVALID) return NULL;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].handle == handle) return &controllers[i];
    }
    return NULL;
}

static const char *hand_or_handle(hci_con_handle_t handle, char *buffer, size_t length){
    controller_t *c = controller_for_handle(handle);
    if (c) return c->name;
    snprintf(buffer, length, "link 0x%04x", handle);
    return buffer;
}

/* The status codes a pairing session normally ends with, in words. Unknown
 * values keep the hex code; the full table is the Bluetooth Core spec. */
static const char *pair_status_text(uint8_t status){
    switch (status){
        case ERROR_CODE_SUCCESS: return "success";
        case 0x01: return "unknown HCI command";
        case 0x02: return "no connection";
        case 0x03: return "hardware failure";
        case 0x04: return "page timeout";
        case 0x05: return "authentication failed (link key mismatch)";
        case 0x06: return "PIN or key missing (controller lost the bond)";
        case 0x07: return "memory full";
        case 0x08: return "connection timeout";
        case 0x09: return "connection limit exceeded (no spare ACL slot)";
        case 0x0c: return "command disallowed";
        case 0x0d: return "connection rejected (no resources)";
        case 0x0e: return "connection rejected (security)";
        case 0x13: return "remote user terminated";
        case 0x16: return "terminated by local host";
        case 0x22: return "LMP response timeout";
        case 0x28: return "instant passed";
        case 0x3b: return "unacceptable connection parameters";
        case 0x3d: return "MIC failure (link key mismatch)";
        case 0x3e: return "connection failed to be established";
        default:   return "see HCI error code";
    }
}

/* HID handshake results (HIDP) are not HCI error codes: GET_REPORT and
 * SET_PROTOCOL responses use the values below, so keep them out of
 * pair_status_text(). */
static const char *hid_handshake_text(uint8_t status){
    switch (status){
        case HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL: return "success";
        case HID_HANDSHAKE_PARAM_TYPE_NOT_READY: return "not ready";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_REPORT_ID: return "invalid report ID";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_UNSUPPORTED_REQUEST: return "unsupported request";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_PARAMETER: return "invalid parameter";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_UNKNOWN: return "unknown HID handshake error";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_FATAL: return "fatal HID error";
        case HID_HANDSHAKE_PARAM_TYPE_ERR_DISCONNECT: return "link closed";
        default: return "see HID handshake code";
    }
}

static void known_hands(bool known[WMR_NUM_CONTROLLERS]){
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++) known[i] = controllers[i].source != WMR_ADDR_NONE;
}

static void unknown_acl_poll(btstack_timer_source_t *timer);
static void unknown_acl_timer_arm(void);

/* A Classic ACL from an address that is not LEFT or RIGHT must not keep a slot it cannot
 * use. Clear the watchdog when the link is accepted, rejected by name, or closed. */
static void unknown_acl_slot_remove(unsigned index){
    for (unsigned i = index; i + 1 < UNKNOWN_ACL_SLOTS; i++){
        unknown_acl_slots[i] = unknown_acl_slots[i + 1];
    }
    memset(&unknown_acl_slots[UNKNOWN_ACL_SLOTS - 1], 0,
           sizeof(unknown_acl_slots[UNKNOWN_ACL_SLOTS - 1]));
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; i++){
        if (unknown_acl_slots[i].used) return;
    }
    if (!unknown_acl_timer_armed) return;
    unknown_acl_timer_armed = false;
    btstack_run_loop_remove_timer(&unknown_acl_timer);
}

static void unknown_acl_clear(hci_con_handle_t handle){
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; i++){
        if (!unknown_acl_slots[i].used || unknown_acl_slots[i].handle != handle) continue;
        unknown_acl_slot_remove(i);
        return;
    }
}

static void unknown_acl_timer_arm(void){
    if (unknown_acl_timer_armed) return;
    unknown_acl_timer_armed = true;
    btstack_run_loop_set_timer_handler(&unknown_acl_timer, unknown_acl_poll);
    btstack_run_loop_set_timer(&unknown_acl_timer, UNKNOWN_ACL_TICK_MS);
    btstack_run_loop_add_timer(&unknown_acl_timer);
}

/* One timer scans every slot, so links that arrive together each keep their own deadline. */
static void unknown_acl_poll(btstack_timer_source_t *timer){
    (void) timer;
    unknown_acl_timer_armed = false;
    uint32_t now = btstack_run_loop_get_time_ms();
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; ){
        if (!unknown_acl_slots[i].used) break;
        hci_con_handle_t handle = unknown_acl_slots[i].handle;
        if (now - unknown_acl_slots[i].since_ms < (uint32_t) WMR_CFG_UNKNOWN_ACL_TIMEOUT_MS){
            i++;
            continue;
        }
        unknown_acl_slot_remove(i);
        WMR_LOGW("pair", "unknown Classic link 0x%04x opened no HID channel; disconnecting "
                 "so it does not hold an ACL slot", handle);
        gap_disconnect(handle);
    }
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; i++){
        if (!unknown_acl_slots[i].used) continue;
        unknown_acl_timer_arm();
        break;
    }
}

static void unknown_acl_track(hci_con_handle_t handle, const bd_addr_t address){
    bool known[WMR_NUM_CONTROLLERS];
    known_hands(known);
    if (known[0] && known[1]){
        /* Both served hands have addresses, so this cannot be a controller we still need
         * to pair. It is usually a phone's BR/EDR side or another nearby device; the
         * bridge is a HID host on Classic, so an ACL without a HID channel has no use and
         * only takes a slot (2026-10-28: LEFT connect failed with HCI 0x09 while such a
         * link sat idle). */
        WMR_LOGW("pair", "incoming device %s is not LEFT or RIGHT; disconnecting",
                 bd_addr_to_str(address));
        gap_disconnect(handle);
        return;
    }
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; i++){
        if (!unknown_acl_slots[i].used || unknown_acl_slots[i].handle != handle) continue;
        unknown_acl_slots[i].since_ms = btstack_run_loop_get_time_ms();
        return;
    }
    for (unsigned i = 0; i < UNKNOWN_ACL_SLOTS; i++){
        if (unknown_acl_slots[i].used) continue;
        unknown_acl_slots[i].used = true;
        unknown_acl_slots[i].handle = handle;
        unknown_acl_slots[i].since_ms = btstack_run_loop_get_time_ms();
        unknown_acl_timer_arm();
        WMR_LOGI("pair", "unknown Classic link %s up (handle=0x%04x); waiting for a HID channel",
                 bd_addr_to_str(address), handle);
        return;
    }
    /* No free watch slot: an unwatched ACL is worse than a refused one. */
    WMR_LOGW("pair", "unknown Classic link %s up (handle=0x%04x) with every watchdog slot "
             "taken; disconnecting", bd_addr_to_str(address), handle);
    gap_disconnect(handle);
}

/* ---- Connect watchdog ---------------------------------------------------- */

/* A discovery page can complete its ACL and then stall: the 2026-10-28 18:54 log has LEFT's
 * ACL up for 20 s with no encryption, no HID channel and no progress, because
 * connect_pending only waits for HID events. A normal reconnect encrypts ~0.7 s after
 * link-up. Ask for encryption with the stored key when the controller does not, and drop a
 * link that never opens a HID channel so the attempt is retried (or the run moves on). */
#define CONNECT_WATCH_POLL_MS 250u

static void disc_connect_progress(void);
static void disc_pair_failed(unsigned hand, uint8_t status);

static hci_con_handle_t connect_watch_handle = HCI_CON_HANDLE_INVALID;
static controller_t *connect_watch_owner;      /* the hand this connect attempt is for */
static uint32_t connect_watch_link_up_ms;
static bool connect_watch_encrypt_sent;
static bool connect_watch_armed;
static btstack_timer_source_t connect_watch_timer;

static void connect_watch_stop(void){
    connect_watch_handle = HCI_CON_HANDLE_INVALID;
    connect_watch_owner = NULL;
    connect_watch_encrypt_sent = false;
    if (!connect_watch_armed) return;
    connect_watch_armed = false;
    btstack_run_loop_remove_timer(&connect_watch_timer);
}

static void connect_watch_fire(btstack_timer_source_t *timer){
    (void) timer;
    connect_watch_armed = false;
    if (connect_watch_handle == HCI_CON_HANDLE_INVALID) return;
    controller_t *c = controller_for_handle(connect_watch_handle);
    if (!c || !connect_pending || c->connected){
        connect_watch_stop();
        return;
    }
    uint32_t elapsed = btstack_run_loop_get_time_ms() - connect_watch_link_up_ms;
    if (!connect_watch_encrypt_sent && elapsed >= WMR_CFG_PAIR_ENCRYPT_MS){
        connect_watch_encrypt_sent = true;
        link_key_t key;
        link_key_type_t type;
        if (gap_get_link_key_for_bd_addr(c->address, key, &type)){
            WMR_LOGI("pair", "%s ACL is not encrypted after %u ms; requesting encryption",
                     c->name, (unsigned) WMR_CFG_PAIR_ENCRYPT_MS);
            hci_send_cmd(&hci_set_connection_encryption, connect_watch_handle, 1);
        } else {
            WMR_LOGI("pair", "%s ACL is not encrypted after %u ms and has no stored key; "
                     "waiting for pairing", c->name, (unsigned) WMR_CFG_PAIR_ENCRYPT_MS);
        }
    }
    if (elapsed >= WMR_CFG_PAIR_CONNECT_TIMEOUT_MS){
        WMR_LOGW("pair", "%s ACL stayed up without a HID channel for %u ms; dropping it "
                 "so the attempt can retry", c->name,
                 (unsigned) WMR_CFG_PAIR_CONNECT_TIMEOUT_MS);
        /* No HID channel ever opened, so no HID_SUBEVENT_CONNECTION_CLOSED will follow to
         * clear the wait. Release the connect phase here or the run hangs on this hand. */
        unsigned hand = (unsigned) (c - controllers);
        connect_pending = false;
        gap_disconnect(connect_watch_handle);
        connect_watch_stop();
        disc_pair_failed(hand, 0);
        disc_connect_progress();
        return;
    }
    connect_watch_armed = true;
    btstack_run_loop_remove_timer(&connect_watch_timer);
    btstack_run_loop_set_timer(&connect_watch_timer, CONNECT_WATCH_POLL_MS);
    btstack_run_loop_add_timer(&connect_watch_timer);
}

static void connect_watch_start(controller_t *c, hci_con_handle_t handle){
    if (!c || c != connect_watch_owner) return;
    connect_watch_stop();
    connect_watch_owner = c;
    connect_watch_handle = handle;
    connect_watch_link_up_ms = btstack_run_loop_get_time_ms();
    connect_watch_encrypt_sent = false;
    connect_watch_armed = true;
    btstack_run_loop_set_timer_handler(&connect_watch_timer, connect_watch_fire);
    btstack_run_loop_set_timer(&connect_watch_timer, CONNECT_WATCH_POLL_MS);
    btstack_run_loop_add_timer(&connect_watch_timer);
    WMR_LOGI("pair", "%s ACL is up; waiting up to %u ms for encryption and the HID channel",
             c->name, (unsigned) WMR_CFG_PAIR_CONNECT_TIMEOUT_MS);
}

static const char *role_name(hci_role_t role){
    switch (role){
        case HCI_ROLE_MASTER: return "master";
        case HCI_ROLE_SLAVE:  return "slave";
        default:              return "invalid";
    }
}

/* Ask the controller to report the ACL lost after the configured silence, instead of the
 * controller default (20 s on this BTstack/ESP32 combination). The HCI command is Command
 * Disallowed while the local controller is the slave, which is the role an incoming
 * controller reconnect starts with, so it is sent only once this side is master and the
 * role-change handler retries it after a switch. BTstack's own
 * gap_set_link_supervision_timeout() only covers outgoing links where the host is master
 * at connection complete. */
static void link_supervision_apply(hci_con_handle_t handle, const controller_t *c){
#if WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT
    hci_role_t role = gap_get_role(handle);
    if (role != HCI_ROLE_MASTER){
        WMR_LOGI("link", "%s link supervision timeout deferred: local role is %s; "
                 "will write it if the link switches to master", c->name, role_name(role));
        return;
    }
    uint8_t status = hci_send_cmd(&hci_write_link_supervision_timeout, handle,
                                  (uint16_t) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT);
    if (status != ERROR_CODE_SUCCESS){
        WMR_LOGW("link", "%s link supervision timeout not sent: %s (0x%02x)",
                 c->name, pair_status_text(status), status);
        return;
    }
    WMR_LOGI("link", "%s link supervision timeout write requested: %lu ms (%u slots)",
             c->name, (unsigned long) ((uint32_t) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT * 625u / 1000u),
             (unsigned) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT);
#else
    (void) handle;
    (void) c;
#endif
}

/* The write's status arrives here; log what the controller actually accepted rather than
 * claiming the timeout took effect when the command was only queued. */
static void link_supervision_on_command_complete(const uint8_t *packet){
#if WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT
    if (hci_event_command_complete_get_command_opcode(packet) !=
        HCI_OPCODE_HCI_WRITE_LINK_SUPERVISION_TIMEOUT) return;
    const uint8_t *ret = hci_event_command_complete_get_return_parameters(packet);
    uint8_t status = ret[0];
    hci_con_handle_t handle = little_endian_read_16(ret, 1);
    controller_t *c = controller_for_handle(handle);
    const char *name = c ? c->name : "?";
    if (status == ERROR_CODE_SUCCESS){
        WMR_LOGI("link", "%s link supervision timeout applied: %lu ms (%u slots)",
                 name, (unsigned long) ((uint32_t) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT * 625u / 1000u),
                 (unsigned) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT);
    } else {
        WMR_LOGW("link", "%s link supervision timeout not applied: %s (0x%02x); "
                 "the local controller does not master this link", name,
                 pair_status_text(status), status);
    }
#else
    (void) packet;
#endif
}

#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER

#define POLICY_RETRY_MS  100u
#define POLICY_REPLY_TIMEOUT_MS 1000u

static uint16_t classic_policy_settings(void){
#if WMR_CFG_CLASSIC_FORCE_MASTER
    return LM_LINK_POLICY_DISABLE_ALL_LM_MODES;
#else
    return LM_LINK_POLICY_ENABLE_ROLE_SWITCH;
#endif
}

static const char *policy_state_name(policy_state_t state){
    switch (state){
        case POLICY_WRITE:      return "write";
        case POLICY_READ:       return "read";
        default:                return "idle";
    }
}

static bool policy_any_active(void){
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (policies[i].state != POLICY_IDLE) return true;
    }
    return false;
}

static void policy_arm(void){
    if (!policy_any_active() || policy_timer_armed) return;
    policy_timer_armed = true;
    btstack_run_loop_remove_timer(&policy_timer);
    btstack_run_loop_set_timer(&policy_timer, POLICY_RETRY_MS);
    btstack_run_loop_add_timer(&policy_timer);
}

/* Send one pending policy command if the HCI command buffer allows it. The next step runs
 * from HCI_EVENT_COMMAND_COMPLETE, so write/read cannot overtake each other. */
static void policy_pump(void){
    if (!policy_any_active()) return;
    uint32_t now = btstack_run_loop_get_time_ms();
    for (unsigned hand = 0; hand < WMR_NUM_CONTROLLERS; hand++){
        link_policy_t *p = &policies[hand];
        if (p->state == POLICY_IDLE) continue;
        if (p->awaiting){
            if ((uint32_t) (now - p->sent_ms) < POLICY_REPLY_TIMEOUT_MS){
                policy_arm();
                return;
            }
            WMR_LOGW("link", "%s %s command timed out; retrying",
                     controllers[hand].name, policy_state_name(p->state));
            p->awaiting = false;
        }
        if (!hci_can_send_command_packet_now()){
            policy_arm();
            return;
        }
        uint8_t status;
        if (p->state == POLICY_WRITE){
            status = hci_send_cmd(&hci_write_link_policy_settings, p->handle,
                                  classic_policy_settings());
        } else {
            status = hci_send_cmd(&hci_read_link_policy_settings, p->handle);
        }
        if (status == ERROR_CODE_SUCCESS){
            p->awaiting = true;
            p->sent_ms = now;
        } else {
            WMR_LOGW("link", "%s %s command not sent: 0x%02x",
                     controllers[hand].name, policy_state_name(p->state), status);
        }
        policy_arm();
        return;
    }
}

static void policy_timer_fire(btstack_timer_source_t *timer){
    (void) timer;
    policy_timer_armed = false;
    policy_pump();
    policy_arm();
}

/* Log the read-back in the same terms as the run sheet: sniff and role-switch bits. */
static void policy_log_read(const char *name, uint8_t status, uint16_t handle, uint16_t settings){
    WMR_LOGI("link", "%s link policy: handle=0x%04x settings=0x%04x status=0x%02x "
             "sniff=%s role_switch=%s",
             name, handle, settings, status,
             (settings & LM_LINK_POLICY_ENABLE_SNIFF_MODE) ? "on" : "clear",
             (settings & LM_LINK_POLICY_ENABLE_ROLE_SWITCH) ? "on" : "off");
}

static void policy_on_command_complete(const uint8_t *packet){
    uint16_t opcode = hci_event_command_complete_get_command_opcode(packet);
    if (opcode != HCI_OPCODE_HCI_WRITE_LINK_POLICY_SETTINGS &&
        opcode != HCI_OPCODE_HCI_READ_LINK_POLICY_SETTINGS) return;
    const uint8_t *ret = hci_event_command_complete_get_return_parameters(packet);
    uint8_t status = ret[0];
    uint16_t handle = little_endian_read_16(ret, 1);
    for (unsigned hand = 0; hand < WMR_NUM_CONTROLLERS; hand++){
        link_policy_t *p = &policies[hand];
        if (!p->awaiting || p->handle != handle) continue;
        if (opcode == HCI_OPCODE_HCI_WRITE_LINK_POLICY_SETTINGS && p->state == POLICY_WRITE){
            WMR_LOGI("link", "%s link policy write: handle=0x%04x settings=0x%04x status=0x%02x",
                     controllers[hand].name, handle, classic_policy_settings(), status);
            p->state = POLICY_READ;
        } else if (opcode == HCI_OPCODE_HCI_READ_LINK_POLICY_SETTINGS && p->state == POLICY_READ){
            uint16_t settings = little_endian_read_16(ret, 3);
            policy_log_read(controllers[hand].name, status, handle, settings);
            p->state = POLICY_IDLE;
        } else {
            continue;
        }
        p->awaiting = false;
        policy_pump();
        policy_arm();
        return;
    }
}

static void policy_link_down(hci_con_handle_t handle){
    for (unsigned hand = 0; hand < WMR_NUM_CONTROLLERS; hand++){
        if (policies[hand].handle != handle) continue;
        policies[hand].state = POLICY_IDLE;
        policies[hand].awaiting = false;
    }
}

/* Called for every successful ACL connection, outgoing or incoming. */
static void policy_link_opened(unsigned hand, hci_con_handle_t handle, const bd_addr_t address){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    link_policy_t *p = &policies[hand];
    p->handle = handle;
    p->awaiting = false;
    p->state = POLICY_WRITE;
#if WMR_CFG_CLASSIC_FORCE_MASTER
    hci_role_t role = gap_get_role(handle);
    WMR_LOGI("link", "%s link opened: handle=0x%04x role=%s",
             controllers[hand].name, handle, role_name(role));
    if (role == HCI_ROLE_SLAVE){
        uint8_t status = gap_request_role(address, HCI_ROLE_MASTER);
        WMR_LOGI("link", "%s master role requested: status=%s (0x%02x)",
                 controllers[hand].name, pair_status_text(status), status);
    }
#else
    (void) address;
#endif
    policy_pump();
    policy_arm();
}

#endif /* WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER */

/* ---- Stored addresses (BTstack TLV, which is NVS on the ESP32) ----------- */

/* The bytes currently in NVS, so a save from every connection open does not rewrite flash
 * when nothing changed. Updated by addresses_load and addresses_save. */
static uint8_t saved_addr_record[WMR_ADDR_RECORD_SIZE];
static bool    saved_addr_record_known;

/* An address may only be written to NVS once it is known to be usable. A successful
 * connection proves it; a link key (for example after `F` forgot the address but kept the
 * bond) is just as good. A freshly discovered address has neither until it has connected,
 * so a failed pairing attempt does not leave a stored address behind. */
static bool address_is_confirmed(controller_t *c){
    if (c->address_confirmed) return true;
    link_key_t link_key;
    link_key_type_t type;
    return gap_get_link_key_for_bd_addr(c->address, link_key, &type);
}

static void addresses_save(void){
    const btstack_tlv_t *tlv = NULL;
    void *context = NULL;
    btstack_tlv_get_instance(&tlv, &context);
    if (!tlv){ WMR_LOGW("boot", "no NVS storage; discovered addresses will not persist"); return; }
    wmr_addr_record_t r;
    memset(&r, 0, sizeof(r));
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!WMR_BRIDGE_HAND_ENABLED(i)) continue;
        if (controllers[i].source != WMR_ADDR_STORED) continue;
        if (!address_is_confirmed(&controllers[i])) continue;
        r.valid[i] = true;
        r.model[i] = controllers[i].model;
        memcpy(r.address[i], controllers[i].address, 6);
    }
    uint8_t value[WMR_ADDR_RECORD_SIZE];
    wmr_addr_record_pack(&r, value);
    if (saved_addr_record_known && memcmp(value, saved_addr_record, sizeof(value)) == 0) return;
    int rc = tlv->store_tag(context, WMR_CFG_ADDR_TLV_TAG, value, sizeof(value));
    if (rc == 0){
        memcpy(saved_addr_record, value, sizeof(value));
        saved_addr_record_known = true;
        WMR_LOGI("pair", "stored addresses saved (LEFT %s, RIGHT %s)",
                 r.valid[0] ? "yes" : "-", r.valid[1] ? "yes" : "-");
    } else {
        WMR_LOGE("pair", "could not save stored addresses (rc=%d)", rc);
    }
}

static void addresses_load(void){
    const btstack_tlv_t *tlv = NULL;
    void *context = NULL;
    btstack_tlv_get_instance(&tlv, &context);
    if (!tlv){ WMR_LOGW("boot", "no NVS storage; using discovery every boot"); return; }
    uint8_t value[WMR_ADDR_RECORD_SIZE];
    int size = tlv->get_tag(context, WMR_CFG_ADDR_TLV_TAG, value, sizeof(value));
    if (size <= 0) return;
    wmr_addr_record_t r;
    if (!wmr_addr_record_unpack(value, (size_t) size, &r)){
        WMR_LOGW("boot", "stored address record is invalid (size %d); ignored", size);
        return;
    }
    memcpy(saved_addr_record, value, sizeof(value));
    saved_addr_record_known = true;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!r.valid[i] || controllers[i].source == WMR_ADDR_OVERRIDE) continue;
        memcpy(controllers[i].address, r.address[i], 6);
        controllers[i].model = r.model[i];
        controllers[i].source = WMR_ADDR_STORED;
        controllers[i].address_confirmed = true;    /* it was stored because it worked */
    }
}

static void print_addresses(void){
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        const controller_t *c = &controllers[i];
        WMR_LOGI("boot", "%s address: %s (%s, model %s)", c->name,
                 c->source == WMR_ADDR_NONE ? "unknown" : bd_addr_to_str(c->address),
                 wmr_controller_address_source_name(c->source),
                 c->source == WMR_ADDR_NONE ? "unknown" : wmr_model_name(c->model));
    }
}

static void hid_packet_handler(uint8_t packet_type, uint16_t channel,
                               uint8_t *packet, uint16_t size);

/* Per-connection Feature 0x05 read state. The first read wakes the controller; a
 * successful response carries one half of the calibration block and asks for the other
 * half (wmr_psvr2_calibration_chunk). Resetting on connection open/close also drops the
 * parsed calibration and the per-hand tick unwrap so a different controller on the same
 * hand never uses old state. */
static uint8_t psvr2_cal_attempts[WMR_NUM_CONTROLLERS];
static bool psvr2_cal_active[WMR_NUM_CONTROLLERS];

#if WMR_CFG_PSVR2_WAKE
/* Each hand has its own read timer and response deadline timer. A follow-up read on
 * one hand must never restart or fire the other hand's wake delay. */
typedef struct {
    btstack_timer_source_t read_timer;
    btstack_timer_source_t response_timer;
    bool read_armed;
    bool response_armed;
} psvr2_timer_state_t;

static psvr2_timer_state_t psvr2_timers[WMR_NUM_CONTROLLERS];

static void psvr2_timers_cancel(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    if (psvr2_timers[hand].read_armed){
        btstack_run_loop_remove_timer(&psvr2_timers[hand].read_timer);
        psvr2_timers[hand].read_armed = false;
    }
    if (psvr2_timers[hand].response_armed){
        btstack_run_loop_remove_timer(&psvr2_timers[hand].response_timer);
        psvr2_timers[hand].response_armed = false;
    }
}
#else
static void psvr2_timers_cancel(unsigned hand){
    (void) hand;
}
#endif

static void psvr2_state_reset(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    psvr2_cal_active[hand] = false;
    psvr2_cal_attempts[hand] = 0;
    psvr2_timers_cancel(hand);
    wmr_psvr2_calibration_reset(hand);
    wmr_psvr2_ticks_reset(hand);
}

#if WMR_CFG_PSVR2_WAKE
static void psvr2_read_timer_fire(btstack_timer_source_t *timer);
static void psvr2_response_timer_fire(btstack_timer_source_t *timer);

/* PSVR2 Sense controllers stay silent until the host reads HID Feature Report 0x05 over
 * the control channel. Do not send it from inside DESCRIPTOR_AVAILABLE: on an incoming
 * or reconnect link BTstack still has SET_PROTOCOL(report) queued, and starting a
 * control-channel transaction there skips it. A short delay lets SET_PROTOCOL finish
 * first, and works the same for outgoing links (which do not send it).
 *
 * The same Feature Report read also returns the two-part calibration block (Monado's
 * pssense_get_calibration_data reads Feature 0x05 twice, part IDs 0 and 0x81). The next
 * read cannot be sent from HID_SUBEVENT_GET_REPORT_RESPONSE: BTstack restores
 * HID_HOST_CONNECTION_ESTABLISHED only after that callback returns, and
 * hid_host_send_get_report() rejects the call until then. Each hand therefore has its
 * own read timer for its wake delay and follow-up reads, and its own response deadline
 * (WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS). BTstack has no GET_REPORT timeout and would stay
 * in W4_GET_REPORT_RESPONSE, so when the deadline fires the hand logs a warning and
 * does not resend, but keeps the read sequence active so a late valid response is still
 * accepted and can complete calibration. A response that never arrives leaves the hand
 * on the default uncalibrated scales; connection close/open cancels timers and resets
 * the sequence. Reads and retries are bounded per connection; an invalid, failed or
 * unusable read falls back to the default scales. Unverified on hardware
 * (wmr_psvr2.h, docs/PSVR2.md). */
static void psvr2_arm(controller_t *c, uint32_t delay_ms, bool wake){
    unsigned hand = (unsigned) (c - controllers);
    if (psvr2_timers[hand].read_armed)
        btstack_run_loop_remove_timer(&psvr2_timers[hand].read_timer);
    psvr2_timers[hand].read_armed = true;
    btstack_run_loop_set_timer(&psvr2_timers[hand].read_timer, delay_ms);
    btstack_run_loop_add_timer(&psvr2_timers[hand].read_timer);
    WMR_LOGI("psvr2", "%s %s scheduled in %u ms",
             c->name, wake ? "wake" : "calibration read", (unsigned) delay_ms);
}

static bool psvr2_request(controller_t *c, uint8_t feature_id, bool wake){
    unsigned hand = (unsigned) (c - controllers);
    uint8_t status = hid_host_send_get_report(c->cid, HID_REPORT_TYPE_FEATURE, feature_id);
    if (wake){
        WMR_LOGI("psvr2", "%s wake request: GET_REPORT feature 0x%02x, status=%s (0x%02x)",
                 c->name, feature_id, pair_status_text(status), status);
    } else {
        WMR_LOGI("psvr2", "%s calibration read: GET_REPORT feature 0x%02x, status=%s (0x%02x)",
                 c->name, feature_id, pair_status_text(status), status);
    }
    if (status != ERROR_CODE_SUCCESS){
        WMR_LOGW("psvr2", "%s Feature 0x%02x request refused; using default scales until reconnect",
                 c->name, feature_id);
        return false;
    }
    if (psvr2_timers[hand].response_armed)
        btstack_run_loop_remove_timer(&psvr2_timers[hand].response_timer);
    psvr2_timers[hand].response_armed = true;
    btstack_run_loop_set_timer(&psvr2_timers[hand].response_timer,
                               WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS);
    btstack_run_loop_add_timer(&psvr2_timers[hand].response_timer);
    return true;
}

static void psvr2_wake_arm(controller_t *c){
    unsigned hand = (unsigned) (c - controllers);
    psvr2_cal_active[hand] = true;
    psvr2_cal_attempts[hand] = 0;
    psvr2_arm(c, WMR_CFG_PSVR2_WAKE_DELAY_MS, true);
}

/* Schedule the next Feature 0x05 read after a response, or stop when the bounded
 * attempt budget is spent. Called from the HID event handler, never synchronously before
 * the callback returns. */
static void psvr2_schedule_next(controller_t *c, unsigned hand){
    if (psvr2_cal_attempts[hand] >= WMR_CFG_PSVR2_CAL_MAX_READS){
        WMR_LOGW("psvr2", "%s calibration incomplete after %u reads; using default scales",
                 c->name, (unsigned) psvr2_cal_attempts[hand]);
        psvr2_cal_active[hand] = false;
        return;
    }
    psvr2_arm(c, WMR_CFG_PSVR2_CAL_DELAY_MS, false);
}

static void psvr2_read_timer_fire(btstack_timer_source_t *timer){
    controller_t *c = btstack_run_loop_get_timer_context(timer);
    if (!c) return;
    unsigned hand = (unsigned) (c - controllers);
    psvr2_timers[hand].read_armed = false;
    if (!c->cid || !c->descriptor_available) return;
    if (!psvr2_cal_active[hand]) return;
    const wmr_controller_driver_t *driver = wmr_controller_driver(c->model);
    if (!driver || !driver->wake_feature_id) return;
    if (psvr2_cal_attempts[hand] >= WMR_CFG_PSVR2_CAL_MAX_READS){
        WMR_LOGW("psvr2", "%s calibration incomplete after %u reads; using default scales",
                 c->name, (unsigned) psvr2_cal_attempts[hand]);
        psvr2_cal_active[hand] = false;
        return;
    }
    bool wake = psvr2_cal_attempts[hand] == 0;
    psvr2_cal_attempts[hand]++;
    if (!psvr2_request(c, driver->wake_feature_id, wake))
        psvr2_cal_active[hand] = false;
}

static void psvr2_response_timer_fire(btstack_timer_source_t *timer){
    controller_t *c = btstack_run_loop_get_timer_context(timer);
    if (!c) return;
    unsigned hand = (unsigned) (c - controllers);
    psvr2_timers[hand].response_armed = false;
    if (!psvr2_cal_active[hand]) return;
    /* Only log: BTstack still waits for the response and would refuse a resend, but a
     * late valid response is delivered to the HID handler and must still be parsed. */
    WMR_LOGW("psvr2", "%s calibration GET_REPORT timed out after %u ms (attempt %u/%u); "
             "no resend while BTstack waits, late response still accepted",
             c->name, (unsigned) WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS,
             (unsigned) psvr2_cal_attempts[hand],
             (unsigned) WMR_CFG_PSVR2_CAL_MAX_READS);
}
#endif

/* ---- Switch subcommand handshake ---------------------------------------- */

/* Joy-Con and Pro controllers need output report 0x01 before they stream 0x30 reports:
 * enable the IMU, read the two SPI calibration blocks, then select full input mode. The
 * pure state machine and the report codec are in wmr_switch.c; this is only the timer and
 * the BTstack send path. Commands are spaced out because the controller answers each one
 * with a 0x21 reply and must not be flooded. */
static wmr_switch_handshake_t switch_handshakes[WMR_NUM_CONTROLLERS];
static btstack_timer_source_t switch_timer;
static bool switch_timer_armed;

static void switch_timer_fire(btstack_timer_source_t *timer);

static bool switch_handshake_active(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return false;
    wmr_switch_hs_step_t step = switch_handshakes[hand].step;
    return step != WMR_SWITCH_HS_IDLE && step != WMR_SWITCH_HS_DONE &&
           step != WMR_SWITCH_HS_FAILED;
}

static void switch_timer_arm(void){
    if (switch_timer_armed) return;
    switch_timer_armed = true;
    btstack_run_loop_remove_timer(&switch_timer);
    btstack_run_loop_set_timer(&switch_timer, WMR_SWITCH_HS_INTERVAL_MS);
    btstack_run_loop_add_timer(&switch_timer);
}

static void switch_handshake_done(unsigned hand){
    wmr_switch_handshake_t *hs = &switch_handshakes[hand];
    uint32_t total = 0;
    const uint8_t *blob = wmr_switch_handshake_blob(hs, &total);
    if (blob && total == WMR_SWITCH_CAL_SIZE){
        wmr_switch_calibration_t cal;
        wmr_switch_calibration_parse(&blob[WMR_SWITCH_CAL_IMU_OFFSET],
                                     &blob[WMR_SWITCH_CAL_STICK_OFFSET], &cal);
        wmr_switch_set_calibration(hand, &cal);
        wmr_cfgmgr_set_blob(hand, blob, total);
        WMR_LOGI("switch", "%s handshake done: IMU %s, sticks left %s right %s; "
                 "%lu-byte FF13 blob",
                 controllers[hand].name, cal.valid ? "calibrated" : "default scales",
                 cal.stick_valid[WMR_HAND_LEFT] ? "calibrated" : "default",
                 cal.stick_valid[WMR_HAND_RIGHT] ? "calibrated" : "default",
                 (unsigned long) total);
    }
}

static void switch_handshake_start(controller_t *c){
    unsigned hand = (unsigned) (c - controllers);
    memset(&switch_handshakes[hand], 0, sizeof(switch_handshakes[hand]));
    /* Never decode a new controller with the previous one's factory calibration. */
    wmr_switch_set_calibration(hand, NULL);
#if WMR_CFG_SWITCH_HANDSHAKE
    wmr_switch_handshake_init(&switch_handshakes[hand]);
    switch_timer_arm();
    WMR_LOGI("switch", "%s handshake started", c->name);
#else
    WMR_LOGI("pair", "%s connected; Switch handshake disabled in this build", c->name);
#endif
}

static void switch_handshake_feed(unsigned hand, const uint8_t *frame, uint16_t length){
    if (!switch_handshake_active(hand)) return;
    if (!wmr_switch_handshake_on_reply(&switch_handshakes[hand], frame, length)) return;
    if (wmr_switch_handshake_ready(&switch_handshakes[hand])){
        switch_handshake_done(hand);
    } else if (wmr_switch_handshake_failed(&switch_handshakes[hand])){
        WMR_LOGW("switch", "%s handshake failed; reconnect to retry", controllers[hand].name);
    } else {
        switch_timer_arm();     /* send the next step after the reply */
    }
}

static void switch_handshake_abort(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    wmr_switch_handshake_abort(&switch_handshakes[hand]);
    /* The state machine is per connection; the calibration cache must not outlive it. */
    wmr_switch_set_calibration(hand, NULL);
}

static void switch_timer_fire(btstack_timer_source_t *timer){
    (void) timer;
    switch_timer_armed = false;
    bool more = false;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        wmr_switch_handshake_t *hs = &switch_handshakes[i];
        if (!switch_handshake_active(i)) continue;
        controller_t *c = &controllers[i];
        if (!c->cid || !c->descriptor_available){
            wmr_switch_handshake_abort(hs);
            continue;
        }
        if (hs->waiting) wmr_switch_handshake_tick(hs, WMR_SWITCH_HS_INTERVAL_MS);
        if (wmr_switch_handshake_failed(hs)){
            WMR_LOGW("switch", "%s sent no reply; handshake failed, reconnect to retry",
                     c->name);
            continue;
        }
        uint8_t out[WMR_SWITCH_OUTPUT_FRAME_SIZE];
        uint16_t len = 0;
        if (wmr_switch_handshake_next(hs, out, &len)){
            uint8_t status = hid_host_send_report(c->cid, out[0], &out[1],
                                                  (uint16_t) (len - 1));
            if (status != ERROR_CODE_SUCCESS){
                WMR_LOGW("switch", "%s subcommand not sent (0x%02x); giving up",
                         c->name, status);
                wmr_switch_handshake_abort(hs);
                continue;
            }
        }
        if (switch_handshake_active(i)) more = true;
    }
    if (more) switch_timer_arm();
}

static void disc_timer_fire(btstack_timer_source_t *timer);
static wmr_connect_result_t connect_hand_impl(unsigned hand);
static void disc_connect_next(void);
static void disc_connect_progress(void);
static void disc_pair_failed(unsigned hand, uint8_t status);
static void accept_incoming(controller_t *c, uint16_t cid);

/* ---- Controller-initiated link handoff (docs/DISCOVERY.md) ------ */

static wmr_linkwait_t linkwait[WMR_NUM_CONTROLLERS];
static btstack_timer_source_t linkwait_timer;
static bool linkwait_timer_armed;

static void linkwait_timer_fire(btstack_timer_source_t *timer);

static void linkwait_arm_timer(void){
    if (linkwait_timer_armed) return;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!linkwait[i].armed) continue;
        linkwait_timer_armed = true;
        btstack_run_loop_remove_timer(&linkwait_timer);
        btstack_run_loop_set_timer(&linkwait_timer, WMR_LINKWAIT_POLL_MS);
        btstack_run_loop_add_timer(&linkwait_timer);
        return;
    }
}

/* The controller opened the ACL itself (no HID attempt of ours is pending). Normal
 * reconnects encrypt and open the HID channel within about 100 ms; after the discovery
 * handoff the field log shows them staying flat, so watch the link and act on it. The
 * discovery connect phase pages the hands itself (connect_pending), so pairing is never
 * disturbed by this. */
static void linkwait_on_link_up(controller_t *c){
    if (!c || connect_pending || disc_phase != DISC_IDLE || c->cid || c->disconnecting) return;
    WMR_LOGI("pair", "%s ACL is up on its own; waiting for encryption and the HID channel",
             c->name);
    wmr_linkwait_start(&linkwait[(unsigned) (c - controllers)],
                       btstack_run_loop_get_time_ms());
    linkwait_arm_timer();
}

static void linkwait_timer_fire(btstack_timer_source_t *timer){
    (void) timer;
    linkwait_timer_armed = false;
    uint32_t now = btstack_run_loop_get_time_ms();
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        controller_t *c = &controllers[i];
        if (!linkwait[i].armed) continue;
        if (c->handle == HCI_CON_HANDLE_INVALID){
            wmr_linkwait_finish(&linkwait[i]);
            continue;
        }
        /* c->cid is set as soon as an incoming connection is accepted; the link only
         * counts as up when the HID channel opened (c->connected). */
        switch (wmr_linkwait_poll(&linkwait[i], c->encrypted, c->connected, now)){
            case WMR_LINKWAIT_ENCRYPT: {
                /* The controller normally starts encryption itself. When it does not,
                 * the host is the Classic master and can enable it with the stored key;
                 * the controller then opens its HID channel as usual. A link with no
                 * stored key is still pairing: leave it alone. */
                link_key_t key;
                link_key_type_t type;
                if (!gap_get_link_key_for_bd_addr(c->address, key, &type)){
                    WMR_LOGI("pair", "%s ACL is not encrypted after %u ms and has no stored "
                             "key; leaving it to pairing", c->name,
                             (unsigned) WMR_LINKWAIT_ENCRYPT_MS);
                    wmr_linkwait_finish(&linkwait[i]);
                    break;
                }
                WMR_LOGI("pair", "%s ACL is not encrypted after %u ms; requesting encryption",
                         c->name, (unsigned) WMR_LINKWAIT_ENCRYPT_MS);
                hci_send_cmd(&hci_set_connection_encryption, c->handle, 1);
                break;
            }
            case WMR_LINKWAIT_DROP: {
                /* An incoming HID connection may have been accepted and then never opened.
                 * No HID_SUBEVENT_CONNECTION_CLOSED follows for that, so the cid and the
                 * connect wait have to be released here or the next attempt hangs. */
                bool accepted = c->cid != 0 && !c->connected;
                unsigned hand = (unsigned) (c - controllers);
                WMR_LOGW("pair", "%s ACL stayed up without a HID channel for %u ms; "
                         "dropping it so the controller can reconnect", c->name,
                         (unsigned) WMR_LINKWAIT_DROP_MS);
                if (accepted){
                    c->cid = 0;
                    c->disconnecting = false;
                    c->descriptor_available = false;
                    if (connect_pending){
                        connect_pending = false;
                        disc_pair_failed(hand, 0);
                    }
                }
                gap_disconnect(c->handle);
                if (accepted) disc_connect_progress();
                break;
            }
            default:
                break;
        }
    }
    linkwait_arm_timer();
}

#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
/* True once the first hand has been streaming long enough, or forever after release. */
static bool stagger_gate_open(void){
    if (!stagger_active()) return true;
    if (stagger_released) return true;
    if (!stagger_first_reported) return false;
    if ((uint32_t) (btstack_run_loop_get_time_ms() - stagger_first_report_ms) < STAGGER_GATE_MS)
        return false;
    stagger_released = true;
    WMR_LOGI("stagger", "%s released at t=%lu s",
             controllers[stagger_second()].name,
             (unsigned long) (btstack_run_loop_get_time_ms() / 1000u));
    return true;
}

static bool stagger_blocks(unsigned hand){
    return stagger_active() && hand == stagger_second() && !stagger_gate_open();
}

static void stagger_arm(void){
    if (stagger_released || stagger_timer_armed) return;
    stagger_timer_armed = true;
    btstack_run_loop_remove_timer(&stagger_timer);
    btstack_run_loop_set_timer(&stagger_timer, STAGGER_RETRY_MS);
    btstack_run_loop_add_timer(&stagger_timer);
}

/* Log the hold once per hand and make sure a retry timer is running. */
static void stagger_hold(unsigned hand){
    if (!stagger_hold_logged[hand]){
        stagger_hold_logged[hand] = true;
        WMR_LOGI("stagger", "%s held until %s reports; first hand reports=%lu",
                 controllers[hand].name, controllers[stagger_first()].name,
                 controllers[stagger_first()].reports);
    }
    stagger_arm();
}

static bool stagger_pending(void){
    if (!stagger_active()) return false;
    if (stagger_pending_connect || stagger_pending_incoming_cid) return true;
    return disc_phase == DISC_CONNECT &&
           (disc_connect_mask & (1u << stagger_second())) != 0;
}

/* Called after the gate opens (or on every retry tick): resume the request that was
 * held. Incoming is preferred because the controller is already waiting. */
static void stagger_retry_pending(void){
    if (!stagger_active() || !stagger_gate_open()) return;
    if (stagger_pending_incoming_cid){
        if (connect_pending) return;
        uint16_t cid = stagger_pending_incoming_cid;
        stagger_pending_incoming_cid = 0;
        controller_t *c = &controllers[stagger_second()];
        if (c->cid == 0) accept_incoming(c, cid);
        else hid_host_decline_connection(cid);
        return;
    }
    if (disc_phase == DISC_CONNECT &&
        (disc_connect_mask & (1u << stagger_second())) != 0){
        disc_connect_next();
        return;
    }
    if (stagger_pending_connect){
        if (connect_pending) return;
        stagger_pending_connect = false;
        (void) connect_hand_impl(stagger_second());
    }
}

static void stagger_timer_fire(btstack_timer_source_t *timer){
    (void) timer;
    stagger_timer_armed = false;
    if (!stagger_active()) return;
    if (!stagger_gate_open()){
        stagger_arm();
        return;
    }
    stagger_retry_pending();
    if (stagger_pending()) stagger_arm();
}
#endif

void wmr_controller_reset_stagger(void){
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
    stagger_released = false;
    stagger_first_reported = false;
    stagger_first_report_ms = 0;
    stagger_pending_connect = false;
    stagger_pending_incoming_cid = 0;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++) stagger_hold_logged[i] = false;
    btstack_run_loop_remove_timer(&stagger_timer);
    stagger_timer_armed = false;
    WMR_LOGI("stagger", "runtime stagger=%u; gate state reset", stagger_mode());
#endif
}

void wmr_controller_init(wmr_report_sink_t sink){
    report_sink = sink;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        controller_t *c = &controllers[i];
        if (!c->override) continue;
        if (wmr_addr_parse(c->override, c->address)){
            c->source = WMR_ADDR_OVERRIDE;
            c->address_confirmed = true;    /* never stored, never dropped */
        } else {
            WMR_LOGW("boot", "%s compile-time address \"%s\" is not valid; ignored",
                     c->name, c->override);
        }
    }
    disc_timer.process = disc_timer_fire;
    linkwait_timer.process = linkwait_timer_fire;
    connect_watch_timer.process = connect_watch_fire;
    switch_timer.process = switch_timer_fire;
#if WMR_CFG_PSVR2_WAKE
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        psvr2_timers[i].read_timer.process = psvr2_read_timer_fire;
        btstack_run_loop_set_timer_context(&psvr2_timers[i].read_timer,
                                           &controllers[i]);
        psvr2_timers[i].response_timer.process = psvr2_response_timer_fire;
        btstack_run_loop_set_timer_context(&psvr2_timers[i].response_timer,
                                           &controllers[i]);
    }
#endif
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
    stagger_timer.process = stagger_timer_fire;
#endif
#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
    policy_timer.process = policy_timer_fire;
#endif
#if WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT
    /* BTstack only writes this for outgoing links where the bridge is master; the explicit
     * per-handle write below covers incoming links and the slave role too. */
    gap_set_link_supervision_timeout((uint16_t) WMR_CFG_CLASSIC_SUPERVISION_TIMEOUT);
#endif
    hid_host_init(descriptor_storage, sizeof(descriptor_storage));
    hid_host_register_packet_handler(hid_packet_handler);
    gap_register_classic_connection_filter(disc_accept_classic_connection);
}

int wmr_controller_hand_for_address(const uint8_t address[6]){
    controller_t *c = controller_for_address(address);
    return c ? (int) (c - controllers) : -1;
}

const char *wmr_controller_name(unsigned hand){
    return hand < WMR_NUM_CONTROLLERS ? controllers[hand].name : "?";
}

wmr_model_t wmr_controller_model(unsigned hand){
    return hand < WMR_NUM_CONTROLLERS ? controllers[hand].model : WMR_MODEL_COUNT;
}

uint16_t wmr_controller_cid(unsigned hand){
    return hand < WMR_NUM_CONTROLLERS ? controllers[hand].cid : 0;
}

const char *wmr_controller_address_source_name(wmr_addr_source_t source){
    switch (source){
        case WMR_ADDR_OVERRIDE: return "compile-time override";
        case WMR_ADDR_STORED:   return "discovered, stored";
        default:                return "not discovered yet";
    }
}

void wmr_controller_get_status(unsigned hand, wmr_controller_status_t *out){
    memset(out, 0, sizeof(*out));
    if (hand >= WMR_NUM_CONTROLLERS) return;
    out->connected            = controllers[hand].connected;
    out->connecting           = (controllers[hand].cid != 0 && !controllers[hand].connected) ||
                                (disc_phase == DISC_CONNECT && (disc_connect_mask & (1u << hand)) != 0);
    out->descriptor_available = controllers[hand].descriptor_available;
    out->reports              = (uint32_t) controllers[hand].reports;
    out->other_reports        = (uint32_t) controllers[hand].other_reports;
    out->address_source       = controllers[hand].source;
    out->model                = controllers[hand].model;
    memcpy(out->address, controllers[hand].address, 6);
}

/* ---- Console-driven requests ------------------------------------------- */

static wmr_connect_result_t connect_hand_impl(unsigned hand){
    controller_t *c = &controllers[hand];
    if (!WMR_BRIDGE_HAND_ENABLED(hand)){
        WMR_LOGW("pair", "%s is not served by this build (WMR_CFG_BRIDGE_HANDS=%d)",
                 c->name, WMR_CFG_BRIDGE_HANDS);
        return WMR_CONNECT_NOT_ENABLED;
    }
    if (!stack_ready){ WMR_LOGW("pair", "Bluetooth stack is not ready"); return WMR_CONNECT_BUSY; }
    if (c->source == WMR_ADDR_NONE){
        WMR_LOGW("pair", "%s has no address; put it in pairing mode and press d", c->name);
        return WMR_CONNECT_NO_ADDRESS;
    }
    if (idle_reconnect_blocked(c)){
        WMR_LOGW("pair", "%s is in its idle power-off cooldown; not reconnecting yet",
                 c->name);
        return WMR_CONNECT_BUSY;
    }
    switch (wmr_controller_connect_gate(c->cid != 0, c->disconnecting)){
        case WMR_CONNECT_GATE_ACK:
            /* CONNECT is also the companion's reconnect button. A hand whose HID channel
             * is already open, or still opening, is exactly what the caller asked for:
             * acknowledge it instead of returning BUSY and leaving the companion to retry.
             * The FF17 status still shows the real connected/connecting flags. */
            WMR_LOGI("pair", "%s is already open or opening (cid=%u); connect is a no-op",
                     c->name, c->cid);
            return WMR_CONNECT_OK;
        case WMR_CONNECT_GATE_CLOSING:
            /* The previous disconnect has not completed, so cid still names a channel
             * that is closing. Nothing would open if this returned OK. */
            WMR_LOGW("pair", "%s is still closing (cid=%u); retry when it has closed",
                     c->name, c->cid);
            return WMR_CONNECT_BUSY;
        default:
            break;
    }
    if (c->disconnecting && c->handle != HCI_CON_HANDLE_INVALID){
        WMR_LOGW("pair", "%s ACL is still closing (handle=0x%04x); retry when it has closed",
                 c->name, c->handle);
        return WMR_CONNECT_BUSY;
    }
    if (connect_pending){
        WMR_LOGW("pair", "another connection or discovery is still in progress");
        return WMR_CONNECT_BUSY;
    }
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
    if (stagger_blocks(hand)){
        stagger_hold(hand);
        stagger_pending_connect = true;
        return WMR_CONNECT_BUSY;
    }
    if (stagger_active() && hand == stagger_second()) stagger_pending_connect = false;
#endif
    c->reports = 0;
    c->other_reports = 0;
    c->descriptor_available = false;
    connect_watch_stop();
    connect_watch_owner = c;
    connect_pending = true;
    WMR_LOGI("pair", "connecting %s at %s", c->name, bd_addr_to_str(c->address));
    uint8_t status = hid_host_connect(c->address, HID_PROTOCOL_MODE_REPORT, &c->cid);
    if (status != ERROR_CODE_SUCCESS){
        WMR_LOGW("pair", "%s connect request failed: %s (0x%02x)",
                 c->name, pair_status_text(status), status);
        c->cid = 0;
        c->disconnecting = false;
        connect_pending = false;
        connect_watch_stop();
        return WMR_CONNECT_BUSY;
    }
    if (c->handle != HCI_CON_HANDLE_INVALID) connect_watch_start(c, c->handle);
    return WMR_CONNECT_OK;
}

wmr_connect_result_t wmr_controller_connect(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return WMR_CONNECT_BUSY;
    if (disc_phase == DISC_INQUIRY || disc_phase == DISC_NAMES){
        WMR_LOGW("pair", "discovery is running; wait for it to finish before connecting");
        return WMR_CONNECT_BUSY;
    }
    return connect_hand_impl(hand);
}

wmr_disconnect_result_t wmr_controller_disconnect(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return WMR_DISCONNECT_NOT_CONNECTED;
    controller_t *c = &controllers[hand];
    if (!c->cid && c->handle == HCI_CON_HANDLE_INVALID){
        WMR_LOGW("pair", "%s has no connection to close", c->name);
        return WMR_DISCONNECT_NOT_CONNECTED;
    }
    c->disconnecting = true;
    /* Drop the ACL link, not just the HID channel: WMR controllers reopen HID at once
     * over a still-open ACL (docs/DISCOVERY.md). Fall back to HID-only when the handle
     * is not known yet. */
    if (c->handle != HCI_CON_HANDLE_INVALID) gap_disconnect(c->handle);
    else hid_host_disconnect(c->cid);
    return WMR_DISCONNECT_OK;
}

void wmr_controller_idle_power_off(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    controller_t *c = &controllers[hand];
    c->idle_power_off_ms = btstack_run_loop_get_time_ms();
    WMR_LOGI("pair", "%s idle; disconnecting so it powers off, reconnects declined for %u ms",
             c->name, (unsigned) WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS);
    if (c->cid) c->disconnecting = true;
    if (c->handle != HCI_CON_HANDLE_INVALID) gap_disconnect(c->handle);
    else if (c->cid) hid_host_disconnect(c->cid);
}

wmr_bond_reset_result_t wmr_controller_forget_bond(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return WMR_BOND_RESET_BUSY;
    controller_t *c = &controllers[hand];
    if (connect_pending || c->cid != 0 || c->connected) return WMR_BOND_RESET_BUSY;
    if (c->source == WMR_ADDR_NONE) return WMR_BOND_RESET_NO_ADDRESS;
    gap_drop_link_key_for_bd_addr(c->address);
    return WMR_BOND_RESET_OK;
}

/* ---- Discovery ----------------------------------------------------------- */

/* Wait before another discovery attempt. Used when an inquiry cannot start (the radio is
 * busy with a connection) and when a run ends with a hand still missing: the controller may
 * only be put in pairing mode after the run, so giving up until the next reboot is wrong.
 * Bounded, because an inquiry shares the radio with a controller that is already streaming;
 * after WMR_CFG_DISCOVERY_RETRIES extra bursts, discovery waits for the console (`d`).
 * With auto-start compiled out, discovery is only ever started by the console. */
#if WMR_CFG_DISCOVERY_AUTOSTART
static unsigned disc_retries;

static void disc_schedule_retry(void){
    if (disc_retries >= WMR_CFG_DISCOVERY_RETRIES){
        WMR_LOGW("pair", "discovery gave up after %u retry burst(s); put the controller "
                 "in pairing mode and press d", disc_retries);
        disc_retries = 0;      /* the next `d` starts with a fresh budget */
        disc_phase = DISC_IDLE;
        btstack_run_loop_remove_timer(&disc_timer);
        return;
    }
    disc_retries++;
    disc_phase = DISC_IDLE;
    btstack_run_loop_remove_timer(&disc_timer);
    btstack_run_loop_set_timer(&disc_timer, WMR_CFG_DISCOVERY_RETRY_MS);
    btstack_run_loop_add_timer(&disc_timer);
    WMR_LOGI("pair", "discovery will try again in %u s",
             (unsigned) (WMR_CFG_DISCOVERY_RETRY_MS / 1000));
}
#endif

/* One line per served hand after a discovery run, so the serial monitor says
 * what is ready and what still needs a person. */
static void disc_pair_summary(void){
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!WMR_BRIDGE_HAND_ENABLED(i)) continue;
        const controller_t *c = &controllers[i];
        if (c->connected && c->descriptor_available){
            WMR_LOGI("pair", "%s ready at %s (%s)", c->name, bd_addr_to_str(c->address),
                     wmr_model_name(c->model));
        } else if (c->connected){
            WMR_LOGI("pair", "%s link is up at %s; waiting for the HID descriptor",
                     c->name, bd_addr_to_str(c->address));
        } else if (c->source != WMR_ADDR_NONE){
            WMR_LOGI("pair", "%s is known at %s (%s) but not connected; press %c to reconnect",
                     c->name, bd_addr_to_str(c->address),
                     wmr_controller_address_source_name(c->source),
                     i == WMR_HAND_LEFT ? 'l' : 'r');
        } else {
            WMR_LOGW("pair", "%s is not paired; put it in pairing mode and press d", c->name);
        }
    }
}

static void disc_arm_timer(uint32_t ms){
    btstack_run_loop_remove_timer(&disc_timer);
    btstack_run_loop_set_timer(&disc_timer, ms);
    btstack_run_loop_add_timer(&disc_timer);
}

static void disc_finish(void){
    disc_phase = DISC_IDLE;
    /* An ACL that came up while the run was still finishing has no pending connect any
     * more; watch it from here so the handoff cannot leave it without encryption/HID. */
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].handle != HCI_CON_HANDLE_INVALID && !controllers[i].cid)
            linkwait_on_link_up(&controllers[i]);
    }
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    disc_reserve_radio = false;
    disc_release_wait = false;
    disc_connect_release = false;
#endif
    btstack_run_loop_remove_timer(&disc_timer);
    bool missing = false;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        /* A hand that regained its address some other way during the run (an incoming
         * connection sets WMR_ADDR_STORED) is not missing: disc.found[] stays false for it,
         * but reporting it and scheduling a retry would invite a needless `F` that wipes a
         * working bond. A hand actually dropped by disc_pair_failed() has source NONE here
         * and is still reported. */
        if (controllers[i].source != WMR_ADDR_NONE) continue;
        if (!wmr_discovery_hand_missing(&disc, (int) i)) continue;
        if (disc.found[i]){
            WMR_LOGW("pair", "%s was found but did not pair after %u attempt(s)",
                     controllers[i].name, disc_pair_attempts[i]);
        } else {
            WMR_LOGW("pair", "%s was not found after %u inquiry round(s)",
                     controllers[i].name, disc_round);
        }
        missing = true;
    }
    WMR_LOGI("pair", "discovery finished");
    wmr_transport_advertising_ready("discovery finished");
    disc_pair_summary();
#if WMR_CFG_DISCOVERY_AUTOSTART
    if (missing){
        disc_schedule_retry();
    } else {
        disc_retries = 0;
    }
#else
    (void) missing;
#endif
}

static void disc_inquiry_begin(void){
    char wanted[32] = "";
    size_t used = 0;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!disc.wanted[i] || disc.found[i]) continue;
        int written = snprintf(wanted + used, sizeof(wanted) - used, "%s%s",
                               used ? "/" : "", controllers[i].name);
        if (written < 0) break;
        used += (size_t) written;
        if (used >= sizeof(wanted)) break;
    }
    WMR_LOGI("pair", "inquiry round %u/%u (%u x 1.28 s), looking for %s; "
             "put the controller in pairing mode",
             disc_round, WMR_CFG_DISCOVERY_ROUNDS, WMR_CFG_DISCOVERY_INQUIRY_LEN,
             wanted[0] ? wanted : "no hand");
    int rc = gap_inquiry_start(WMR_CFG_DISCOVERY_INQUIRY_LEN);
    if (rc != 0){
        WMR_LOGW("pair", "inquiry could not start (rc=%d)", rc);
#if WMR_CFG_DISCOVERY_AUTOSTART
        disc_schedule_retry();
#else
        disc_finish();
#endif
    }
}

#if WMR_CFG_DISCOVERY_RESERVE_RADIO
/* Drop a connected hand's ACL and report whether a link was asked to go. Closing the HID
 * channel alone is not enough: the controller reopens it at once over the still-open ACL
 * (2026-10-26 field log, 0.2.3), so the radio stays occupied and the next page fails with
 * HCI 0x09. `why` completes "LEFT disconnects ...; it reconnects afterwards". */
static bool disc_disconnect_hands(const char *why){
    bool dropped = false;
    for (unsigned h = 0; h < WMR_NUM_CONTROLLERS; h++){
        controller_t *c = &controllers[h];
        if (!WMR_BRIDGE_HAND_ENABLED(h)) continue;
        if (!c->cid && c->handle == HCI_CON_HANDLE_INVALID) continue;
        WMR_LOGI("pair", "%s disconnects %s; it reconnects afterwards", c->name, why);
        if (c->cid) c->disconnecting = true;
        if (c->handle != HCI_CON_HANDLE_INVALID){
            dropped = true;
            gap_disconnect(c->handle);
        } else {
            hid_host_disconnect(c->cid);
        }
    }
    return dropped;
}
#endif

static void disc_inquiry_round(void){
    disc_round++;
    wmr_discovery_begin_round(&disc);
    disc_phase = DISC_INQUIRY;
    disc_round_results = disc.results;
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    /* A hand that connected in an earlier round would otherwise stream through this one
     * and share the radio with the inquiry and its name requests, which is how the second
     * controller stays unheard. The inquiry starts once the link has gone; the connection
     * filter refuses the controller meanwhile. It reconnects afterwards, unless the bound
     * is reached: after WMR_CFG_DISCOVERY_RESERVE_ROUNDS the working hand is allowed back
     * while the remaining rounds look for the missing one. */
    bool dropped = false;
    if (disc_reserve_radio && disc_round <= WMR_CFG_DISCOVERY_RESERVE_ROUNDS){
        char why[64];
        snprintf(why, sizeof(why), "for inquiry round %u (radio reserved for pairing)",
                 disc_round);
        dropped = disc_disconnect_hands(why);
    } else if (disc_reserve_radio && !disc_reserve_limit_logged){
        disc_reserve_limit_logged = true;
        WMR_LOGI("pair", "radio reservation ended after %u round(s); a connected hand may "
                 "stay while the remaining rounds look for the missing one",
                 (unsigned) WMR_CFG_DISCOVERY_RESERVE_ROUNDS);
    }
    if (dropped){
        disc_release_wait = true;
        disc_arm_timer(WMR_CFG_DISCOVERY_RELEASE_MS);
        return;
    }
#endif
    disc_inquiry_begin();
}

/* After a round's connections are done: another round if a hand is still missing. A hand
 * that acquired its address from an incoming connection during the round is not worth
 * another inquiry even though disc.found[] stayed false, so it is skipped here as well as
 * in disc_finish() (wmr_discovery_incomplete() itself only describes the discovery state). */
static void disc_after_connects(void){
    bool missing = false;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!disc.wanted[i] || disc.found[i]) continue;
        if (controllers[i].source == WMR_ADDR_NONE) missing = true;
    }
    if (missing && disc_round < WMR_CFG_DISCOVERY_ROUNDS){
        disc_inquiry_round();
        return;
    }
    disc_finish();
}

/* Connect the hands found in this round one at a time (the controller is in pairing mode,
 * so this also pairs it). Runs again from the timer whenever an attempt ends. */
static void disc_connect_next(void){
    if (disc_phase != DISC_CONNECT || connect_pending) return;
    disc_pair_wait = false;
    while (disc_connect_mask){
        unsigned hand;
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
        /* With the gate closed, connect the first hand even when it is RIGHT and the
         * normal round order would have picked LEFT (the held hand) first. */
        if (stagger_active() && !stagger_released &&
            (disc_connect_mask & (1u << stagger_first())) != 0){
            hand = stagger_first();
        } else {
            hand = disc_connect_mask & 1u ? 0u : 1u;
        }
#else
        hand = disc_connect_mask & 1u ? 0u : 1u;
#endif
        if (!WMR_BRIDGE_HAND_ENABLED(hand)){
            /* The excluded hand is never a discovery candidate, but keep the mask clean if
             * a mask bit ever arrives from another path. */
            disc_connect_mask &= ~(1u << hand);
            continue;
        }
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
        if (stagger_blocks(hand)){
            /* Leave the bit in the mask; the stagger timer resumes this round. */
            stagger_hold(hand);
            stagger_pending_connect = true;
            return;
        }
#endif
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
        /* The page for this hand needs the ACL slot. A hand that connected earlier in this
         * connect phase still holds one (the field log shows RIGHT failing with HCI 0x09
         * on every attempt while LEFT streamed). Drop it, wait for the link to go, then
         * page; the connection filter keeps it out until the run ends. */
        if (!disc_connect_release){
            char why[64];
            snprintf(why, sizeof(why), "before the radio pages %s", controllers[hand].name);
            if (disc_disconnect_hands(why)){
                disc_connect_release = true;
                disc_arm_timer(WMR_CFG_DISCOVERY_RELEASE_MS);
                return;                     /* the hand stays in disc_connect_mask */
            }
        }
        disc_connect_release = false;
#endif
        disc_connect_mask &= ~(1u << hand);
        if (controllers[hand].cid || controllers[hand].connected) continue;
        wmr_connect_result_t r = connect_hand_impl(hand);
        if (r == WMR_CONNECT_OK) return;               /* progress arrives as HID events */
        if (r == WMR_CONNECT_NOT_ENABLED || r == WMR_CONNECT_NO_ADDRESS) continue;
        /* connect_pending was false on entry and the request was refused outright: count
         * this as a failed pairing attempt instead of silently ending the round. */
        disc_pair_failed(hand, 0);
        if (disc_pair_mask & (1u << hand)){
            disc_connect_progress();                   /* retry after the pairing delay */
            return;
        }
    }
    disc_after_connects();
}

static void disc_timer_fire(btstack_timer_source_t *timer){
    (void)timer;
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    if (disc_phase == DISC_INQUIRY && disc_release_wait){
        disc_release_wait = false;
        disc_inquiry_begin();
        return;
    }
#endif
    if (disc_phase == DISC_CONNECT){
        disc_connect_next();
        return;
    }
    /* Automatic start after boot, for a served hand that has no address. */
    bool known[WMR_NUM_CONTROLLERS];
    known_hands(known);
    bool need_discovery = false;
    for (unsigned h = 0; h < WMR_NUM_CONTROLLERS; h++){
        if (WMR_BRIDGE_HAND_ENABLED(h) && !known[h]) need_discovery = true;
    }
    if (disc_phase == DISC_IDLE && need_discovery){
        if (wmr_controller_discover() == WMR_DISCOVERY_BUSY){
#if WMR_CFG_DISCOVERY_AUTOSTART
            /* A connection (or an incoming name check) still holds the radio; the retry
             * must not be the last one, or a hand would stay missing until the next boot. */
            disc_schedule_retry();
#endif
        }
    }
}

/* Called whenever a connection attempt ends (descriptor, failure, close). A pairing failure
 * waits its retry delay before the next attempt, so the controller can leave the failed
 * link; other progress uses the short delay as before. */
static void disc_connect_progress(void){
    if (disc_phase != DISC_CONNECT) return;
    disc_arm_timer(disc_pair_wait ? disc_pair_retry_ms : 100);
}

/* A connect attempt for a hand learned in this run did not end in a connection. Retry the
 * same address a bounded number of times; if that does not work, drop an address that has
 * no link key (it never paired) and mark the hand unusable so this run ends and a later run
 * can look for it again. An address with a link key is kept: it is paired, just not
 * connected. */
static void disc_pair_failed(unsigned hand, uint8_t status){
    if (disc_phase != DISC_CONNECT) return;
    if (!(disc_pair_mask & (1u << hand))) return;
    controller_t *c = &controllers[hand];
    disc_pair_attempts[hand]++;
    disc_pair_retry_ms = (status == ERROR_CODE_CONNECTION_LIMIT_EXCEEDED)
                         ? WMR_CFG_PAIR_BUSY_RETRY_MS : WMR_CFG_PAIR_RETRY_MS;
    if (status == ERROR_CODE_CONNECTION_LIMIT_EXCEEDED){
        WMR_LOGW("pair", "no free ACL slot for %s (HCI 0x09); waiting %u ms for the other "
                 "link to go", c->name, (unsigned) WMR_CFG_PAIR_BUSY_RETRY_MS);
    }
    if (disc_pair_attempts[hand] < (unsigned) WMR_CFG_PAIR_ATTEMPTS){
        WMR_LOGW("pair", "%s did not connect (attempt %u/%u); retrying %s in %u ms",
                 c->name, disc_pair_attempts[hand], (unsigned) WMR_CFG_PAIR_ATTEMPTS,
                 bd_addr_to_str(c->address), (unsigned) disc_pair_retry_ms);
        disc_connect_mask |= 1u << hand;
        disc_pair_wait = true;
        return;
    }
    disc_pair_mask &= ~(1u << hand);
    if (address_is_confirmed(c)){
        WMR_LOGW("pair", "%s did not connect after %u attempt(s); stored address kept",
                 c->name, disc_pair_attempts[hand]);
        addresses_save();
        return;
    }
    WMR_LOGE("pair", "%s did not pair after %u attempt(s); address forgotten. "
             "Put it in pairing mode and press d", c->name, disc_pair_attempts[hand]);
    c->source = WMR_ADDR_NONE;
    c->model = WMR_MODEL_WMR;
    memset(c->address, 0, sizeof(bd_addr_t));
    /* Keep the match on record so this run ends instead of spending the remaining inquiry
     * rounds on a controller that is not in pairing mode; the end-of-run retry and `d`
     * start a fresh run that looks for it again. */
    wmr_discovery_hand_unusable(&disc, (int) hand);
}

/* The round's inquiry and name requests are done: keep what was found and connect it. The
 * address is not stored until it is confirmed (see address_is_confirmed). */
static void disc_round_done(void){
    disc_connect_mask = 0;
    bool changed = false;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!WMR_BRIDGE_HAND_ENABLED(i)) continue;
        if (!disc.found[i] || controllers[i].source != WMR_ADDR_NONE) continue;
        memcpy(controllers[i].address, disc.found_address[i], 6);
        controllers[i].model = disc.found_model[i];
        controllers[i].source = WMR_ADDR_STORED;
        controllers[i].address_confirmed = false;
        disc_connect_mask |= 1u << i;
        disc_pair_mask |= 1u << i;
        disc_pair_attempts[i] = 0;
        changed = true;
    }
    if (changed) addresses_save();      /* only hands with a link key are stored */
    /* Say what the round actually heard, so "not found" is distinguishable from "heard but
     * the name request failed" in a field log. */
    char missing[32] = "";
    size_t missing_used = 0;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (!WMR_BRIDGE_HAND_ENABLED(i) || !disc.wanted[i] || disc.found[i]) continue;
        if (controllers[i].source != WMR_ADDR_NONE) continue;
        int written = snprintf(missing + missing_used, sizeof(missing) - missing_used, "%s%s",
                               missing_used ? "/" : "", controllers[i].name);
        if (written < 0) break;
        missing_used += (size_t) written;
        if (missing_used >= sizeof(missing)) break;
    }
    if (missing[0]){
        WMR_LOGW("pair", "inquiry round %u/%u heard %u device response(s); %s not found",
                 disc_round, WMR_CFG_DISCOVERY_ROUNDS, disc.results - disc_round_results,
                 missing);
    }
    disc_phase = DISC_CONNECT;
    /* Give the controller time to release the link it used for the last remote name
     * request: a page sent during that window fails at once with HCI 0x09. */
    disc_arm_timer(WMR_CFG_DISCOVERY_CONNECT_DELAY_MS);
}

static void disc_next_name(void){
    if (name_purpose != NAME_NONE) return;     /* an incoming check is using the slot */
    const wmr_discovery_device_t *dev = wmr_discovery_next_name_request(&disc);
    if (!dev){
        disc_round_done();
        return;
    }
    memcpy(name_address, dev->address, 6);
    name_purpose = NAME_FOR_DISCOVERY;
    /* Bit 15 marks the clock offset from the inquiry result as valid. */
    if (gap_remote_name_request(name_address, dev->page_scan_repetition_mode,
                                (uint16_t) (dev->clock_offset | 0x8000u)) != 0){
        name_purpose = NAME_NONE;
        wmr_discovery_on_name(&disc, name_address, NULL, 0);
        disc_next_name();
    }
}

static void disc_log(wmr_disc_result_t r, const bd_addr_t address, const char *how){
    switch (r){
        case WMR_DISC_MATCHED:
            for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
                if (disc.found[i] && memcmp(disc.found_address[i], address, 6) == 0)
                    WMR_LOGI("pair", "found %s at %s (%s, model %s)", controllers[i].name,
                             bd_addr_to_str(address), how, wmr_model_name(disc.found_model[i]));
            }
            break;
        case WMR_DISC_DUPLICATE:
            WMR_LOGW("pair", "another controller at %s has the same name; using the first one. "
                     "Keep only one controller of each hand in pairing mode", bd_addr_to_str(address));
            break;
        case WMR_DISC_ALREADY_KNOWN:
            WMR_LOGW("pair", "%s has a controller name but that hand already has an address; ignored",
                     bd_addr_to_str(address));
            break;
        case WMR_DISC_QUEUE_FULL:
            WMR_LOGW("pair", "too many unnamed devices in range; skipped %s",
                     bd_addr_to_str(address));
            break;
        default:
            break;
    }
}

static void disc_on_inquiry_result(const uint8_t *packet){
    if (disc_phase != DISC_INQUIRY) return;
    wmr_discovery_device_t dev;
    gap_event_inquiry_result_get_bd_addr(packet, dev.address);
    dev.page_scan_repetition_mode = gap_event_inquiry_result_get_page_scan_repetition_mode(packet);
    dev.clock_offset = gap_event_inquiry_result_get_clock_offset(packet);
    const uint8_t *name = NULL;
    size_t len = 0;
    if (gap_event_inquiry_result_get_name_available(packet)){
        name = gap_event_inquiry_result_get_name(packet);
        len = gap_event_inquiry_result_get_name_len(packet);
    }
    disc_log(wmr_discovery_on_inquiry_result(&disc, &dev, name, len), dev.address, "name in inquiry response");
    if (!wmr_discovery_incomplete(&disc)) gap_inquiry_stop();     /* INQUIRY_COMPLETE follows */
}

wmr_discovery_start_result_t wmr_controller_discover(void){
    if (!stack_ready){
        WMR_LOGW("pair", "Bluetooth stack is not ready; cannot start discovery");
        return WMR_DISCOVERY_BUSY;
    }
    if (disc_phase != DISC_IDLE){
        WMR_LOGI("pair", "discovery is already running");
        return WMR_DISCOVERY_BUSY;
    }
    if (connect_pending || name_purpose != NAME_NONE){
        WMR_LOGW("pair", "a connection attempt is pending; try discovery again when it ends");
        return WMR_DISCOVERY_BUSY;
    }
    bool known[WMR_NUM_CONTROLLERS];
    known_hands(known);
    wmr_discovery_start(&disc, known);
    if (!wmr_discovery_incomplete(&disc)){
        if (WMR_CFG_BRIDGE_HANDS == 0){
            WMR_LOGI("pair", "LEFT and RIGHT addresses are known; nothing to discover "
                     "(F forgets the stored addresses)");
        } else {
            WMR_LOGI("pair", "the served controller address is known; nothing to discover "
                     "(F forgets the stored address)");
        }
        return WMR_DISCOVERY_NOTHING_TO_DO;
    }
    disc_round = 0;
    disc_pair_mask = 0;
    disc_pair_wait = false;
    disc_pair_retry_ms = WMR_CFG_PAIR_RETRY_MS;
    disc_incoming_rejected = false;
    memset(disc_pair_attempts, 0, sizeof(disc_pair_attempts));
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    disc_release_wait = false;
    disc_connect_release = false;
    /* Discovery only starts while a hand is missing, so every round of this run gets a quiet
     * radio. A hand that connects in a later round is disconnected again at the start of the
     * next one (disc_inquiry_round): otherwise it streams through the remaining rounds and
     * the controller in pairing mode is never heard. It reconnects by itself (or with
     * `l`/`r`) once the run ends. */
    disc_reserve_radio = true;
    disc_hold_logged = false;
    disc_reserve_limit_logged = false;
#endif
    disc_inquiry_round();
    return WMR_DISCOVERY_STARTED;
}

wmr_forget_result_t wmr_controller_forget_addresses(void){
    if (disc_phase != DISC_IDLE || connect_pending || name_purpose != NAME_NONE) return WMR_FORGET_BUSY;
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].cid || controllers[i].connected) return WMR_FORGET_BUSY;
    }
    for (unsigned i = 0; i < WMR_NUM_CONTROLLERS; i++){
        if (controllers[i].source != WMR_ADDR_STORED) continue;
        controllers[i].source = WMR_ADDR_NONE;
        controllers[i].address_confirmed = false;
        memset(controllers[i].address, 0, sizeof(bd_addr_t));
    }
    const btstack_tlv_t *tlv = NULL;
    void *context = NULL;
    btstack_tlv_get_instance(&tlv, &context);
    if (tlv) tlv->delete_tag(context, WMR_CFG_ADDR_TLV_TAG);
    saved_addr_record_known = false;
    print_addresses();
    return WMR_FORGET_OK;
}

void wmr_controller_print_addresses(void){
    print_addresses();
}

/* ---- Unknown incoming connections ---------------------------------------- */

static void accept_incoming(controller_t *c, uint16_t cid){
    unsigned hand = (unsigned) (c - controllers);
    if (!WMR_BRIDGE_HAND_ENABLED(hand)){
        WMR_LOGW("pair", "%s is not served by this build (WMR_CFG_BRIDGE_HANDS=%d); declining",
                 c->name, WMR_CFG_BRIDGE_HANDS);
        hid_host_decline_connection(cid);
        return;
    }
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
    if (stagger_blocks(hand)){
        /* Keep the HID channel queued, but do not call hid_host_accept_connection():
         * the controller must not start its report/reconnect sequence before the gate. */
        stagger_hold(hand);
        stagger_pending_incoming_cid = cid;
        return;
    }
    if (stagger_active() && hand == stagger_second()){
        stagger_pending_incoming_cid = 0;
        stagger_pending_connect = false;
    }
#endif
    c->cid = cid;
    c->connected = false;
    c->disconnecting = false;
    c->descriptor_available = false;
    c->reports = 0;
    c->other_reports = 0;
    connect_watch_stop();
    unknown_acl_clear(c->handle);
    connect_pending = true;
    WMR_LOGI("pair", "%s accepts the controller's incoming HID connection (cid=%u)",
             c->name, cid);
    hid_host_accept_connection(cid, HID_PROTOCOL_MODE_REPORT);
}

static void incoming_resolved(const uint8_t *name, size_t len){
    uint16_t cid = incoming_cid;
    hci_con_handle_t handle = incoming_con_handle;
    incoming_cid = 0;
    connect_pending = false;
    unknown_acl_clear(handle);
    disc_connect_progress();                    /* a discovery connect may have been waiting */
    if (!cid){
        /* The channel closed while the name was requested; the ACL may still be there. */
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    bool known[WMR_NUM_CONTROLLERS];
    known_hands(known);
    int hand = wmr_discovery_incoming_hand(known, name, len);
    if (hand < 0){
        WMR_LOGW("pair", "incoming %s has name \"%.*s\", which is not a controller "
                 "without an address; declining", bd_addr_to_str(name_address),
                 name ? (int) len : 0, name ? (const char *) name : "");
        hid_host_decline_connection(cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    controller_t *c = &controllers[hand];
    memcpy(c->address, name_address, 6);
    c->handle = incoming_con_handle;
    c->model = wmr_discovery_model_for_name(name, len);
    c->source = WMR_ADDR_STORED;
    c->address_confirmed = true;    /* the ACL came up from this address: it is usable */
    WMR_LOGI("pair", "incoming controller identified as %s at %s (model %s)",
             c->name, bd_addr_to_str(c->address), wmr_model_name(c->model));
    addresses_save();
    /* The ACL link came up before the address was known, so link diagnostics missed it. */
    wmr_linkdiag_link_identified((unsigned) hand, incoming_con_handle);
    link_supervision_apply(incoming_con_handle, c);
#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
    /* The HCI connection-complete event could not name this hand yet. */
    policy_link_opened((unsigned) hand, incoming_con_handle, c->address);
#endif
    accept_incoming(c, cid);
}

static void on_remote_name(const uint8_t *packet){
    bd_addr_t address;
    hci_event_remote_name_request_complete_get_bd_addr(packet, address);
    if (name_purpose == NAME_NONE || memcmp(address, name_address, 6) != 0) return;
    const name_purpose_t purpose = name_purpose;
    name_purpose = NAME_NONE;
    const uint8_t *name = NULL;
    size_t len = 0;
    if (hci_event_remote_name_request_complete_get_status(packet) == ERROR_CODE_SUCCESS){
        name = (const uint8_t *) hci_event_remote_name_request_complete_get_remote_name(packet);
        while (len < 248 && name[len]) len++;
    }
    if (purpose == NAME_FOR_INCOMING){
        incoming_resolved(name, len);
        if (disc_phase == DISC_NAMES) disc_next_name();
        return;
    }
    if (!name){
        WMR_LOGW("pair", "no name from %s; asking again in the next round",
                 bd_addr_to_str(address));
    }
    disc_log(wmr_discovery_on_name(&disc, address, name, len), address, "remote name");
    if (disc_phase == DISC_NAMES) disc_next_name();
}

/* ---- Classic link role logging ------------------------------------------ */

/* One parseable line per link, for the contention-2 REF runs. The
 * role is whatever BTstack currently has cached for the handle: at connection
 * complete that can still be unknown, and the role-change event fills it in.
 * Logging only: no policy, role request or link state is changed here. */
static void log_link_role(const bd_addr_t address, uint8_t status, hci_role_t role,
                          const char *event){
    int hand = wmr_controller_hand_for_address(address);
    WMR_LOGI("link", "%s role: address=%s role=%s status=0x%02x event=%s t_ms=%lu",
             hand >= 0 ? wmr_controller_name((unsigned) hand) : "?",
             bd_addr_to_str(address), role_name(role), status, event,
             (unsigned long) btstack_run_loop_get_time_ms());
}

/* ---- HCI events --------------------------------------------------------- */

void wmr_controller_on_hci_event(uint8_t *packet, uint16_t size){
    (void)size;
    bd_addr_t address;
    switch (hci_event_packet_get_type(packet)){
        case BTSTACK_EVENT_STATE:
            stack_ready = btstack_event_state_get_state(packet) == HCI_STATE_WORKING;
            if (stack_ready){
                addresses_load();
                print_addresses();
#if WMR_CFG_DISCOVERY_AUTOSTART
                btstack_run_loop_remove_timer(&disc_timer);
                btstack_run_loop_set_timer(&disc_timer, WMR_CFG_DISCOVERY_START_DELAY_MS);
                btstack_run_loop_add_timer(&disc_timer);
#endif
            }
            break;
        case GAP_EVENT_INQUIRY_RESULT:
            disc_on_inquiry_result(packet);
            break;
        case GAP_EVENT_INQUIRY_COMPLETE:
            if (disc_phase == DISC_INQUIRY){
                disc_phase = DISC_NAMES;
                disc_next_name();
            }
            break;
        case HCI_EVENT_REMOTE_NAME_REQUEST_COMPLETE:
            on_remote_name(packet);
            break;
        case HCI_EVENT_CONNECTION_COMPLETE: {
            uint8_t status = hci_event_connection_complete_get_status(packet);
            hci_event_connection_complete_get_bd_addr(packet, address);
            hci_con_handle_t handle = hci_event_connection_complete_get_connection_handle(packet);
            hci_role_t role = HCI_ROLE_INVALID;
            controller_t *c = controller_for_address(address);
            if (status == ERROR_CODE_SUCCESS && c && idle_reconnect_blocked(c)){
                WMR_LOGW("pair", "%s reconnected during its idle power-off cooldown; "
                         "dropping the link", c->name);
                gap_disconnect(handle);
                break;
            }
            if (status == ERROR_CODE_SUCCESS && c && c->disconnecting){
                WMR_LOGW("pair", "%s link came up while its disconnect completes; "
                         "dropping it", c->name);
                /* Record the handle being dropped if none is tracked, so its
                 * HCI_EVENT_DISCONNECTION_COMPLETE finds the hand and clears
                 * c->disconnecting. Keep c->disconnecting set until that event:
                 * the ACL is still up, and a controller can reopen HID over it. */
                if (c->handle == HCI_CON_HANDLE_INVALID) c->handle = handle;
                gap_disconnect(handle);
                /* The disconnect raced an in-flight connect: its HID channel was asked to
                 * close before any ACL existed, and no HID event reports an unopened channel.
                 * Release the attempt here, as the failed-open path does. */
                if (connect_pending && c == connect_watch_owner && !c->connected){
                    unsigned hand = (unsigned) (c - controllers);
                    c->cid = 0;
                    c->descriptor_available = false;
                    connect_pending = false;
                    disc_pair_failed(hand, 0);
                    disc_connect_progress();
                }
                break;
            }
            if (status == ERROR_CODE_SUCCESS){
                role = gap_get_role(handle);
                if (c){
                    c->handle = handle;
                    c->encrypted = false;
                    unknown_acl_clear(handle);
                    link_supervision_apply(handle, c);
                    if (connect_pending && c == connect_watch_owner && !c->connected)
                        connect_watch_start(c, handle);
                }
                WMR_LOGI("pair", "%s link up at %s (handle=0x%04x, role=%s)",
                         c ? c->name : "unknown controller", bd_addr_to_str(address),
                         handle, role_name(role));
                if (!c) unknown_acl_track(handle, address);
            } else {
                WMR_LOGW("pair", "link to %s failed: %s (0x%02x)",
                         c ? c->name : bd_addr_to_str(address),
                         pair_status_text(status), status);
            }
            log_link_role(address, status, role, "conn_complete");
#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
            if (status == ERROR_CODE_SUCCESS){
                int hand = wmr_controller_hand_for_address(address);
                if (hand >= 0){
                    policy_link_opened((unsigned) hand, handle, address);
                }
            }
#endif
            if (status == ERROR_CODE_SUCCESS) linkwait_on_link_up(c);
            break;
        }
        case HCI_EVENT_ROLE_CHANGE: {
            uint8_t status = hci_event_role_change_get_status(packet);
            hci_event_role_change_get_bd_addr(packet, address);
            hci_role_t role = HCI_ROLE_INVALID;
            if (status == ERROR_CODE_SUCCESS){
                role = (hci_role_t) hci_event_role_change_get_role(packet);
            }
            log_link_role(address, status, role, "role_change");
            if (status == ERROR_CODE_SUCCESS && role == HCI_ROLE_MASTER){
                /* The per-ACL supervision write was refused while this side was the
                 * slave (the usual role at an incoming reconnect), so retry it now. */
                controller_t *c = controller_for_address(address);
                if (c && c->handle != HCI_CON_HANDLE_INVALID)
                    link_supervision_apply(c->handle, c);
            }
#if WMR_CFG_CLASSIC_FORCE_MASTER
            int hand = wmr_controller_hand_for_address(address);
            WMR_LOGI("link", "%s link role changed to %s (status=%s)",
                     hand >= 0 ? controllers[hand].name : bd_addr_to_str(address),
                     role_name(role), pair_status_text(status));
#endif
            break;
        }
        case HCI_EVENT_AUTHENTICATION_COMPLETE: {
            uint8_t status = hci_event_authentication_complete_get_status(packet);
            hci_con_handle_t handle = hci_event_authentication_complete_get_connection_handle(packet);
            char who[24];
            const char *name = hand_or_handle(handle, who, sizeof(who));
            if (status == ERROR_CODE_SUCCESS){
                WMR_LOGI("pair", "%s authenticated", name);
            } else {
                WMR_LOGW("pair", "%s authentication failed: %s (0x%02x); "
                         "remove the controller's old pairing or press k/K for a bond reset",
                         name, pair_status_text(status), status);
            }
            break;
        }
        case HCI_EVENT_ENCRYPTION_CHANGE: {
            uint8_t status = hci_event_encryption_change_get_status(packet);
            hci_con_handle_t handle = hci_event_encryption_change_get_connection_handle(packet);
            uint8_t enabled = hci_event_encryption_change_get_encryption_enabled(packet);
            char who[24];
            const char *name = hand_or_handle(handle, who, sizeof(who));
            controller_t *c = controller_for_handle(handle);
            if (status == ERROR_CODE_SUCCESS && enabled){
                if (c) c->encrypted = true;
                WMR_LOGI("pair", "%s link encrypted", name);
            } else if (status != ERROR_CODE_SUCCESS){
                if (c) c->encrypted = false;
                WMR_LOGW("pair", "%s encryption failed: %s (0x%02x)",
                         name, pair_status_text(status), status);
            } else {
                if (c) c->encrypted = false;
                WMR_LOGW("pair", "%s encryption was disabled", name);
            }
            break;
        }
        case HCI_EVENT_SIMPLE_PAIRING_COMPLETE: {
            uint8_t status = hci_event_simple_pairing_complete_get_status(packet);
            hci_event_simple_pairing_complete_get_bd_addr(packet, address);
            controller_t *c = controller_for_address(address);
            if (status == ERROR_CODE_SUCCESS){
                WMR_LOGI("pair", "%s pairing completed at %s",
                         c ? c->name : "controller", bd_addr_to_str(address));
            } else {
                WMR_LOGW("pair", "%s pairing failed at %s: %s (0x%02x)",
                         c ? c->name : "controller", bd_addr_to_str(address),
                         pair_status_text(status), status);
            }
            break;
        }
        case HCI_EVENT_PIN_CODE_REQUEST:
            hci_event_pin_code_request_get_bd_addr(packet, address);
            WMR_LOGW("pair", "legacy PIN request from %s rejected; use SSP pairing",
                     bd_addr_to_str(address));
            gap_pin_code_negative(address);
            break;
        case HCI_EVENT_USER_CONFIRMATION_REQUEST:
            hci_event_user_confirmation_request_get_bd_addr(packet, address);
            WMR_LOGI("pair", "accepting SSP confirmation from %s (test setup)",
                     bd_addr_to_str(address));
            gap_ssp_confirmation_response(address);
            break;
        case HCI_EVENT_DISCONNECTION_COMPLETE: {
            hci_con_handle_t handle = hci_event_disconnection_complete_get_connection_handle(packet);
            uint8_t status = hci_event_disconnection_complete_get_status(packet);
            uint8_t reason = hci_event_disconnection_complete_get_reason(packet);
            char who[24];
            const char *name = hand_or_handle(handle, who, sizeof(who));
            WMR_LOGI("pair", "%s link closed: %s (status=0x%02x reason=0x%02x)",
                     name, pair_status_text(reason), status, reason);
            controller_t *c = controller_for_handle(handle);
            /* A page can complete its ACL and then drop before the HID channel opens; no
             * HID event follows, so release the connect phase here too. */
            bool pending = connect_pending && c && c == connect_watch_owner && !c->connected;
            unsigned pending_hand = c ? (unsigned) (c - controllers) : 0;
            if (c){
                c->handle = HCI_CON_HANDLE_INVALID;
                c->encrypted = false;
                if (!c->cid) c->disconnecting = false;
                wmr_linkwait_finish(&linkwait[(unsigned) (c - controllers)]);
            }
            if (handle == connect_watch_handle) connect_watch_stop();
            if (pending){
                connect_pending = false;
                disc_pair_failed(pending_hand, reason);
                disc_connect_progress();
            }
            unknown_acl_clear(handle);
#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
            policy_link_down(handle);
#endif
            break;
        }
        case HCI_EVENT_COMMAND_COMPLETE:
#if WMR_CFG_CLASSIC_NO_SNIFF || WMR_CFG_CLASSIC_FORCE_MASTER
            policy_on_command_complete(packet);
#endif
            link_supervision_on_command_complete(packet);
            break;
        default:
            break;
    }
}

/* ---- HID host events ---------------------------------------------------- */

/* Incoming connections are how a controller reconnects on its own after it
 * wakes or is power-cycled. The CID must be recorded BEFORE accepting so the
 * open/descriptor/report events that follow are attributed to the right
 * hand. Removing this path breaks controller reconnects.
 * An address that is not stored is not accepted blindly: its name is requested first, and it
 * is accepted only as a hand that has no address yet (docs/DISCOVERY.md). */
static void handle_incoming_connection(const uint8_t *packet){
    uint16_t cid    = hid_subevent_incoming_connection_get_hid_cid(packet);
    uint8_t  status = hid_subevent_incoming_connection_get_status(packet);
    hci_con_handle_t handle = hid_subevent_incoming_connection_get_handle(packet);
    bd_addr_t address;
    hid_subevent_incoming_connection_get_address(packet, address);
    WMR_LOGI("pair", "incoming HID connection from %s (cid=%u)",
             bd_addr_to_str(address), cid);
    if (status != ERROR_CODE_SUCCESS){
        WMR_LOGW("pair", "incoming HID connection from %s failed: %s (0x%02x)",
                 bd_addr_to_str(address), pair_status_text(status), status);
        return;
    }
#if WMR_CFG_DISCOVERY_RESERVE_RADIO
    /* A controller can reopen a HID channel over an ACL that is still up for a few
     * milliseconds after the round-start disconnect. Keep it out for the whole round. */
    if (disc_radio_reserved()){
        if (!disc_hold_logged){
            disc_hold_logged = true;
            WMR_LOGI("pair", "refusing incoming links while an inquiry round has the radio; "
                     "controllers reconnect afterwards");
        }
        hid_host_decline_connection(cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
#endif

    controller_t *c = controller_for_address(address);
    if (c && idle_reconnect_blocked(c)){
        WMR_LOGW("pair", "%s HID reconnect during its idle power-off cooldown; declining",
                 c->name);
        hid_host_decline_connection(cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    if (c && c->disconnecting){
        WMR_LOGW("pair", "%s HID reconnect while its disconnect completes; declining",
                 c->name);
        hid_host_decline_connection(cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    if (c && !WMR_BRIDGE_HAND_ENABLED((unsigned) (c - controllers))){
        /* A known address of the excluded hand (for example stored by an earlier
         * both-hands build) is treated exactly like a device that is not a controller. */
        WMR_LOGW("pair", "incoming %s is not served by this build (WMR_CFG_BRIDGE_HANDS=%d); declining",
                 c->name, WMR_CFG_BRIDGE_HANDS);
        hid_host_decline_connection(cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    if (!c){
        bool known[WMR_NUM_CONTROLLERS];
        known_hands(known);
        if (known[0] && known[1]){
            WMR_LOGW("pair", "incoming device %s is not LEFT or RIGHT; declining",
                     bd_addr_to_str(address));
            hid_host_decline_connection(cid);
            if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
            return;
        }
        if (name_purpose != NAME_NONE || connect_pending){
            WMR_LOGW("pair", "incoming unknown device %s arrived while another check "
                     "or connection is pending; declining", bd_addr_to_str(address));
            hid_host_decline_connection(cid);
            if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
            return;
        }
        memcpy(name_address, address, 6);
        name_purpose = NAME_FOR_INCOMING;
        incoming_cid = cid;
        incoming_con_handle = handle;
        connect_pending = true;
        WMR_LOGI("pair", "incoming unknown device %s; asking its name before accepting",
                 bd_addr_to_str(address));
        if (gap_remote_name_request(name_address, 1, 0) != 0){
            name_purpose = NAME_NONE;
            incoming_resolved(NULL, 0);
        }
        return;
    }
    if (c->cid != 0 && c->cid != cid){
        WMR_LOGW("pair", "%s is already tracked with cid=%u; not accepting cid=%u",
                 c->name, c->cid, cid);
        if (handle != HCI_CON_HANDLE_INVALID) gap_disconnect(handle);
        return;
    }
    c->handle = handle;
    accept_incoming(c, cid);
}
static void handle_report(const uint8_t *packet){
    uint16_t cid = hid_subevent_report_get_hid_cid(packet);
    controller_t *c = controller_for_cid(cid);
    if (!c) return;
    const uint8_t *report = hid_subevent_report_get_report(packet);
    uint16_t length = hid_subevent_report_get_report_len(packet);
    /* Classify by report ID before anything is counted or queued (docs/PROTOCOL.md, FF13):
     * config command responses go to the config reader only and never take a sequence
     * number or enter the sample stream. Which reports are input and whether a model has a
     * config protocol comes from its driver entry, not from a model branch here. */
    const wmr_controller_driver_t *driver = wmr_controller_driver(c->model);
    if (!driver){
        c->other_reports++;
        return;
    }
    /* A model-specific non-input reply (Switch subcommand 0x21) belongs to its handshake,
     * not to the sample stream. */
    if (driver->is_reply_report && driver->is_reply_report(report, length)){
        switch_handshake_feed((unsigned) (c - controllers), report, length);
        return;
    }
    if (!driver->is_input_report(report, length)){
        if (driver->serves_config_block &&
            wmr_cfg_classify(report, length) == WMR_CFG_REPORT_CONFIG){
            wmr_cfgmgr_on_report((unsigned) (c - controllers), report, length);
            return;
        }
        c->other_reports++;
        return;
    }
    /* The idle policy only applies to the WMR config protocol. Decode the 0x01 report and
     * let the config manager refresh its inactivity timer / wake a sleeping hand. */
    if (driver->serves_config_block){
        wmr_controller_state_t state;
        if (wmr_decode_frame(report, length, &state))
            wmr_cfgmgr_on_activity((unsigned) (c - controllers), &state);
    }
    c->reports++;
    /* Hand EVERY report over before any logging. The report buffer is only
     * valid during this callback; the sink copies what it keeps. */
    if (report_sink) report_sink((unsigned) (c - controllers), report, length);
    if (c->reports == 1){
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
        if (stagger_active() && (unsigned) (c - controllers) == stagger_first()){
            /* The gate is timed from report flow, not from ACL setup. */
            stagger_first_reported = true;
            stagger_first_report_ms = btstack_run_loop_get_time_ms();
        }
#endif
        WMR_LOGI("pair", "%s is streaming: first input report (cid=%u, %u bytes, "
                 "descriptor %s)", c->name, cid, length,
                 c->descriptor_available ? "available" : "not available");
#if WMR_CFG_REPORT_HEXDUMP
        printf_hexdump(report, length);
#endif
    }
}

static void hid_packet_handler(uint8_t packet_type, uint16_t channel,
                               uint8_t *packet, uint16_t size){
    (void)channel;
    (void)size;
    if (packet_type != HCI_EVENT_PACKET) return;
    if (hci_event_packet_get_type(packet) != HCI_EVENT_HID_META) return;
    uint16_t cid;
    uint8_t status;
    controller_t *c;
    switch (hci_event_hid_meta_get_subevent_code(packet)){
        case HID_SUBEVENT_INCOMING_CONNECTION:
            handle_incoming_connection(packet);
            break;
        case HID_SUBEVENT_CONNECTION_OPENED:
            connect_watch_stop();
            cid = hid_subevent_connection_opened_get_hid_cid(packet);
            status = hid_subevent_connection_opened_get_status(packet);
            c = controller_for_cid(cid);
            if (!c){
                WMR_LOGW("pair", "untracked HID open (cid=%u): %s (0x%02x)",
                         cid, pair_status_text(status), status);
                if (status == ERROR_CODE_SUCCESS) hid_host_disconnect(cid);
                connect_pending = false;
                break;
            }
            psvr2_state_reset((unsigned) (c - controllers));
            switch_handshake_abort((unsigned) (c - controllers));
            if (status != ERROR_CODE_SUCCESS){
                WMR_LOGW("pair", "%s HID connection failed: %s (0x%02x)",
                         c->name, pair_status_text(status), status);
                disc_pair_failed((unsigned) (c - controllers), status);
                c->cid = 0;
                c->connected = false;
                if (c->handle == HCI_CON_HANDLE_INVALID) c->disconnecting = false;
                connect_pending = false;
                disc_connect_progress();
                break;
            }
            c->connected = true;
            /* Keep c->disconnecting set if a disconnect raced with open; accept_incoming
             * and the close handlers clear it once teardown completes. */
            c->descriptor_available = false;
            wmr_linkwait_finish(&linkwait[(unsigned) (c - controllers)]);
            /* The connection (and its pairing, if it needed one) succeeded: this address
             * can now be stored. No-op when it already is. */
            c->address_confirmed = true;
            disc_pair_mask &= ~(1u << (unsigned) (c - controllers));
            disc_pair_attempts[(unsigned) (c - controllers)] = 0;
            if (c->source == WMR_ADDR_STORED) addresses_save();
            WMR_LOGI("pair", "%s HID channel open (cid=%u); waiting for the descriptor",
                     c->name, cid);
            break;
        case HID_SUBEVENT_DESCRIPTOR_AVAILABLE:
            cid = hid_subevent_descriptor_available_get_hid_cid(packet);
            status = hid_subevent_descriptor_available_get_status(packet);
            c = controller_for_cid(cid);
            if (!c) break;
            c->descriptor_available = status == ERROR_CODE_SUCCESS;
            if (c->descriptor_available){
                WMR_LOGI("pair", "%s ready: HID descriptor received (model %s)",
                         c->name, wmr_model_name(c->model));
            } else {
                WMR_LOGW("pair", "%s HID descriptor failed: %s (0x%02x)",
                         c->name, pair_status_text(status), status);
            }
            if (c->descriptor_available){
                const wmr_controller_driver_t *driver = wmr_controller_driver(c->model);
                if (driver && driver->wake_feature_id){
#if WMR_CFG_PSVR2_WAKE
                    psvr2_wake_arm(c);
#else
                    WMR_LOGI("pair", "%s connected; wake request disabled in this build",
                             c->name);
#endif
                } else if (driver && driver->subcommand_handshake)
                {
                    switch_handshake_start(c);
                } else if (driver && driver->serves_config_block)
                {
                    wmr_cfgmgr_on_descriptor((unsigned) (c - controllers));
                }
            }
            connect_pending = false;
            disc_connect_progress();
            break;
        case HID_SUBEVENT_GET_REPORT_RESPONSE: {
            cid = hid_subevent_get_report_response_get_hid_cid(packet);
            status = hid_subevent_get_report_response_get_handshake_status(packet);
            c = controller_for_cid(cid);
            uint16_t report_len = hid_subevent_get_report_response_get_report_len(packet);
            WMR_LOGI("ff13", "%s GET_REPORT response: %s (0x%02x), %u bytes",
                     c ? c->name : "?", hid_handshake_text(status), status, report_len);
#if WMR_CFG_REPORT_HEXDUMP
            if (status == HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL && report_len)
                printf_hexdump(hid_subevent_get_report_response_get_report(packet), report_len);
#endif
#if WMR_CFG_PSVR2_WAKE
            if (c && c->model == WMR_MODEL_PSVR2){
                unsigned hand = (unsigned) (c - controllers);
                if (psvr2_timers[hand].response_armed){
                    btstack_run_loop_remove_timer(&psvr2_timers[hand].response_timer);
                    psvr2_timers[hand].response_armed = false;
                }
                if (!psvr2_cal_active[hand]) break;
                if (status != HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL){
                    WMR_LOGW("psvr2", "%s calibration GET_REPORT failed: %s (0x%02x)",
                             c->name, hid_handshake_text(status), status);
                    psvr2_schedule_next(c, hand);
                    break;
                }
                const uint8_t *report =
                    hid_subevent_get_report_response_get_report(packet);
                wmr_psvr2_cal_chunk_result_t result =
                    wmr_psvr2_calibration_chunk(hand, report, report_len);
                switch (result){
                    case WMR_PSVR2_CAL_CHUNK_COMPLETE: {
                        const wmr_psvr2_calibration_t *cal =
                            wmr_psvr2_get_calibration(hand);
                        if (cal && cal->valid)
                            WMR_LOGI("psvr2", "%s calibration parsed; calibrated decode enabled",
                                     c->name);
                        else
                            WMR_LOGW("psvr2", "%s calibration parsed but unusable; "
                                     "using default scales", c->name);
                        psvr2_cal_active[hand] = false;
                        break;
                    }
                    case WMR_PSVR2_CAL_CHUNK_STORED:
                        WMR_LOGI("psvr2", "%s calibration part stored; reading the other part",
                                 c->name);
                        psvr2_schedule_next(c, hand);
                        break;
                    default:
                        WMR_LOGW("psvr2", "%s calibration response invalid "
                                 "(id/length/CRC/part); retrying", c->name);
                        psvr2_schedule_next(c, hand);
                        break;
                }
            }
#endif
            break;
        }
        case HID_SUBEVENT_REPORT:
            handle_report(packet);
            break;
        case HID_SUBEVENT_SET_PROTOCOL_RESPONSE:
            status = hid_subevent_set_protocol_response_get_handshake_status(packet);
            if (status == HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL){
                WMR_LOGI("pair", "HID report protocol selected");
            } else {
                WMR_LOGW("pair", "HID SET_PROTOCOL failed: %s (0x%02x)",
                         hid_handshake_text(status), status);
            }
            break;
        case HID_SUBEVENT_CONNECTION_CLOSED:
            connect_watch_stop();
            cid = hid_subevent_connection_closed_get_hid_cid(packet);
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
            if (stagger_active() && cid && cid == stagger_pending_incoming_cid){
                /* The held incoming HID channel went away before the gate opened. */
                stagger_pending_incoming_cid = 0;
                stagger_hold_logged[stagger_second()] = false;
                break;
            }
#endif
            if (cid && cid == incoming_cid){
                /* Gave up while its name was being requested; the name answer is then ignored. */
                incoming_cid = 0;
                break;
            }
            c = controller_for_cid(cid);
            if (!c) break;
            wmr_linkwait_finish(&linkwait[(unsigned) (c - controllers)]);
            psvr2_state_reset((unsigned) (c - controllers));
            switch_handshake_abort((unsigned) (c - controllers));
            /* A Switch calibration blob belongs to the controller that produced it. */
            if (c->model == WMR_MODEL_SWITCH)
                wmr_cfgmgr_clear_blob((unsigned) (c - controllers));
            if (!c->connected) disc_pair_failed((unsigned) (c - controllers), 0);
#if WMR_CFG_STAGGER_FIRST_HAND || WMR_CFG_TEST_LEVERS
            if (stagger_active() && (unsigned) (c - controllers) == stagger_first() && !stagger_released){
                /* Start the 30 s again after the first hand reconnects. */
                stagger_first_reported = false;
                stagger_first_report_ms = 0;
            }
            if (stagger_active() && (unsigned) (c - controllers) == stagger_second())
                stagger_hold_logged[stagger_second()] = false;
#endif
            WMR_LOGI("pair", "%s disconnected after %lu input report(s) and %lu other report(s)",
                     c->name, c->reports, c->other_reports);
            wmr_cfgmgr_on_closed((unsigned) (c - controllers));
            if (!c->connected || !c->descriptor_available) connect_pending = false;
            c->cid = 0;
            /* Keep c->handle: HCI_EVENT_DISCONNECTION_COMPLETE owns the ACL handle,
             * and a controller's ACL can outlive its Classic HID channel. */
            c->connected = false;
            if (c->handle == HCI_CON_HANDLE_INVALID) c->disconnecting = false;
            c->descriptor_available = false;
            disc_connect_progress();
            break;
        default:
            break;
    }
}

uint8_t wmr_controller_discovery_phase(void){
    return (uint8_t) disc_phase;
}

uint8_t wmr_controller_discovery_round(void){
    return (uint8_t) disc_round;
}
