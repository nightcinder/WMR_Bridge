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

#define _POSIX_C_SOURCE 200809L

/* Fakes for src/wmr_controller.c host tests. See controller_stubs.h. */

#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include "btstack_config.h"
#include "btstack.h"
#include "btstack_tlv.h"
#include "controller_stubs.h"
#include "esp_timer.h"
#include "wmr_cfgmgr.h"
#include "wmr_config.h"
#include "wmr_linkdiag.h"
#include "wmr_transport.h"

ctrl_stub_state_t ctrl_stub;

/* ---- fake clock and run loop -------------------------------------------- */

typedef struct {
    btstack_timer_source_t *timer;
    uint32_t due_ms;
} ctrl_timer_entry_t;

#define CTRL_MAX_TIMERS 16
static ctrl_timer_entry_t timer_entries[CTRL_MAX_TIMERS];
static unsigned timer_count;
static uint64_t now_us;

static uint32_t now_ms(void){
    return (uint32_t) (now_us / 1000u);
}

uint32_t btstack_run_loop_get_time_ms(void){
    return now_ms();
}

int64_t esp_timer_get_time(void){
    return (int64_t) now_us;
}

void btstack_run_loop_set_timer(btstack_timer_source_t *timer, uint32_t timeout_ms){
    timer->timeout_ms = timeout_ms;
    timer->due_ms = now_ms() + timeout_ms;
}

void btstack_run_loop_set_timer_handler(btstack_timer_source_t *timer,
                                        void (*process)(struct btstack_timer_source *ts)){
    timer->process = process;
}

void btstack_run_loop_add_timer(btstack_timer_source_t *timer){
    for (unsigned i = 0; i < timer_count; i++){
        if (timer_entries[i].timer == timer) return;
    }
    if (timer_count >= CTRL_MAX_TIMERS) return;
    timer_entries[timer_count].timer = timer;
    timer_entries[timer_count].due_ms = timer->due_ms;
    timer_count++;
    timer->in_list = true;
}

int btstack_run_loop_remove_timer(btstack_timer_source_t *timer){
    for (unsigned i = 0; i < timer_count; i++){
        if (timer_entries[i].timer != timer) continue;
        for (unsigned j = i + 1; j < timer_count; j++) timer_entries[j - 1] = timer_entries[j];
        timer_count--;
        timer->in_list = false;
        return 1;
    }
    return 0;
}

void btstack_run_loop_set_timer_context(btstack_timer_source_t *timer, void *context){
    timer->context = context;
}

void *btstack_run_loop_get_timer_context(btstack_timer_source_t *timer){
    return timer->context;
}

void ctrl_stub_advance_ms(uint32_t ms){
    const uint32_t target_ms = now_ms() + ms;
    unsigned guard = 0;
    while (guard++ < 100000u){
        int best = -1;
        for (unsigned i = 0; i < timer_count; i++){
            if (timer_entries[i].due_ms > target_ms) continue;
            if (best < 0 || timer_entries[i].due_ms < timer_entries[best].due_ms) best = (int) i;
        }
        if (best < 0) break;
        btstack_timer_source_t *timer = timer_entries[best].timer;
        now_us = (uint64_t) timer_entries[best].due_ms * 1000u;
        for (unsigned j = (unsigned) best + 1; j < timer_count; j++) timer_entries[j - 1] = timer_entries[j];
        timer_count--;
        timer->in_list = false;
        if (timer->process) timer->process(timer);
    }
    if ((uint64_t) target_ms * 1000u > now_us) now_us = (uint64_t) target_ms * 1000u;
}

/* ---- stdout capture ------------------------------------------------------ */

static int saved_stdout_fd = -1;
static FILE *capture_file;

void ctrl_stub_capture_begin(void){
    fflush(stdout);
    capture_file = tmpfile();
    if (!capture_file) return;
    saved_stdout_fd = dup(STDOUT_FILENO);
    if (saved_stdout_fd < 0){
        fclose(capture_file);
        capture_file = NULL;
        return;
    }
    dup2(fileno(capture_file), STDOUT_FILENO);
}

size_t ctrl_stub_capture_end(char *out, size_t cap){
    if (cap == 0) return 0;
    out[0] = '\0';
    fflush(stdout);
    if (saved_stdout_fd >= 0){
        dup2(saved_stdout_fd, STDOUT_FILENO);
        close(saved_stdout_fd);
        saved_stdout_fd = -1;
    }
    if (!capture_file) return 0;
    fseek(capture_file, 0, SEEK_SET);
    size_t n = fread(out, 1, cap - 1, capture_file);
    out[n] = '\0';
    fclose(capture_file);
    capture_file = NULL;
    return n;
}

/* ---- BTstack TLV fake ---------------------------------------------------- */

static int tlv_get_tag(void *context, uint32_t tag, uint8_t *buffer, uint32_t buffer_size){
    (void) context;
    if (tag != WMR_CFG_ADDR_TLV_TAG || !ctrl_stub.tlv_has_record) return 0;
    if (buffer_size < WMR_ADDR_RECORD_SIZE) return 0;
    memcpy(buffer, ctrl_stub.tlv_record, WMR_ADDR_RECORD_SIZE);
    return (int) WMR_ADDR_RECORD_SIZE;
}

