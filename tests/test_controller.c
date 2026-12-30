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

/*
 * Host tests for src/wmr_controller.c driven through tests/host_stubs/controller_stubs.c.
 *
 * Covers #304 (HID_SUBEVENT_CONNECTION_CLOSED must keep c->handle so an ACL that
 * outlives the HID channel stays visible to idle power-off, discovery release and
 * the disconnect log) and #303 (manual disconnect must drop the ACL, keep the
 * hand marked disconnecting until both HID and ACL close, and refuse immediate
 * incoming reconnects while disconnecting).
 *
 * Not tested here: real ESP32 radio, BTstack Classic/HID internals, or real controllers.
 */

#include <stdio.h>
#include <string.h>
#include "btstack_config.h"
#include "btstack.h"
#include "controller_stubs.h"
#include "wmr_config.h"
#include "wmr_controller.h"
#include "wmr_psvr2.h"

static int checks, failures;

#define CHECK(cond) do { checks++; if (!(cond)){ failures++; \
    printf("  FAIL line %d: %s\n", __LINE__, #cond); } } while (0)

static uint8_t LEFT_ADDR[6]  = {0x11, 0x22, 0x33, 0x44, 0x55, 0x66};
static uint8_t RIGHT_ADDR[6] = {0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff};

static char log_buf[16384];

static void put_u16(uint8_t *p, uint16_t v){
    p[0] = (uint8_t) (v & 0xffu);
    p[1] = (uint8_t) (v >> 8);
}

static void emit_stack_working(void){
    uint8_t pkt[3] = {BTSTACK_EVENT_STATE, 1, HCI_STATE_WORKING};
    wmr_controller_on_hci_event(pkt, sizeof(pkt));
}

static void emit_acl_connected(const uint8_t addr[6], hci_con_handle_t handle, uint8_t status){
    uint8_t pkt[13];
    memset(pkt, 0, sizeof(pkt));
    pkt[0] = HCI_EVENT_CONNECTION_COMPLETE;
    pkt[1] = 11;
    pkt[2] = status;
    put_u16(&pkt[3], handle);
    memcpy(&pkt[5], addr, 6);
    pkt[11] = HCI_LINK_TYPE_ACL;
    wmr_controller_on_hci_event(pkt, sizeof(pkt));
}

static void emit_acl_disconnected(hci_con_handle_t handle, uint8_t status, uint8_t reason){
    uint8_t pkt[6];
    pkt[0] = HCI_EVENT_DISCONNECTION_COMPLETE;
    pkt[1] = 4;
    pkt[2] = status;
    put_u16(&pkt[3], handle);
    pkt[5] = reason;
    wmr_controller_on_hci_event(pkt, sizeof(pkt));
}

static void emit_hid_incoming(uint16_t cid, uint8_t status, hci_con_handle_t handle, const uint8_t addr[6]){
    uint8_t pkt[14];
    pkt[0] = HCI_EVENT_HID_META;
    pkt[1] = 12;
    pkt[2] = HID_SUBEVENT_INCOMING_CONNECTION;
    put_u16(&pkt[3], cid);
    pkt[5] = status;
    put_u16(&pkt[6], handle);
    memcpy(&pkt[8], addr, 6);
    ctrl_stub_emit_hid(pkt, sizeof(pkt));
}

static void emit_hid_opened(uint16_t cid, uint8_t status){
    uint8_t pkt[6];
    pkt[0] = HCI_EVENT_HID_META;
    pkt[1] = 4;
    pkt[2] = HID_SUBEVENT_CONNECTION_OPENED;
    put_u16(&pkt[3], cid);
    pkt[5] = status;
    ctrl_stub_emit_hid(pkt, sizeof(pkt));
}

static void emit_hid_descriptor(uint16_t cid, uint8_t status){
    uint8_t pkt[6];
    pkt[0] = HCI_EVENT_HID_META;
    pkt[1] = 4;
    pkt[2] = HID_SUBEVENT_DESCRIPTOR_AVAILABLE;
    put_u16(&pkt[3], cid);
    pkt[5] = status;
    ctrl_stub_emit_hid(pkt, sizeof(pkt));
}

static void emit_hid_closed(uint16_t cid){
    uint8_t pkt[5];
    pkt[0] = HCI_EVENT_HID_META;
    pkt[1] = 3;
    pkt[2] = HID_SUBEVENT_CONNECTION_CLOSED;
    put_u16(&pkt[3], cid);
    ctrl_stub_emit_hid(pkt, sizeof(pkt));
}

#if WMR_CFG_PSVR2_WAKE
static void emit_get_report_response(uint16_t cid, uint8_t status,
                                     const uint8_t *report, uint16_t len){
    uint8_t pkt[8 + 64];
    memset(pkt, 0, sizeof(pkt));
    if (len > sizeof(pkt) - 8) len = (uint16_t) (sizeof(pkt) - 8);
    pkt[0] = HCI_EVENT_HID_META;
    pkt[1] = (uint8_t) (6 + len);
    pkt[2] = HID_SUBEVENT_GET_REPORT_RESPONSE;
    put_u16(&pkt[3], cid);
    pkt[5] = status;
    put_u16(&pkt[6], len);
    if (report && len) memcpy(&pkt[8], report, len);
    ctrl_stub_emit_hid(pkt, (uint16_t) (8 + len));
}
#endif

static void emit_inquiry_complete(void){
    uint8_t pkt[3] = {GAP_EVENT_INQUIRY_COMPLETE, 1, ERROR_CODE_SUCCESS};
    wmr_controller_on_hci_event(pkt, sizeof(pkt));
}

static void clear_counters(void){
    ctrl_stub.hid_get_report_calls = 0;
    ctrl_stub.gap_disconnect_calls = 0;
    ctrl_stub.hid_connect_calls = 0;
    ctrl_stub.hid_disconnect_calls = 0;
    ctrl_stub.hid_accept_calls = 0;
    ctrl_stub.hid_decline_calls = 0;
    ctrl_stub.inquiry_start_calls = 0;
    ctrl_stub.inquiry_stop_calls = 0;
}

static void open_incoming_hand(const uint8_t addr[6], hci_con_handle_t handle, uint16_t cid){
    emit_acl_connected(addr, handle, ERROR_CODE_SUCCESS);
    emit_hid_incoming(cid, ERROR_CODE_SUCCESS, handle, addr);
    emit_hid_opened(cid, ERROR_CODE_SUCCESS);
    emit_hid_descriptor(cid, ERROR_CODE_SUCCESS);
}

static void drain_discovery(void){
    for (unsigned i = 0; i < WMR_CFG_DISCOVERY_ROUNDS + 4u; i++){
        if (wmr_controller_discovery_phase() == 0) break;
        if (ctrl_stub.gap_disconnect_calls > 0)
            ctrl_stub_advance_ms(WMR_CFG_DISCOVERY_RELEASE_MS);
        emit_inquiry_complete();
        ctrl_stub_advance_ms(WMR_CFG_DISCOVERY_CONNECT_DELAY_MS + 100u);
    }
    /* Cancel any auto-retry timer before returning to the next test. */
    CHECK(wmr_controller_discovery_phase() == 0);
}

static void test_disc_disconnect_hands_skips_idle_hands(void){
    printf("controller: disc_disconnect_hands skips hands with neither cid nor handle\n");
    clear_counters();
    CHECK(wmr_controller_discover() == WMR_DISCOVERY_STARTED);
    CHECK(ctrl_stub.gap_disconnect_calls == 0);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);
    CHECK(ctrl_stub.inquiry_start_calls == 1);
    drain_discovery();
}

