/*
 * Host tests for src/wmr_cfgmgr.c: the FF13 config-block manager that runs on
 * BTstack timers. A fake run loop and a fake hid_host_send_report drive the
 * real state machine, so the request sequence, retries, timeouts, disconnect,
 * READY cache, enable-streaming commands and the keep-alive are exercised
 * without a radio.
 *
 * Not tested here: that a controller answers these commands, the HID callback
 * plumbing and the GATT database.
 */

#include <stdio.h>
#include <string.h>
#include "btstack_config.h"
#include "btstack.h"
#include "wmr_cfg.h"
#include "wmr_cfgmgr.h"
#include "host_stubs.h"

static int checks, failures;

#define CHECK(cond) do { checks++; if (!(cond)){ failures++; \
    printf("  FAIL line %d: %s\n", __LINE__, #cond); } } while (0)

static char output[8192];
static unsigned listener_calls;
static unsigned listener_last_hand;

static void listener(unsigned hand){
    listener_calls++;
    listener_last_hand = hand;
}

static void put_u32(uint8_t *out, uint32_t value){
    out[0] = (uint8_t) (value & 0xffu);
    out[1] = (uint8_t) ((value >> 8) & 0xffu);
    out[2] = (uint8_t) ((value >> 16) & 0xffu);
    out[3] = (uint8_t) ((value >> 24) & 0xffu);
}

/* One config response as BTstack delivers it: 0xA1, then the 78-byte report. */
static void feed_response(unsigned hand, uint8_t block, uint32_t remain,
                          const uint8_t *data, uint8_t length){
    uint8_t report[1 + WMR_CFG_RESP_SIZE];
    memset(report, 0, sizeof(report));
    report[0] = WMR_CFG_HID_DATA_HEADER;
    report[1] = 0x02;                       /* report ID */
    report[3] = WMR_CFG_CMD_BLOCK_READ;
    report[5] = block;
    put_u32(&report[6], remain);
    report[10] = length;
    if (length && data) memcpy(&report[11], data, length);
    wmr_cfgmgr_on_report(hand, report, (uint16_t) sizeof(report));
}

static void feed_raw(unsigned hand, const uint8_t *report, uint16_t length){
    wmr_cfgmgr_on_report(hand, report, length);
}

static void setup(unsigned hand){
    host_reset();
    listener_calls = 0;
    listener_last_hand = 99;
    wmr_cfgmgr_init(listener);
    host.status[hand].connected = true;
    host.cid[hand] = 1;
}

static void start_read(unsigned hand){
    wmr_cfgmgr_on_descriptor(hand);
    host_advance_ms(1000);                  /* CFG_START_DELAY_MS */
}

static wmr_controller_state_t state_with_gyro(float x, float y, float z){
    wmr_controller_state_t state;
    memset(&state, 0, sizeof(state));
    state.gyro[0] = x;
    state.gyro[1] = y;
    state.gyro[2] = z;
    return state;
}

static void test_full_read(void){
    printf("cfgmgr: full read, READY cache and enable commands\n");
    setup(WMR_HAND_LEFT);
    const uint8_t *blob = NULL;
    uint32_t total = 0;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_NOT_READ);
    CHECK(blob != NULL && total == 0);

    wmr_cfgmgr_on_descriptor(WMR_HAND_LEFT);
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READING);
    CHECK(listener_calls == 1 && listener_last_hand == WMR_HAND_LEFT);
    CHECK(host_hid.calls == 0);
    host_advance_ms(999);
    CHECK(host_hid.calls == 0);             /* the start delay is real */
    host_advance_ms(1);
    CHECK(host_hid.calls == 1);
    CHECK(host_hid.last_cid == 1 && host_hid.last_report_id == 0x06);
    CHECK(host_hid.last_report[0] == WMR_CFG_CMD_BLOCK_READ);
    CHECK(host_hid.last_report[1] == 0x02);                         /* block 0x02 */
    CHECK(host_hid.last_report[2] == 0xFF && host_hid.last_report[5] == 0xFF);   /* ADDR_FIRST */

    uint8_t first[60];
    for (unsigned i = 0; i < sizeof(first); i++) first[i] = (uint8_t) (i + 1);
    feed_response(WMR_HAND_LEFT, 0x02, 40, first, (uint8_t) sizeof(first));
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READING);
    CHECK(host_hid.calls == 1);             /* the 10 ms spacing has not elapsed yet */
    host_advance_ms(10);
    CHECK(host_hid.calls == 2);
    CHECK(host_hid.last_report[2] == 40 && host_hid.last_report[3] == 0 &&
          host_hid.last_report[4] == 0 && host_hid.last_report[5] == 0);

    uint8_t second[40];
    for (unsigned i = 0; i < sizeof(second); i++) second[i] = (uint8_t) (100 + i);
    feed_response(WMR_HAND_LEFT, 0x02, 0, second, (uint8_t) sizeof(second));
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
    CHECK(total == 100);
    CHECK(listener_calls == 2 && listener_last_hand == WMR_HAND_LEFT);
    CHECK(memcmp(blob, first, sizeof(first)) == 0);
    CHECK(memcmp(blob + sizeof(first), second, sizeof(second)) == 0);

    host_capture_begin();
    wmr_cfgmgr_print();
    host_capture_end(output, sizeof(output));
    CHECK(strstr(output, "FF13 LEFT state=2 total=100") != NULL);
    CHECK(strstr(output, "send_errors=0") != NULL);

    /* Two enable-streaming commands, spaced by WMR_CFG_SPACING_MS. */
    const unsigned before = host_hid.calls;
    host_advance_ms(10);
    CHECK(host_hid.calls == before + 1);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x01);
    host_advance_ms(10);
    CHECK(host_hid.calls == before + 2);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x02 &&
          host_hid.last_report[2] == 0xE1);
    host_advance_ms(100);
    CHECK(host_hid.calls == before + 2);    /* exactly two */

    /* READY survives a disconnect, and a reconnect re-sends both enable commands without
     * reading block 0x02 again. */
    wmr_cfgmgr_on_closed(WMR_HAND_LEFT);
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
    CHECK(total == 100);
    host_advance_ms(WMR_CFG_KEEPALIVE_MS * 3);
    CHECK(host_hid.calls == before + 2);    /* no keep-alive while disconnected */
    wmr_cfgmgr_on_descriptor(WMR_HAND_LEFT);
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == before + 3);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x01);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == before + 4);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x02 &&
          host_hid.last_report[2] == 0xE1);
    host_advance_ms(WMR_CFG_KEEPALIVE_MS);
    CHECK(host_hid.calls == before + 4);    /* the keep-alive timer was re-armed */
}

