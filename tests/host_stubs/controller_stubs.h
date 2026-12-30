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
 * BTstack and sibling-module fakes for tests/test_controller.c, which links
 * the real src/wmr_controller.c (and therefore cannot link host_stubs.c,
 * which defines fake wmr_controller_* entry points).
 */

#ifndef CONTROLLER_STUBS_H
#define CONTROLLER_STUBS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "btstack.h"
#include "wmr_discovery.h"

#define CTRL_STUB_MAX_CALLS 16

typedef struct {
    unsigned gap_disconnect_calls;
    hci_con_handle_t gap_disconnect_handles[CTRL_STUB_MAX_CALLS];

    unsigned hid_connect_calls;
    uint16_t hid_next_cid;
    uint8_t  hid_connect_status;

    unsigned hid_disconnect_calls;
    uint16_t hid_disconnect_cids[CTRL_STUB_MAX_CALLS];

    unsigned hid_accept_calls;
    uint16_t hid_accept_cids[CTRL_STUB_MAX_CALLS];

    unsigned hid_decline_calls;
    uint16_t hid_decline_cids[CTRL_STUB_MAX_CALLS];

    unsigned hid_get_report_calls;
    uint16_t hid_get_report_cids[CTRL_STUB_MAX_CALLS];
    uint8_t  hid_get_report_types[CTRL_STUB_MAX_CALLS];
    uint8_t  hid_get_report_ids[CTRL_STUB_MAX_CALLS];
    uint8_t  hid_get_report_status;   /* returned by hid_host_send_get_report */

    unsigned inquiry_start_calls;
    unsigned inquiry_stop_calls;

    unsigned cfgmgr_closed_calls;
    unsigned linkdiag_identified_calls;
    unsigned adv_ready_calls;

    bool     tlv_has_record;
    uint8_t  tlv_record[WMR_ADDR_RECORD_SIZE];
    unsigned tlv_store_calls;
    unsigned tlv_delete_calls;

    btstack_packet_handler_t hid_handler;
    gap_classic_connection_filter_t classic_filter;
} ctrl_stub_state_t;

extern ctrl_stub_state_t ctrl_stub;

void ctrl_stub_reset(void);
void ctrl_stub_set_addresses(bool left_valid, const uint8_t left[6],
                             bool right_valid, const uint8_t right[6]);
void ctrl_stub_set_model(unsigned hand, wmr_model_t model);

void ctrl_stub_advance_ms(uint32_t ms);
void ctrl_stub_capture_begin(void);
size_t ctrl_stub_capture_end(char *out, size_t cap);

void ctrl_stub_emit_hid(uint8_t *packet, uint16_t size);
int  ctrl_stub_classic_filter(bd_addr_t address, hci_link_type_t link_type);

#endif /* CONTROLLER_STUBS_H */