static void test_disc_disconnect_hands_drops_live_acl_after_hid_close(void){
    printf("controller: disc_disconnect_hands drops ACL left open after HID close\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0082, 3);
    emit_hid_closed(3);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 0);

    clear_counters();
    CHECK(wmr_controller_discover() == WMR_DISCOVERY_STARTED);
    /* LEFT still has ACL 0x0082; RIGHT has neither cid nor handle. */
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0082);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);
    CHECK(ctrl_stub.inquiry_start_calls == 0);

    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0082, ERROR_CODE_SUCCESS, 0x16);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "LEFT link closed") != NULL);
    CHECK(strstr(log_buf, "link 0x0082 link closed") == NULL);

    ctrl_stub_advance_ms(WMR_CFG_DISCOVERY_RELEASE_MS);
    CHECK(ctrl_stub.inquiry_start_calls == 1);
    drain_discovery();
}

static void test_hid_close_preserves_acl_handle_and_names_hand(void){
    printf("controller: HID close keeps ACL handle so disconnect log names hand\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0080, 1);
    emit_hid_closed(1);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 0);

    wmr_controller_status_t st;
    wmr_controller_get_status(WMR_HAND_LEFT, &st);
    CHECK(!st.connected);
    CHECK(!st.connecting);

    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0080, ERROR_CODE_SUCCESS, 0x13);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "LEFT link closed") != NULL);
    CHECK(strstr(log_buf, "link 0x0080 link closed") == NULL);

    /* Second disconnect event must see the handle cleared by DISCONNECTION_COMPLETE. */
    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0080, ERROR_CODE_SUCCESS, 0x13);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "link 0x0080 link closed") != NULL);
}