static void complete_read(unsigned hand){
    start_read(hand);
    uint8_t data[10] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10};
    feed_response(hand, 0x02, 0, data, (uint8_t) sizeof(data));
}

static void test_keepalive(void){
    printf("cfgmgr: keep-alive re-sends the enable pair while connected\n");
    CHECK(WMR_CFG_KEEPALIVE_MS > 0);
    setup(WMR_HAND_LEFT);
    complete_read(WMR_HAND_LEFT);
    const uint8_t *blob = NULL;
    uint32_t total = 0;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);

    host_advance_ms(WMR_CFG_SPACING_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);
    const unsigned after_pair = host_hid.calls;

    /* The timer fires at the interval, then the pair goes out one spacing apart. */
    host_advance_ms(WMR_CFG_KEEPALIVE_MS);
    CHECK(host_hid.calls == after_pair);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == after_pair + 1);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x01);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == after_pair + 2);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x02 &&
          host_hid.last_report[2] == 0xE1);

    /* A second period repeats the pair. */
    host_advance_ms(WMR_CFG_KEEPALIVE_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == after_pair + 3);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == after_pair + 4);

    /* Disconnecting clears the keep-alive timer. */
    wmr_cfgmgr_on_closed(WMR_HAND_LEFT);
    const unsigned closed = host_hid.calls;
    host_advance_ms(WMR_CFG_KEEPALIVE_MS * 4);
    CHECK(host_hid.calls == closed);
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
}

static void test_activity_predicate(void){
    printf("cfgmgr: activity thresholds cover buttons, axes and gyro motion\n");
    wmr_controller_state_t state;
    memset(&state, 0, sizeof(state));
    CHECK(!wmr_cfgmgr_state_is_active(NULL));
    CHECK(!wmr_cfgmgr_state_is_active(&state));

    state.home = true;
    CHECK(wmr_cfgmgr_state_is_active(&state));
    state.home = false;

    state.trigger = 0.04f;
    CHECK(!wmr_cfgmgr_state_is_active(&state));
    state.trigger = 0.06f;
    CHECK(wmr_cfgmgr_state_is_active(&state));
    state.trigger = 0.0f;

    state.thumbstick_x = -0.11f;
    CHECK(wmr_cfgmgr_state_is_active(&state));
    state.thumbstick_x = 0.09f;
    CHECK(!wmr_cfgmgr_state_is_active(&state));

    state = state_with_gyro(0.05f, 0.05f, 0.05f);
    CHECK(!wmr_cfgmgr_state_is_active(&state));      /* sum 0.15 is not above */
    state = state_with_gyro(0.05f, 0.05f, 0.06f);
    CHECK(wmr_cfgmgr_state_is_active(&state));
    state = state_with_gyro(0.0f, -0.09f, 0.0f);
    CHECK(wmr_cfgmgr_state_is_active(&state));
}