static int tlv_store_tag(void *context, uint32_t tag, const uint8_t *data, uint32_t data_size){
    (void) context;
    if (tag != WMR_CFG_ADDR_TLV_TAG || data_size != WMR_ADDR_RECORD_SIZE) return -1;
    memcpy(ctrl_stub.tlv_record, data, WMR_ADDR_RECORD_SIZE);
    ctrl_stub.tlv_has_record = true;
    ctrl_stub.tlv_store_calls++;
    return 0;
}

static void tlv_delete_tag(void *context, uint32_t tag){
    (void) context;
    if (tag != WMR_CFG_ADDR_TLV_TAG) return;
    ctrl_stub.tlv_has_record = false;
    memset(ctrl_stub.tlv_record, 0, sizeof(ctrl_stub.tlv_record));
    ctrl_stub.tlv_delete_calls++;
}

static const btstack_tlv_t fake_tlv = {
    .get_tag = tlv_get_tag,
    .store_tag = tlv_store_tag,
    .delete_tag = tlv_delete_tag,
};

void btstack_tlv_get_instance(const btstack_tlv_t **tlv_impl, void **tlv_context){
    *tlv_impl = &fake_tlv;
    *tlv_context = NULL;
}

/* ---- HCI / GAP / HID fakes ----------------------------------------------- */

const hci_cmd_t hci_set_connection_encryption     = {0x0413};
const hci_cmd_t hci_write_link_supervision_timeout = {HCI_OPCODE_HCI_WRITE_LINK_SUPERVISION_TIMEOUT};
const hci_cmd_t hci_read_link_policy_settings     = {HCI_OPCODE_HCI_READ_LINK_POLICY_SETTINGS};
const hci_cmd_t hci_write_link_policy_settings    = {HCI_OPCODE_HCI_WRITE_LINK_POLICY_SETTINGS};

bool hci_can_send_command_packet_now(void){
    return true;
}

uint8_t hci_send_cmd(const hci_cmd_t *cmd, ...){
    (void) cmd;
    return ERROR_CODE_SUCCESS;
}

void hid_host_init(uint8_t *hid_descriptor_storage, uint16_t hid_descriptor_storage_len){
    (void) hid_descriptor_storage;
    (void) hid_descriptor_storage_len;
}

void hid_host_register_packet_handler(btstack_packet_handler_t callback){
    ctrl_stub.hid_handler = callback;
}

uint8_t hid_host_connect(bd_addr_t remote_addr, uint8_t protocol_mode, uint16_t *hid_cid){
    (void) remote_addr;
    (void) protocol_mode;
    ctrl_stub.hid_connect_calls++;
    if (ctrl_stub.hid_connect_status != ERROR_CODE_SUCCESS) return ctrl_stub.hid_connect_status;
    *hid_cid = ctrl_stub.hid_next_cid++;
    return ERROR_CODE_SUCCESS;
}

void hid_host_disconnect(uint16_t hid_cid){
    if (ctrl_stub.hid_disconnect_calls < CTRL_STUB_MAX_CALLS)
        ctrl_stub.hid_disconnect_cids[ctrl_stub.hid_disconnect_calls] = hid_cid;
    ctrl_stub.hid_disconnect_calls++;
}

void hid_host_accept_connection(uint16_t hid_cid, uint8_t protocol_mode){
    (void) protocol_mode;
    if (ctrl_stub.hid_accept_calls < CTRL_STUB_MAX_CALLS)
        ctrl_stub.hid_accept_cids[ctrl_stub.hid_accept_calls] = hid_cid;
    ctrl_stub.hid_accept_calls++;
}

void hid_host_decline_connection(uint16_t hid_cid){
    if (ctrl_stub.hid_decline_calls < CTRL_STUB_MAX_CALLS)
        ctrl_stub.hid_decline_cids[ctrl_stub.hid_decline_calls] = hid_cid;
    ctrl_stub.hid_decline_calls++;
}

uint8_t hid_host_send_get_report(uint16_t hid_cid, uint8_t report_type, uint8_t report_id){
    if (ctrl_stub.hid_get_report_calls < CTRL_STUB_MAX_CALLS){
        unsigned i = ctrl_stub.hid_get_report_calls;
        ctrl_stub.hid_get_report_cids[i] = hid_cid;
        ctrl_stub.hid_get_report_types[i] = report_type;
        ctrl_stub.hid_get_report_ids[i] = report_id;
    }
    ctrl_stub.hid_get_report_calls++;
    return ctrl_stub.hid_get_report_status;
}

uint8_t hid_host_send_report(hci_con_handle_t hid_cid, uint8_t report_id,
                             const uint8_t *report, uint16_t report_len){
    (void) hid_cid;
    (void) report_id;
    (void) report;
    (void) report_len;
    return ERROR_CODE_SUCCESS;
}