static void test_hid_handle_zero_is_valid_acl_handle(void){
    printf("controller: ACL handle 0x0000 survives HID close\n");
    clear_counters();
    open_incoming_hand(RIGHT_ADDR, 0x0000, 2);
    emit_hid_closed(2);

    clear_counters();
    wmr_controller_idle_power_off(WMR_HAND_RIGHT);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0000);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);

    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0000, ERROR_CODE_SUCCESS, 0x16);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "RIGHT link closed") != NULL);
    ctrl_stub_advance_ms(WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS + 100u);
}

static void test_idle_power_off_drops_live_acl_after_hid_close(void){
    printf("controller: idle power-off drops ACL that outlived HID close\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0081, 4);
    emit_hid_closed(4);

    clear_counters();
    wmr_controller_idle_power_off(WMR_HAND_LEFT);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0081);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);

    emit_acl_disconnected(0x0081, ERROR_CODE_SUCCESS, 0x16);
    clear_counters();
    wmr_controller_idle_power_off(WMR_HAND_LEFT);
    CHECK(ctrl_stub.gap_disconnect_calls == 0);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);
    ctrl_stub_advance_ms(WMR_CFG_IDLE_RECONNECT_COOLDOWN_MS + 100u);
}

static void test_manual_disconnect_drops_acl_and_waits_for_close(void){
    printf("controller: manual disconnect drops ACL and waits until ACL closes\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0080, 1);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0080);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);
    /* CONNECT gate must answer BUSY while closing (cid non-zero). */
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_BUSY);

    /* HID closes first while ACL 0x0080 stays live. */
    emit_hid_closed(1);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 0);
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_BUSY);

    /* Manual disconnect still targets the live ACL, not NOT_CONNECTED. */
    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0080);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);

    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0080, ERROR_CODE_SUCCESS, 0x16);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "LEFT link closed") != NULL);

    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_NOT_CONNECTED);
}

static void test_manual_disconnect_with_cid_zero_and_live_acl(void){
    printf("controller: manual disconnect drops live ACL when cid is already 0\n");
    clear_counters();
    emit_acl_connected(LEFT_ADDR, 0x0083, ERROR_CODE_SUCCESS);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 0);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0083);
    CHECK(ctrl_stub.hid_disconnect_calls == 0);

    emit_acl_disconnected(0x0083, ERROR_CODE_SUCCESS, 0x16);
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_NOT_CONNECTED);
}

static void test_manual_disconnect_fallback_to_hid_when_handle_unknown(void){
    printf("controller: manual disconnect falls back to HID when ACL handle is unknown\n");
    clear_counters();
    ctrl_stub.hid_next_cid = 40;
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_OK);
    CHECK(ctrl_stub.hid_connect_calls == 1);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 40);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 0);
    CHECK(ctrl_stub.hid_disconnect_calls == 1);
    CHECK(ctrl_stub.hid_disconnect_cids[0] == 40);
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_BUSY);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 0);
    CHECK(ctrl_stub_classic_filter(RIGHT_ADDR, HCI_LINK_TYPE_ACL) == 1);

    emit_hid_closed(40);
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_NOT_CONNECTED);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 1);
}