static void test_idle_sleep_and_wake(void){
    printf("cfgmgr: idle sleep pauses 0x06 and activity wakes it\n");
    CHECK(WMR_CFG_IDLE_SLEEP_MS > 0);
    CHECK(WMR_CFG_IDLE_POWEROFF_MS >= WMR_CFG_IDLE_SLEEP_MS);
    setup(WMR_HAND_LEFT);
    complete_read(WMR_HAND_LEFT);
    host_advance_ms(WMR_CFG_SPACING_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);

    wmr_controller_state_t active = state_with_gyro(0.5f, 0.0f, 0.0f);
    wmr_cfgmgr_on_activity(WMR_HAND_LEFT, &active);
    const unsigned active_calls = host_hid.calls;

    /* The pair still goes out while the hand is active. */
    host_advance_ms(WMR_CFG_KEEPALIVE_MS);
    host_advance_ms(WMR_CFG_SPACING_MS * 2);
    CHECK(host_hid.calls > active_calls);

    /* Cross the sleep threshold; the next keep-alive tick must not send anything. */
    host_advance_ms(WMR_CFG_IDLE_SLEEP_MS);
    const unsigned at_sleep = host_hid.calls;
    host_advance_ms(WMR_CFG_KEEPALIVE_MS * 2);
    CHECK(host_hid.calls == at_sleep);

    /* A quiet 0x01 report (below every threshold) does not wake it. */
    wmr_controller_state_t quiet = state_with_gyro(0.01f, 0.01f, 0.01f);
    wmr_cfgmgr_on_activity(WMR_HAND_LEFT, &quiet);
    host_advance_ms(WMR_CFG_SPACING_MS * 2);
    CHECK(host_hid.calls == at_sleep);

    /* Activity wakes it with the enable pair, one spacing apart, and the keep-alive
     * cadence resumes afterwards. */
    wmr_cfgmgr_on_activity(WMR_HAND_LEFT, &active);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == at_sleep + 1);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x01);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == at_sleep + 2);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x02);
    host_advance_ms(WMR_CFG_KEEPALIVE_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == at_sleep + 3);
    CHECK(host_hid.last_report[0] == 0x03 && host_hid.last_report[1] == 0x01);
}

static void test_idle_poweroff(void){
    printf("cfgmgr: idle power-off disconnects and stops the keep-alive\n");
    CHECK(WMR_CFG_IDLE_POWEROFF_MS > 0);
    setup(WMR_HAND_RIGHT);
    complete_read(WMR_HAND_RIGHT);
    host_advance_ms(WMR_CFG_SPACING_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);

    wmr_controller_state_t active = state_with_gyro(0.5f, 0.0f, 0.0f);
    wmr_cfgmgr_on_activity(WMR_HAND_RIGHT, &active);

    /* Sleep first, then the remaining power-off interval. */
    host_advance_ms(WMR_CFG_IDLE_SLEEP_MS);
    const unsigned at_sleep = host_hid.calls;
    host_advance_ms(WMR_CFG_IDLE_POWEROFF_MS - WMR_CFG_IDLE_SLEEP_MS - 1);
    CHECK(host.disconnect_calls[WMR_HAND_RIGHT] == 0);
    CHECK(host_hid.calls == at_sleep);
    host_advance_ms(1);
    CHECK(host.disconnect_calls[WMR_HAND_RIGHT] == 1);
    CHECK(host_hid.calls == at_sleep);

    /* A report still in flight after the disconnect does not wake it. */
    wmr_cfgmgr_on_activity(WMR_HAND_RIGHT, &active);
    host_advance_ms(WMR_CFG_KEEPALIVE_MS * 2);
    CHECK(host_hid.calls == at_sleep);
    CHECK(host.disconnect_calls[WMR_HAND_RIGHT] == 1);
}

static void test_disconnect_mid_read(void){
    printf("cfgmgr: disconnect abandons the read, next descriptor starts over\n");
    setup(WMR_HAND_RIGHT);
    start_read(WMR_HAND_RIGHT);
    CHECK(host_hid.calls == 1);
    wmr_cfgmgr_on_closed(WMR_HAND_RIGHT);
    const uint8_t *blob = NULL;
    uint32_t total = 123;
    CHECK(wmr_cfgmgr_get(WMR_HAND_RIGHT, &blob, &total) == WMR_CFG_NOT_READ);
    CHECK(total == 0);
    host_advance_ms(1000);
    CHECK(host_hid.calls == 1);             /* timer disarmed */

    start_read(WMR_HAND_RIGHT);
    CHECK(host_hid.calls == 2);
    CHECK(host_hid.last_report[2] == 0xFF); /* a fresh read starts at ADDR_FIRST */
}

