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

static void emit_inquiry_complete(void){
    uint8_t pkt[3] = {GAP_EVENT_INQUIRY_COMPLETE, 1, ERROR_CODE_SUCCESS};
    wmr_controller_on_hci_event(pkt, sizeof(pkt));
}

static void clear_counters(void){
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

    printf("\n%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