static void test_manual_disconnect_blocks_incoming_reconnect_until_acl_gone(void){
    printf("controller: manual disconnect blocks immediate incoming reopen until ACL closes\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0084, 5);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0084);

    /* HID closes while ACL 0x0084 is still up. */
    emit_hid_closed(5);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 0);
    CHECK(ctrl_stub_classic_filter(RIGHT_ADDR, HCI_LINK_TYPE_ACL) == 1);

    /* A bouncing ACL must be dropped without overwriting tracked handle 0x0084. */
    clear_counters();
    emit_acl_connected(LEFT_ADDR, 0x0099, ERROR_CODE_SUCCESS);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0099);

    /* A reopened HID channel over the still-open ACL must be declined. */
    clear_counters();
    emit_hid_incoming(6, ERROR_CODE_SUCCESS, 0x0084, LEFT_ADDR);
    CHECK(ctrl_stub.hid_decline_calls == 1);
    CHECK(ctrl_stub.hid_decline_cids[0] == 6);
    CHECK(ctrl_stub.hid_accept_calls == 0);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0084);

    /* Tracked handle is still 0x0084 until DISCONNECTION_COMPLETE clears it. */
    ctrl_stub_capture_begin();
    emit_acl_disconnected(0x0084, ERROR_CODE_SUCCESS, 0x16);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "LEFT link closed") != NULL);

    /* Once ACL is gone, normal incoming reconnects work again. */
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 1);
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0085, 7);
    CHECK(ctrl_stub.hid_accept_calls == 1);
    CHECK(ctrl_stub.hid_accept_cids[0] == 7);
    CHECK(ctrl_stub.hid_decline_calls == 0);
    emit_hid_closed(7);
    emit_acl_disconnected(0x0085, ERROR_CODE_SUCCESS, 0x13);
}

static void test_manual_disconnect_acl_closes_before_hid_close(void){
    printf("controller: manual disconnect handles ACL closing before HID close\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0086, 8);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0086);

    /* ACL closes first while cid 8 is still tracked. */
    emit_acl_disconnected(0x0086, ERROR_CODE_SUCCESS, 0x16);
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_BUSY);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 0);

    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 0);
    CHECK(ctrl_stub.hid_disconnect_calls == 1);
    CHECK(ctrl_stub.hid_disconnect_cids[0] == 8);

    emit_hid_closed(8);
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_NOT_CONNECTED);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 1);
}

static void test_voluntary_hid_close_allows_immediate_reopen(void){
    printf("controller: voluntary HID close without manual disconnect allows reopen\n");
    clear_counters();
    open_incoming_hand(LEFT_ADDR, 0x0087, 9);
    emit_hid_closed(9);

    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 1);
    clear_counters();
    emit_hid_incoming(10, ERROR_CODE_SUCCESS, 0x0087, LEFT_ADDR);
    CHECK(ctrl_stub.hid_accept_calls == 1);
    CHECK(ctrl_stub.hid_accept_cids[0] == 10);
    CHECK(ctrl_stub.hid_decline_calls == 0);

    emit_hid_opened(10, ERROR_CODE_SUCCESS);
    emit_hid_closed(10);
    emit_acl_disconnected(0x0087, ERROR_CODE_SUCCESS, 0x13);
}