static void test_timeouts(void){
    printf("cfgmgr: three retries then FAILED, enables still sent\n");
    setup(WMR_HAND_LEFT);
    start_read(WMR_HAND_LEFT);
    CHECK(host_hid.calls == 1);
    for (unsigned retry = 0; retry < WMR_CFG_MAX_RETRIES; retry++){
        host_advance_ms(WMR_CFG_TIMEOUT_MS);
        CHECK(host_hid.calls == retry + 2);
        CHECK(host_hid.last_report[2] == 0xFF);     /* the same request is retried */
    }
    host_advance_ms(WMR_CFG_TIMEOUT_MS);
    CHECK(host_hid.calls == WMR_CFG_MAX_RETRIES + 1);   /* no fifth read request */
    const uint8_t *blob = NULL;
    uint32_t total = 99;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_BLOCK_FAILED);
    CHECK(total == 0);
    CHECK(listener_calls >= 2);

    const unsigned before = host_hid.calls;
    host_advance_ms(WMR_CFG_SPACING_MS);
    host_advance_ms(WMR_CFG_SPACING_MS);
    CHECK(host_hid.calls == before + 2);    /* both enable commands after a failure */
}

static void test_late_response_and_retry_duplicate(void){
    printf("cfgmgr: late response then identical retry response still completes\n");
    setup(WMR_HAND_LEFT);
    start_read(WMR_HAND_LEFT);
    CHECK(host_hid.calls == 1);
    host_advance_ms(WMR_CFG_TIMEOUT_MS);        /* retry the first read request */
    CHECK(host_hid.calls == 2);
    CHECK(host_hid.last_report[2] == 0xFF && host_hid.last_report[5] == 0xFF);

    uint8_t first[60], second[40];
    for (unsigned i = 0; i < sizeof(first); i++) first[i] = (uint8_t) (i + 1);
    for (unsigned i = 0; i < sizeof(second); i++) second[i] = (uint8_t) (100 + i);

    /* The original request's answer arrives after the retry was sent. */
    feed_response(WMR_HAND_LEFT, 0x02, 40, first, (uint8_t) sizeof(first));
    const uint8_t *blob = NULL;
    uint32_t total = 0;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READING);
    CHECK(host_hid.calls == 2);

    /* The retry's identical answer must not fail the block or restart the spacing timer. */
    host_advance_ms(WMR_CFG_SPACING_MS / 2);
    feed_response(WMR_HAND_LEFT, 0x02, 40, first, (uint8_t) sizeof(first));
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READING);
    CHECK(host_hid.calls == 2);
    host_advance_ms(WMR_CFG_SPACING_MS / 2 - 1);
    CHECK(host_hid.calls == 2);
    host_advance_ms(1);
    CHECK(host_hid.calls == 3);
    CHECK(host_hid.last_report[2] == 40 && host_hid.last_report[3] == 0 &&
          host_hid.last_report[4] == 0 && host_hid.last_report[5] == 0);

    feed_response(WMR_HAND_LEFT, 0x02, 0, second, (uint8_t) sizeof(second));
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
    CHECK(total == 100);
    CHECK(memcmp(blob, first, sizeof(first)) == 0);
    CHECK(memcmp(blob + sizeof(first), second, sizeof(second)) == 0);
}