uint8_t gap_disconnect(hci_con_handle_t handle){
    if (ctrl_stub.gap_disconnect_calls < CTRL_STUB_MAX_CALLS)
        ctrl_stub.gap_disconnect_handles[ctrl_stub.gap_disconnect_calls] = handle;
    ctrl_stub.gap_disconnect_calls++;
    return ERROR_CODE_SUCCESS;
}

bool gap_get_link_key_for_bd_addr(bd_addr_t addr, link_key_t link_key, link_key_type_t *type){
    (void) addr;
    (void) link_key;
    (void) type;
    return false;
}

bool gap_drop_link_key_for_bd_addr(bd_addr_t addr){
    (void) addr;
    return true;
}

hci_role_t gap_get_role(hci_con_handle_t handle){
    (void) handle;
    return HCI_ROLE_MASTER;
}

uint8_t gap_request_role(bd_addr_t addr, hci_role_t role){
    (void) addr;
    (void) role;
    return ERROR_CODE_SUCCESS;
}

void gap_set_link_supervision_timeout(uint16_t timeout){
    (void) timeout;
}

int gap_inquiry_start(uint8_t duration_in_1280ms_units){
    (void) duration_in_1280ms_units;
    ctrl_stub.inquiry_start_calls++;
    return 0;
}

void gap_inquiry_stop(void){
    ctrl_stub.inquiry_stop_calls++;
}

uint8_t gap_remote_name_request(const bd_addr_t addr, uint8_t page_scan_repetition_mode, uint16_t clock_offset){
    (void) addr;
    (void) page_scan_repetition_mode;
    (void) clock_offset;
    return 0;
}

uint8_t gap_pin_code_negative(bd_addr_t addr){
    (void) addr;
    return 0;
}

uint8_t gap_ssp_confirmation_response(bd_addr_t addr){
    (void) addr;
    return 0;
}

void gap_register_classic_connection_filter(gap_classic_connection_filter_t filter){
    ctrl_stub.classic_filter = filter;
}

/* ---- sibling firmware module fakes --------------------------------------- */

void wmr_cfgmgr_on_descriptor(unsigned hand){ (void) hand; }
void wmr_cfgmgr_on_closed(unsigned hand){ (void) hand; ctrl_stub.cfgmgr_closed_calls++; }
void wmr_cfgmgr_on_report(unsigned hand, const uint8_t *report, uint16_t length){
    (void) hand; (void) report; (void) length;
}
void wmr_cfgmgr_on_activity(unsigned hand, const wmr_controller_state_t *state){
    (void) hand; (void) state;
}
void wmr_cfgmgr_set_blob(unsigned hand, const uint8_t *data, uint32_t length){
    (void) hand; (void) data; (void) length;
}
void wmr_cfgmgr_clear_blob(unsigned hand){ (void) hand; }

void wmr_linkdiag_link_identified(unsigned hand, hci_con_handle_t handle){
    (void) hand; (void) handle; ctrl_stub.linkdiag_identified_calls++;
}

void wmr_transport_advertising_ready(const char *reason){
    (void) reason; ctrl_stub.adv_ready_calls++;
}

/* ---- helpers ------------------------------------------------------------- */

void ctrl_stub_set_addresses(bool left_valid, const uint8_t left[6],
                             bool right_valid, const uint8_t right[6]){
    wmr_addr_record_t r;
    memset(&r, 0, sizeof(r));
    if (left_valid && left){
        r.valid[WMR_HAND_LEFT] = true;
        r.model[WMR_HAND_LEFT] = WMR_MODEL_WMR;
        memcpy(r.address[WMR_HAND_LEFT], left, 6);
    }
    if (right_valid && right){
        r.valid[WMR_HAND_RIGHT] = true;
        r.model[WMR_HAND_RIGHT] = WMR_MODEL_WMR;
        memcpy(r.address[WMR_HAND_RIGHT], right, 6);
    }
    wmr_addr_record_pack(&r, ctrl_stub.tlv_record);
    ctrl_stub.tlv_has_record = true;
}

void ctrl_stub_set_model(unsigned hand, wmr_model_t model){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    unsigned shift = 2u * hand;
    ctrl_stub.tlv_record[14] = (uint8_t) ((ctrl_stub.tlv_record[14] & ~(0x3u << shift)) |
                                         (((unsigned) model & 0x3u) << shift));
}

void ctrl_stub_emit_hid(uint8_t *packet, uint16_t size){
    if (ctrl_stub.hid_handler) ctrl_stub.hid_handler(HCI_EVENT_PACKET, 0, packet, size);
}

int ctrl_stub_classic_filter(bd_addr_t address, hci_link_type_t link_type){
    return ctrl_stub.classic_filter ? ctrl_stub.classic_filter(address, link_type) : 1;
}

void ctrl_stub_reset(void){
    memset(&ctrl_stub, 0, sizeof(ctrl_stub));
    memset(timer_entries, 0, sizeof(timer_entries));
    timer_count = 0;
    now_us = 1000000u;  /* start at 1 s so idle_power_off_ms != 0 */
    ctrl_stub.hid_next_cid = 10;
}