static void test_disconnect_during_connect_releases_attempt(void){
    printf("controller: disconnect racing an in-flight connect releases the attempt\n");
    clear_counters();
    ctrl_stub.hid_next_cid = 41;
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_OK);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 41);

    /* ACL handle not known yet: disconnect falls back to HID and marks the hand closing. */
    clear_counters();
    CHECK(wmr_controller_disconnect(WMR_HAND_LEFT) == WMR_DISCONNECT_OK);
    CHECK(ctrl_stub.gap_disconnect_calls == 0);
    CHECK(ctrl_stub.hid_disconnect_calls == 1);
    CHECK(ctrl_stub.hid_disconnect_cids[0] == 41);

    /* The ACL comes up after the disconnect was requested. It is dropped, and the
     * connect attempt must be released: no HID event will report the unopened channel.
     * The hand stays disconnecting until the dropped ACL actually closes. */
    clear_counters();
    emit_acl_connected(LEFT_ADDR, 0x0090, ERROR_CODE_SUCCESS);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0090);

    /* While ACL 0x0090 is still up, reopen and a new connect are blocked. */
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 0);
    clear_counters();
    emit_hid_incoming(43, ERROR_CODE_SUCCESS, 0x0090, LEFT_ADDR);
    CHECK(ctrl_stub.hid_decline_calls == 1);
    CHECK(ctrl_stub.hid_decline_cids[0] == 43);
    CHECK(ctrl_stub.hid_accept_calls == 0);
    CHECK(ctrl_stub.gap_disconnect_calls == 1);
    CHECK(ctrl_stub.gap_disconnect_handles[0] == 0x0090);
    ctrl_stub.hid_next_cid = 42;
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_BUSY);
    CHECK(ctrl_stub.hid_connect_calls == 0);

    emit_acl_disconnected(0x0090, ERROR_CODE_SUCCESS, 0x16);

    wmr_controller_status_t st;
    wmr_controller_get_status(WMR_HAND_LEFT, &st);
    CHECK(!st.connecting);
    CHECK(!st.connected);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 0);
    CHECK(ctrl_stub_classic_filter(LEFT_ADDR, HCI_LINK_TYPE_ACL) == 1);

    /* A later CONNECT is accepted (not BUSY from a stuck connect_pending). */
    clear_counters();
    ctrl_stub.hid_next_cid = 42;
    CHECK(wmr_controller_connect(WMR_HAND_LEFT) == WMR_CONNECT_OK);
    CHECK(ctrl_stub.hid_connect_calls == 1);
    CHECK(wmr_controller_cid(WMR_HAND_LEFT) == 42);
    wmr_controller_get_status(WMR_HAND_LEFT, &st);
    CHECK(st.connecting);
    emit_hid_closed(42);
}

#if WMR_CFG_PSVR2_WAKE
static void psvr2_put16(uint8_t *p, int value){
    uint16_t v = (uint16_t) (int16_t) value;
    p[0] = (uint8_t) (v & 0xFFu);
    p[1] = (uint8_t) (v >> 8);
}

static void psvr2_put32(uint8_t *p, uint32_t v){
    for (unsigned i = 0; i < 4; i++) p[i] = (uint8_t) (v >> (8 * i));
}

static void psvr2_calibration_data(uint8_t data[WMR_PSVR2_CAL_DATA_SIZE]){
    memset(data, 0, WMR_PSVR2_CAL_DATA_SIZE);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_X, 4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_X, -4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Y, 4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Y, -4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Z, 4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Z, -4096);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_X, 10);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Y, 20);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Z, 30);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_X, 110);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_X, -90);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Y, 120);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Y, -80);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Z, 130);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Z, -70);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF1, 180);
    psvr2_put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF2, 180);
}

static void psvr2_feature_report(uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE],
                                 uint8_t part, const uint8_t *chunk){
    memset(report, 0, WMR_PSVR2_FEATURE_REPORT_SIZE);
    report[0] = WMR_PSVR2_CAL_FEATURE_ID;
    report[1] = part;
    memcpy(report + 2, chunk, WMR_PSVR2_CAL_CHUNK_SIZE);
    uint8_t seed = WMR_PSVR2_FEATURE_CRC_SEED;
    uint32_t crc = wmr_psvr2_crc32(0, &seed, 1);
    crc = wmr_psvr2_crc32(crc, report, WMR_PSVR2_FEATURE_CRC_OFFSET);
    psvr2_put32(report + WMR_PSVR2_FEATURE_CRC_OFFSET, crc);
}