static void test_bad_responses_ignored(void){
    printf("cfgmgr: wrong block, wrong command and short reports change nothing\n");
    setup(WMR_HAND_LEFT);
    start_read(WMR_HAND_LEFT);
    const unsigned requests = host_hid.calls;

    feed_raw(WMR_HAND_LEFT, NULL, 0);
    const uint8_t short_report[] = {WMR_CFG_HID_DATA_HEADER};
    feed_raw(WMR_HAND_LEFT, short_report, sizeof(short_report));
    uint8_t wrong_id[1 + WMR_CFG_RESP_SIZE];
    memset(wrong_id, 0, sizeof(wrong_id));
    wrong_id[0] = WMR_CFG_HID_DATA_HEADER;
    wrong_id[1] = 0x09;
    feed_raw(WMR_HAND_LEFT, wrong_id, (uint16_t) sizeof(wrong_id));
    feed_response(WMR_HAND_LEFT, 0x03, 10, NULL, 10);      /* another block */
    /* Same block, wrong command: rewrite the command byte by hand. */
    uint8_t wrong_command[1 + WMR_CFG_RESP_SIZE];
    memset(wrong_command, 0, sizeof(wrong_command));
    wrong_command[0] = WMR_CFG_HID_DATA_HEADER;
    wrong_command[1] = 0x02;
    wrong_command[3] = 0x03;
    wrong_command[5] = 0x02;
    wrong_command[10] = 10;
    feed_raw(WMR_HAND_LEFT, wrong_command, (uint16_t) sizeof(wrong_command));

    const uint8_t *blob = NULL;
    uint32_t total = 0;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READING);
    CHECK(host_hid.calls == requests);
    /* The read is still alive: a good response completes it. */
    uint8_t data[10] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10};
    feed_response(WMR_HAND_LEFT, 0x02, 0, data, (uint8_t) sizeof(data));
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_READY);
    CHECK(total == 10);
}

static void test_failures(void){
    printf("cfgmgr: oversized block and empty progress fail the read\n");
    setup(WMR_HAND_LEFT);
    start_read(WMR_HAND_LEFT);
    feed_response(WMR_HAND_LEFT, 0x02, WMR_CFG_MAX_BLOCK, NULL, 1);
    const uint8_t *blob = NULL;
    uint32_t total = 7;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_BLOCK_FAILED);
    CHECK(total == 0);

    setup(WMR_HAND_LEFT);
    start_read(WMR_HAND_LEFT);
    feed_response(WMR_HAND_LEFT, 0x02, 100, NULL, 0);   /* zero bytes while 100 remain */
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &blob, &total) == WMR_CFG_BLOCK_FAILED);
}

static void test_send_error(void){
    printf("cfgmgr: a failed HID send still arms the timeout and is counted\n");
    setup(WMR_HAND_LEFT);
    host_hid.status = ERROR_CODE_COMMAND_DISALLOWED;
    wmr_cfgmgr_on_descriptor(WMR_HAND_LEFT);
    host_advance_ms(1000);
    CHECK(host_hid.calls == 1);
    CHECK(host_pending_timers() > 0);
    host_capture_begin();
    wmr_cfgmgr_print();
    host_capture_end(output, sizeof(output));
    CHECK(strstr(output, "send_errors=1") != NULL);
    host_advance_ms(WMR_CFG_TIMEOUT_MS);
    CHECK(host_hid.calls == 2);             /* the timeout retried */
}

static void test_invalid_hand(void){
    printf("cfgmgr: hand out of range is a no-op\n");
    setup(WMR_HAND_LEFT);
    wmr_cfgmgr_on_descriptor(2);
    wmr_cfgmgr_on_closed(2);
    const uint8_t report[] = {WMR_CFG_HID_DATA_HEADER, 0x02};
    wmr_cfgmgr_on_report(2, report, (uint16_t) sizeof(report));
    host_advance_ms(5000);
    CHECK(host_hid.calls == 0);
    const uint8_t *blob = (const uint8_t *) 1;
    uint32_t total = 5;
    CHECK(wmr_cfgmgr_get(2, &blob, &total) == WMR_CFG_NOT_READ);
    CHECK(blob == NULL && total == 0);
}

static void test_external_blob(void){
    printf("cfgmgr: external blob is READY and can be cleared on a controller change\n");
    setup(WMR_HAND_LEFT);
    const uint8_t blob[42] = { 1, 2, 3 };
    wmr_cfgmgr_set_blob(WMR_HAND_LEFT, blob, sizeof(blob));
    const uint8_t *got = NULL;
    uint32_t total = 0;
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &got, &total) == WMR_CFG_READY);
    CHECK(total == sizeof(blob) && got && memcmp(got, blob, sizeof(blob)) == 0);
    wmr_cfgmgr_clear_blob(WMR_HAND_LEFT);
    CHECK(wmr_cfgmgr_get(WMR_HAND_LEFT, &got, &total) == WMR_CFG_NOT_READ);
    CHECK(total == 0);
    wmr_cfgmgr_clear_blob(2);               /* out of range is a no-op */
    wmr_cfgmgr_clear_blob(WMR_HAND_RIGHT);
}

int main(void){
    test_full_read();
    test_keepalive();
    test_activity_predicate();
    test_idle_sleep_and_wake();
    test_idle_poweroff();
    test_disconnect_mid_read();
    test_timeouts();
    test_late_response_and_retry_duplicate();
    test_bad_responses_ignored();
    test_failures();
    test_send_error();
    test_invalid_hand();
    test_external_blob();
    printf("\n%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