static void test_psvr2_calibration_sequence(void){
    printf("controller: PSVR2 Feature 0x05 reads both calibration parts\n");
    clear_counters();
    ctrl_stub_set_addresses(true, LEFT_ADDR, true, RIGHT_ADDR);
    ctrl_stub_set_model(WMR_HAND_RIGHT, WMR_MODEL_PSVR2);
    emit_stack_working();
    ctrl_stub.hid_get_report_calls = 0;
    ctrl_stub.hid_next_cid = 60;
    wmr_psvr2_calibration_reset(WMR_HAND_RIGHT);

    open_incoming_hand(RIGHT_ADDR, 0x00a0, 20);
    CHECK(ctrl_stub.hid_get_report_calls == 0);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    CHECK(ctrl_stub.hid_get_report_cids[0] == 20);
    CHECK(ctrl_stub.hid_get_report_types[0] == HID_REPORT_TYPE_FEATURE);
    CHECK(ctrl_stub.hid_get_report_ids[0] == WMR_PSVR2_CAL_FEATURE_ID);

    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(20, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    /* The follow-up GET_REPORT is deferred: BTstack has not restored ESTABLISHED
     * inside the response callback, so nothing is sent synchronously. */
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    CHECK(ctrl_stub.hid_get_report_ids[1] == WMR_PSVR2_CAL_FEATURE_ID);

    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(20, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    const wmr_psvr2_calibration_t *cal = wmr_psvr2_get_calibration(WMR_HAND_RIGHT);
    CHECK(cal && cal->valid);
    CHECK(cal && cal->gyro_bias[0] == 10);
    ctrl_stub_advance_ms(500);
    CHECK(ctrl_stub.hid_get_report_calls == 2);   /* complete: no further reads */

    /* A reconnect clears the parsed calibration for the hand. */
    emit_hid_closed(20);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);
    emit_acl_disconnected(0x00a0, ERROR_CODE_SUCCESS, 0x16);
}

static void psvr2_set_models(bool left_psvr2, bool right_psvr2){
    ctrl_stub_set_addresses(true, LEFT_ADDR, true, RIGHT_ADDR);
    ctrl_stub_set_model(WMR_HAND_LEFT, left_psvr2 ? WMR_MODEL_PSVR2 : WMR_MODEL_WMR);
    ctrl_stub_set_model(WMR_HAND_RIGHT, right_psvr2 ? WMR_MODEL_PSVR2 : WMR_MODEL_WMR);
    emit_stack_working();
}

static void test_psvr2_two_hands_timers(void){
    printf("controller: PSVR2 timers keep each hand's wake and follow-up separate\n");
    clear_counters();
    psvr2_set_models(true, true);
    ctrl_stub.hid_get_report_calls = 0;

    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);

    /* LEFT opens at t=0 (wake due 250 ms); RIGHT opens at t=100 (due 350 ms). */
    open_incoming_hand(LEFT_ADDR, 0x00b0, 30);
    ctrl_stub_advance_ms(100);
    CHECK(ctrl_stub.hid_get_report_calls == 0);
    open_incoming_hand(RIGHT_ADDR, 0x00b1, 31);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS - 100);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    CHECK(ctrl_stub.hid_get_report_cids[0] == 30);

    /* LEFT part 0 schedules a follow-up. RIGHT's wake is still pending at t=250
     * and must not fire until its own 250 ms delay ends at t=350. */
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(30, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS - 1);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    ctrl_stub_advance_ms(1);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    CHECK(ctrl_stub.hid_get_report_cids[1] == 30);

    /* Complete LEFT before RIGHT's wake comes due. */
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(30, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS - 1);   /* t=349 */
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    ctrl_stub_advance_ms(1);                                /* t=350 */
    CHECK(ctrl_stub.hid_get_report_calls == 3);
    CHECK(ctrl_stub.hid_get_report_cids[2] == 31);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);

    /* RIGHT's own 50 ms follow-up runs after its wake response. */
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(31, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 4);
    CHECK(ctrl_stub.hid_get_report_cids[3] == 31);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(31, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);
    ctrl_stub_advance_ms(500);
    CHECK(ctrl_stub.hid_get_report_calls == 4);

    emit_hid_closed(30);
    emit_hid_closed(31);
    emit_acl_disconnected(0x00b0, ERROR_CODE_SUCCESS, 0x16);
    emit_acl_disconnected(0x00b1, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_failed_handshake_retries(void){
    printf("controller: PSVR2 failed GET_REPORT retries then completes\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;

    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);
    open_incoming_hand(LEFT_ADDR, 0x00c0, 40);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    ctrl_stub_capture_begin();
    emit_get_report_response(40, HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_REPORT_ID,
                             NULL, 0);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "calibration GET_REPORT failed") != NULL);
    CHECK(strstr(log_buf, "invalid report ID") != NULL);
    CHECK(ctrl_stub.hid_get_report_calls == 1);   /* deferred retry */
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    CHECK(ctrl_stub.hid_get_report_cids[1] == 40);

    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(40, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 3);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(40, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    emit_hid_closed(40);
    emit_acl_disconnected(0x00c0, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_invalid_response_retries(void){
    printf("controller: PSVR2 invalid calibration response retries then completes\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;

    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    uint8_t bad[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);
    memset(bad, 0, sizeof(bad));
    open_incoming_hand(LEFT_ADDR, 0x00d0, 41);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    ctrl_stub_capture_begin();
    emit_get_report_response(41, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, bad, sizeof(bad));
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "calibration response invalid") != NULL);
    CHECK(strstr(log_buf, "retrying") != NULL);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    CHECK(ctrl_stub.hid_get_report_cids[1] == 41);

    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(41, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 3);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(41, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    emit_hid_closed(41);
    emit_acl_disconnected(0x00d0, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_exhausted_budget(void){
    printf("controller: PSVR2 bounded read budget exhausts to default scales\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;

    open_incoming_hand(LEFT_ADDR, 0x00e0, 42);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    for (unsigned read = 1; read <= WMR_CFG_PSVR2_CAL_MAX_READS; read++){
        const bool last = read == WMR_CFG_PSVR2_CAL_MAX_READS;
        if (last) ctrl_stub_capture_begin();
        emit_get_report_response(42, HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_REPORT_ID,
                                 NULL, 0);
        if (last){
            ctrl_stub_capture_end(log_buf, sizeof(log_buf));
            CHECK(strstr(log_buf, "calibration incomplete after") != NULL);
            CHECK(strstr(log_buf, "using default scales") != NULL);
        } else {
            ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
            CHECK(ctrl_stub.hid_get_report_calls == read + 1);
        }
    }
    CHECK(ctrl_stub.hid_get_report_calls == WMR_CFG_PSVR2_CAL_MAX_READS);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    ctrl_stub_advance_ms(5000);
    CHECK(ctrl_stub.hid_get_report_calls == WMR_CFG_PSVR2_CAL_MAX_READS);
    emit_hid_closed(42);
    emit_acl_disconnected(0x00e0, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_response_timeout(void){
    printf("controller: PSVR2 late GET_REPORT response still completes calibration\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;

    open_incoming_hand(LEFT_ADDR, 0x00f0, 43);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    ctrl_stub_capture_begin();
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS - 1);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "timed out") == NULL);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    ctrl_stub_capture_begin();
    ctrl_stub_advance_ms(1);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "calibration GET_REPORT timed out after") != NULL);
    CHECK(strstr(log_buf, "late response still accepted") != NULL);
    CHECK(ctrl_stub.hid_get_report_calls == 1);   /* no resend while BTstack waits */
    ctrl_stub_advance_ms(5000);
    CHECK(ctrl_stub.hid_get_report_calls == 1);

    /* The deadline only logged: a late valid response is still parsed, schedules
     * the deferred follow-up read, and can complete calibration. */
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(43, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(ctrl_stub.hid_get_report_calls == 1);   /* follow-up stays deferred */
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    CHECK(ctrl_stub.hid_get_report_cids[1] == 43);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(43, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    ctrl_stub_advance_ms(500);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    emit_hid_closed(43);
    emit_acl_disconnected(0x00f0, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_missing_response_reconnect(void){
    printf("controller: PSVR2 missing GET_REPORT does not block a reconnect\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;

    open_incoming_hand(LEFT_ADDR, 0x00f1, 45);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_RESPONSE_TIMEOUT_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    ctrl_stub_capture_begin();
    ctrl_stub_advance_ms(5000);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(strstr(log_buf, "timed out") == NULL);   /* logs once, no timer loop */
    CHECK(ctrl_stub.hid_get_report_calls == 1);    /* no resend while BTstack waits */
    emit_hid_closed(45);
    emit_acl_disconnected(0x00f1, ERROR_CODE_SUCCESS, 0x16);

    /* Reconnect resets the stuck wait and starts a fresh calibration sequence. */
    clear_counters();
    ctrl_stub.hid_get_report_calls = 0;
    open_incoming_hand(LEFT_ADDR, 0x00f2, 46);
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    psvr2_calibration_data(data);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_1, data);
    emit_get_report_response(46, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_CAL_DELAY_MS);
    CHECK(ctrl_stub.hid_get_report_calls == 2);
    psvr2_feature_report(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    emit_get_report_response(46, HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL, report,
                             sizeof(report));
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    emit_hid_closed(46);
    emit_acl_disconnected(0x00f2, ERROR_CODE_SUCCESS, 0x16);
}

static void test_psvr2_refused_request(void){
    printf("controller: PSVR2 refused GET_REPORT keeps default scales\n");
    clear_counters();
    psvr2_set_models(true, false);
    ctrl_stub.hid_get_report_calls = 0;
    ctrl_stub.hid_get_report_status = ERROR_CODE_COMMAND_DISALLOWED;

    open_incoming_hand(LEFT_ADDR, 0x0100, 44);
    ctrl_stub_capture_begin();
    ctrl_stub_advance_ms(WMR_CFG_PSVR2_WAKE_DELAY_MS);
    ctrl_stub_capture_end(log_buf, sizeof(log_buf));
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    CHECK(strstr(log_buf, "request refused; using default scales until reconnect") != NULL);
    ctrl_stub_advance_ms(5000);
    CHECK(ctrl_stub.hid_get_report_calls == 1);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);

    ctrl_stub.hid_get_report_status = ERROR_CODE_SUCCESS;
    emit_hid_closed(44);
    emit_acl_disconnected(0x0100, ERROR_CODE_SUCCESS, 0x16);
}
#endif

int main(void){
    ctrl_stub_reset();
    ctrl_stub_set_addresses(true, LEFT_ADDR, false, NULL);
    wmr_controller_init(NULL);
    emit_stack_working();

    test_disc_disconnect_hands_skips_idle_hands();
    test_disc_disconnect_hands_drops_live_acl_after_hid_close();

    /* Now load RIGHT as well so both hands are known for the remaining tests. */
    ctrl_stub_set_addresses(true, LEFT_ADDR, true, RIGHT_ADDR);
    emit_stack_working();

    test_hid_close_preserves_acl_handle_and_names_hand();
    test_hid_handle_zero_is_valid_acl_handle();
    test_idle_power_off_drops_live_acl_after_hid_close();
    test_manual_disconnect_drops_acl_and_waits_for_close();
    test_manual_disconnect_with_cid_zero_and_live_acl();
    test_manual_disconnect_fallback_to_hid_when_handle_unknown();
    test_manual_disconnect_blocks_incoming_reconnect_until_acl_gone();
    test_manual_disconnect_acl_closes_before_hid_close();
    test_voluntary_hid_close_allows_immediate_reopen();
    test_disconnect_during_connect_releases_attempt();
#if WMR_CFG_PSVR2_WAKE
    test_psvr2_calibration_sequence();
    test_psvr2_two_hands_timers();
    test_psvr2_failed_handshake_retries();
    test_psvr2_invalid_response_retries();
    test_psvr2_exhausted_budget();
    test_psvr2_response_timeout();
    test_psvr2_missing_response_reconnect();
    test_psvr2_refused_request();
#endif

    printf("\n%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
