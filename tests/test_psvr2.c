/*
 * Host tests for src/wmr_psvr2.c and the PSVR2 decode path in wmr_decoded.c.
 *
 * Protocol constants and math follow Monado's pssense driver:
 *   src/xrt/drivers/pssense/pssense_protocol.h
 *   src/xrt/drivers/pssense/pssense_driver.c
 * See docs/PSVR2.md. No controller or BTstack radio is involved.
 */

#include <math.h>
#include <stdio.h>
#include <string.h>
#include "wmr_config.h"
#include "wmr_decoded.h"
#include "wmr_psvr2.h"

static int checks, failures;

#define CHECK(cond) do { checks++; if (!(cond)){ failures++; \
    printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } } while (0)

static int nearf(float a, float b, float eps){ return fabsf(a - b) <= eps; }

static void put16(uint8_t *p, int value){
    uint16_t v = (uint16_t) (int16_t) value;
    p[0] = (uint8_t) (v & 0xFFu);
    p[1] = (uint8_t) (v >> 8);
}

static void put32(uint8_t *p, uint32_t v){
    for (unsigned i = 0; i < 4; i++) p[i] = (uint8_t) (v >> (8 * i));
}

/* Same CRC calculation as wmr_psvr2_input_crc_ok: Monado pssense_handle_read seeds
 * CRC-32 with INPUT_REPORT_CRC32_SEED (0xA1), feeds the 74 report bytes after the
 * bridge's A1 header and stores the result little-endian at bytes 75..78. */
static void seal_input_crc(uint8_t *f){
    uint8_t seed = WMR_PSVR2_INPUT_CRC_SEED;
    uint32_t crc = wmr_psvr2_crc32(0, &seed, 1);
    crc = wmr_psvr2_crc32(crc, f + 1, WMR_PSVR2_INPUT_CRC_BODY);
    put32(f + WMR_PSVR2_INPUT_CRC_OFFSET, crc);
}

static void build_input(uint8_t f[WMR_PSVR2_INPUT_FRAME_MAX]){
    memset(f, 0, WMR_PSVR2_INPUT_FRAME_MAX);
    f[0] = WMR_PSVR2_HID_HEADER;
    f[1] = WMR_PSVR2_INPUT_REPORT_ID;
    f[2] = 0x01;
    f[3] = 192;                  /* stick x +0.5 */
    f[4] = 64;                   /* stick y +0.5 */
    f[5] = 200;                  /* trigger */
    f[10] = 0x10;                /* L1 squeeze */
    f[11] = 0x15;                /* PS + Share + L3 */
    put16(f + 18, 210);
    put16(f + 20, 480);
    put16(f + 22, 1030);
    put16(f + 24, 4196);
    put16(f + 26, -4096);
    put16(f + 28, 2048);
    put32(f + 30, 1000);
    f[34] = 42;
    f[44] = 0x65;
    seal_input_crc(f);
}

/* Feature 0x05 CRC as Monado pssense_get_calibration_data computes it: seed 0xA3,
 * then the 60 report bytes before the trailing little-endian CRC at bytes 60..63. */
static void seal_feature_crc(uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE]){
    uint8_t seed = WMR_PSVR2_FEATURE_CRC_SEED;
    uint32_t crc = wmr_psvr2_crc32(0, &seed, 1);
    crc = wmr_psvr2_crc32(crc, report, WMR_PSVR2_FEATURE_CRC_OFFSET);
    put32(report + WMR_PSVR2_FEATURE_CRC_OFFSET, crc);
}

static void build_feature(uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE],
                          uint8_t part, const uint8_t *chunk){
    memset(report, 0, WMR_PSVR2_FEATURE_REPORT_SIZE);
    report[0] = WMR_PSVR2_CAL_FEATURE_ID;
    report[1] = part;
    memcpy(report + 2, chunk, WMR_PSVR2_CAL_CHUNK_SIZE);
    seal_feature_crc(report);
}

/* 116-byte struct pssense_calibration_data (pssense_protocol.h). Values chosen so
 * the expected results are exact in terms of pi and 9.80665:
 *   accel plus/minus x = 4196/-3996 (bias 100, 1 g span 4096)
 *   accel plus/minus y = 4000/-4192 (bias -96, 1 g span 4096)
 *   accel plus/minus z = 4096/-4096 (bias 0, 1 g span 4096)
 *   gyro bias = 10/-20/30; plus/minus spans = 100/500/1000 counts
 *   gyro_speed_ref1/ref2 = 180/180 -> 180 deg/s = pi rad/s */
static void build_calibration_data(uint8_t data[WMR_PSVR2_CAL_DATA_SIZE]){
    memset(data, 0, WMR_PSVR2_CAL_DATA_SIZE);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_X, 4196);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_X, -3996);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Y, 4000);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Y, -4192);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Z, 4096);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Z, -4096);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_X, 10);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Y, -20);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Z, 30);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_X, 110);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_X, -90);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Y, 480);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Y, -520);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Z, 1030);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Z, -970);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF1, 180);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF2, 180);
}

static void load_calibration(unsigned hand){
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    build_calibration_data(data);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_calibration_chunk(hand, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_STORED);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    CHECK(wmr_psvr2_calibration_chunk(hand, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_COMPLETE);
}

static void test_crc32(void){
    printf("CRC-32 matches standard IEEE and Monado's chained crc32_le\n");
    static const uint8_t digits[] = "123456789";
    CHECK(wmr_psvr2_crc32(0, digits, 9) == 0xCBF43926u);
    uint32_t split = wmr_psvr2_crc32(0, digits, 4);
    split = wmr_psvr2_crc32(split, digits + 4, 5);
    CHECK(split == 0xCBF43926u);

    uint8_t f[WMR_PSVR2_INPUT_FRAME_MAX];
    build_input(f);
    /* Monado's seed-then-report form equals CRC-32 over the A1 byte plus 74 bytes. */
    CHECK(wmr_psvr2_crc32(0, f, WMR_PSVR2_INPUT_CRC_OFFSET) ==
          ((uint32_t) f[75] | ((uint32_t) f[76] << 8) |
           ((uint32_t) f[77] << 16) | ((uint32_t) f[78] << 24)));
}

static void test_input_crc(void){
    printf("PSVR2 input report CRC check\n");
    uint8_t f[WMR_PSVR2_INPUT_FRAME_MAX];
    build_input(f);
    CHECK(wmr_psvr2_input_crc_ok(f, sizeof(f)));
    CHECK(wmr_psvr2_is_input_report(f, sizeof(f)));
    CHECK(!wmr_psvr2_input_crc_ok(NULL, sizeof(f)));
    CHECK(!wmr_psvr2_input_crc_ok(f, (uint16_t) (sizeof(f) - 1)));
    CHECK(!wmr_psvr2_input_crc_ok(f, (uint16_t) (sizeof(f) + 1)));

    f[18] ^= 0x01u;                      /* payload byte */
    CHECK(!wmr_psvr2_input_crc_ok(f, sizeof(f)));
    seal_input_crc(f);
    CHECK(wmr_psvr2_input_crc_ok(f, sizeof(f)));

    f[75] ^= 0x01u;                      /* stored CRC byte */
    CHECK(!wmr_psvr2_input_crc_ok(f, sizeof(f)));
    seal_input_crc(f);

    f[0] = 0xA2;                         /* wrong handshake header */
    CHECK(!wmr_psvr2_input_crc_ok(f, sizeof(f)));
    f[0] = WMR_PSVR2_HID_HEADER;
    f[1] = 0x01;                         /* wrong report ID */
    CHECK(!wmr_psvr2_input_crc_ok(f, sizeof(f)));
}

static void test_feature_crc(void){
    printf("PSVR2 Feature 0x05 report CRC check\n");
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    build_calibration_data(data);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_feature_crc_ok(report, sizeof(report)));
    CHECK(!wmr_psvr2_feature_crc_ok(NULL, sizeof(report)));
    CHECK(!wmr_psvr2_feature_crc_ok(report, (uint16_t) (sizeof(report) - 1)));
    CHECK(!wmr_psvr2_feature_crc_ok(report, (uint16_t) (sizeof(report) + 1)));
    report[20] ^= 0x01u;
    CHECK(!wmr_psvr2_feature_crc_ok(report, sizeof(report)));
    seal_feature_crc(report);
    CHECK(wmr_psvr2_feature_crc_ok(report, sizeof(report)));
    report[60] ^= 0x01u;
    CHECK(!wmr_psvr2_feature_crc_ok(report, sizeof(report)));
    seal_feature_crc(report);
    report[0] = 0x08;                    /* not the calibration feature ID */
    CHECK(!wmr_psvr2_feature_crc_ok(report, sizeof(report)));
}

static void test_parse_calibration(void){
    printf("Feature 0x05 calibration block parses with Monado's math\n");
    const float pi = 3.14159265358979323846f;
    const float g = 9.80665f;
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    wmr_psvr2_calibration_t cal;
    build_calibration_data(data);
    CHECK(wmr_psvr2_parse_calibration(data, &cal));
    CHECK(cal.valid);
    CHECK(cal.gyro_bias[0] == 10 && cal.gyro_bias[1] == -20 && cal.gyro_bias[2] == 30);
    CHECK(cal.accel_bias[0] == 100.0f && cal.accel_bias[1] == -96.0f &&
          cal.accel_bias[2] == 0.0f);
    CHECK(nearf(cal.gyro_scale[0], pi / 100.0f, 1e-6f));
    CHECK(nearf(cal.gyro_scale[1], pi / 500.0f, 1e-6f));
    CHECK(nearf(cal.gyro_scale[2], pi / 1000.0f, 1e-6f));
    CHECK(nearf(cal.accel_scale[0], g / 4096.0f, 1e-6f));
    CHECK(nearf(cal.accel_scale[1], g / 4096.0f, 1e-6f));
    CHECK(nearf(cal.accel_scale[2], g / 4096.0f, 1e-6f));

    /* Monado falls back to 3*pi rad/s when the reference rate is not positive. */
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF1, 0);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF2, 0);
    CHECK(wmr_psvr2_parse_calibration(data, &cal));
    CHECK(cal.valid);
    CHECK(nearf(cal.gyro_scale[0], (3.0f * pi) / 100.0f, 1e-6f));
    CHECK(nearf(cal.gyro_scale[1], (3.0f * pi) / 500.0f, 1e-6f));
    CHECK(nearf(cal.gyro_scale[2], (3.0f * pi) / 1000.0f, 1e-6f));

    /* Zero span / no 1 g reference is rejected instead of dividing by zero. */
    build_calibration_data(data);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Z, 30);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Z, 30);
    CHECK(!wmr_psvr2_parse_calibration(data, &cal));
    CHECK(!cal.valid);
    CHECK(cal.gyro_scale[2] == 0.0f);

    build_calibration_data(data);
    put16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_X, 4196);
    CHECK(!wmr_psvr2_parse_calibration(data, &cal));
    CHECK(!cal.valid);
    CHECK(cal.accel_scale[0] == 0.0f);

    CHECK(!wmr_psvr2_parse_calibration(NULL, &cal));
    CHECK(!wmr_psvr2_parse_calibration(data, NULL));
}

static void test_chunks(void){
    printf("Feature 0x05 chunks assemble per hand\n");
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t report[WMR_PSVR2_FEATURE_REPORT_SIZE];
    build_calibration_data(data);
    wmr_psvr2_calibration_reset(WMR_HAND_LEFT);
    wmr_psvr2_calibration_reset(WMR_HAND_RIGHT);
    CHECK(wmr_psvr2_get_calibration(2) == NULL);
    wmr_psvr2_calibration_reset(2);      /* out-of-range reset is a no-op */

    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_calibration_chunk(2, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, NULL, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, 63) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);

    /* Unknown part ID and bad CRC are invalid and leave no half stored. */
    build_feature(report, 0x02, data);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    report[20] ^= 0x01u;
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);

    /* Part 1 then part 2. */
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_STORED);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    report[60] ^= 0x01u;                 /* bad CRC keeps the stored first half */
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_INVALID);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_COMPLETE);
    const wmr_psvr2_calibration_t *left = wmr_psvr2_get_calibration(WMR_HAND_LEFT);
    CHECK(left && left->valid);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);

    /* Part 2 then part 1 is also accepted. */
    build_feature(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_RIGHT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_STORED);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_RIGHT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_COMPLETE);
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);

    /* Resetting one hand leaves the other intact. */
    wmr_psvr2_calibration_reset(WMR_HAND_LEFT);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    CHECK(wmr_psvr2_get_calibration(WMR_HAND_RIGHT)->valid);

    /* A complete but unusable block still completes, marked invalid. */
    build_calibration_data(data);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_X, 10);
    put16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_X, 10);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_1, data);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_STORED);
    build_feature(report, WMR_PSVR2_CAL_PART_ID_2, data + WMR_PSVR2_CAL_CHUNK_SIZE);
    CHECK(wmr_psvr2_calibration_chunk(WMR_HAND_LEFT, report, sizeof(report)) ==
          WMR_PSVR2_CAL_CHUNK_COMPLETE);
    CHECK(!wmr_psvr2_get_calibration(WMR_HAND_LEFT)->valid);
    wmr_psvr2_calibration_reset(WMR_HAND_LEFT);
    wmr_psvr2_calibration_reset(WMR_HAND_RIGHT);
}

static void test_ticks(void){
    printf("PSVR2 IMU tick unwrap and 100 ns conversion\n");
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 0) == 0);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 300) == 1000); /* 10/3 device ticks */
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 1000) == 3333);

    /* Per-hand state is independent. */
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 1000) == 3333);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_RIGHT, 300) == 1000);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 1000) == 3333);

    /* Moving across the 32-bit wrap is a small delta, not a 287.8 s jump. */
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    uint32_t before = wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 0xffffff00u);
    uint32_t after = wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 0x00000100u);
    CHECK(((after - before) & 0xffffffffu) == 1706u); /* 512 * 10/3 */

    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    CHECK(wmr_psvr2_ticks_to_100ns(WMR_HAND_LEFT, 1000) == 3333);
    CHECK(wmr_psvr2_ticks_to_100ns(2, 1000) == 0);
    wmr_psvr2_ticks_reset(2);
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
}

static void make_tick_frame(wmr_frame_t *frame, uint8_t hand, uint32_t sequence,
                            uint32_t ticks){
    uint8_t f[WMR_PSVR2_INPUT_FRAME_MAX];
    build_input(f);
    put32(f + WMR_PSVR2_INPUT_OFF_IMU_TICKS, ticks);
    seal_input_crc(f);
    memset(frame, 0, sizeof(*frame));
    frame->hand = hand;
    frame->sequence = sequence;
    frame->rx_time_us = 1000u * sequence;
    frame->length = sizeof(f);
    memcpy(frame->data, f, sizeof(f));
}

static void test_stamp_and_replay(void){
    printf("PSVR2 ticks are stamped once at receipt and decoding is replay-safe\n");
    wmr_frame_t frames[4];
    uint8_t record[WMR_DECODED_SIZE];
    wmr_decoded_t d;
    static const uint32_t raw_ticks[3] = { 1000, 1300, 1600 };
    static const uint32_t expected_ticks[3] = { 3333, 4333, 5333 };

    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
    for (unsigned i = 0; i < 3; i++){
        make_tick_frame(&frames[i], WMR_HAND_LEFT, 10 + i, raw_ticks[i]);
        CHECK(wmr_psvr2_stamp_frame_ticks(&frames[i]));
        CHECK(frames[i].device_ticks_valid);
        CHECK(frames[i].device_ticks == expected_ticks[i]);
    }

    /* Decoding several frames of one hand, then decoding the same queued
     * frames again (what the pump does after a failed notify), keeps the same
     * device_ticks and does not move the unwrap state. */
    for (unsigned pass = 0; pass < 2; pass++){
        for (unsigned i = 0; i < 3; i++){
            CHECK(wmr_decoded_from_frame(&frames[i], record));
            CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
            CHECK(d.device_ticks == expected_ticks[i]);
        }
    }
    make_tick_frame(&frames[3], WMR_HAND_LEFT, 13, 1900);
    CHECK(wmr_psvr2_stamp_frame_ticks(&frames[3]));
    CHECK(wmr_decoded_from_frame(&frames[3], record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK(d.device_ticks == 6333);            /* 1900 * 10/3, unaffected by replays */

    /* Bad CRC, invalid hand and NULL are not stamped and do not advance ticks. */
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    make_tick_frame(&frames[0], WMR_HAND_LEFT, 20, 0xffffffffu);
    frames[0].data[20] ^= 0x01u;
    CHECK(!wmr_psvr2_stamp_frame_ticks(&frames[0]));
    CHECK(!frames[0].device_ticks_valid);
    make_tick_frame(&frames[0], 2, 21, 300);
    CHECK(!wmr_psvr2_stamp_frame_ticks(&frames[0]));
    CHECK(!wmr_psvr2_stamp_frame_ticks(NULL));
    make_tick_frame(&frames[1], WMR_HAND_LEFT, 22, 300);
    CHECK(wmr_psvr2_stamp_frame_ticks(&frames[1]));
    CHECK(wmr_decoded_from_frame(&frames[1], record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK(d.device_ticks == 1000);

    /* The decoder refuses a valid PSVR2 frame that was never stamped. */
    make_tick_frame(&frames[2], WMR_HAND_LEFT, 23, 400);
    CHECK(!frames[2].device_ticks_valid);
    CHECK(!wmr_decoded_from_frame(&frames[2], record));
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
}

static void test_calibrated_decode(void){
    printf("PSVR2 decode applies valid calibration and rejects bad CRC\n");
    const float pi = 3.14159265358979323846f;
    const float g = 9.80665f;
    uint8_t f[WMR_PSVR2_INPUT_FRAME_MAX];
    build_input(f);
    wmr_frame_t frame;
    memset(&frame, 0, sizeof(frame));
    frame.hand = WMR_HAND_LEFT;
    frame.sequence = 55;
    frame.rx_time_us = 123456;
    frame.length = sizeof(f);
    memcpy(frame.data, f, sizeof(f));
    uint8_t record[WMR_DECODED_SIZE];
    wmr_decoded_t d;

    wmr_psvr2_calibration_reset(WMR_HAND_LEFT);
    wmr_psvr2_calibration_reset(WMR_HAND_RIGHT);
    wmr_psvr2_ticks_reset(WMR_HAND_LEFT);
    wmr_psvr2_ticks_reset(WMR_HAND_RIGHT);
    CHECK(WMR_PSVR2_WAKE_FEATURE_ID == WMR_PSVR2_CAL_FEATURE_ID);
    CHECK(wmr_psvr2_stamp_frame_ticks(&frame));

    /* No calibration: documented default scales, CALIBRATED clear. */
    CHECK(wmr_decoded_from_frame(&frame, record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK(d.flags == 0);
    CHECK(nearf(d.gyro[0], 210.0f * pi / 1024.0f, 1e-5f));
    CHECK(nearf(d.accel[0], 4196.0f * g / 4096.0f, 1e-4f));

    /* Valid calibration on LEFT: (raw - bias) * scale, CALIBRATED set. */
    load_calibration(WMR_HAND_LEFT);
    CHECK(wmr_decoded_from_frame(&frame, record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK((d.flags & WMR_DECODED_FLAG_CALIBRATED) != 0);
    CHECK(nearf(d.gyro[0], 2.0f * pi, 1e-5f));          /* (210 - 10) * pi/100 */
    CHECK(nearf(d.gyro[1], pi, 1e-5f));                /* (480 + 20) * pi/500 */
    CHECK(nearf(d.gyro[2], pi, 1e-5f));                /* (1030 - 30) * pi/1000 */
    CHECK(nearf(d.accel[0], g, 1e-4f));                /* (4196 - 100) * g/4096 */
    CHECK(nearf(d.accel[1], -4000.0f * g / 4096.0f, 1e-4f));
    CHECK(nearf(d.accel[2], 0.5f * g, 1e-4f));         /* 2048 * g/4096 */
    CHECK(d.stick[0] == 16384 && d.stick[1] == 16384);
    CHECK(d.trigger == 200 && d.battery == 0x65 && d.temperature_raw == 42);
    CHECK(d.device_ticks == 3333);
    CHECK(d.buttons == (WMR_BTN_HOME | WMR_BTN_MENU | WMR_BTN_SQUEEZE |
                        WMR_BTN_THUMBSTICK_CLICK));

    /* RIGHT has no calibration: per-hand state stays isolated. */
    frame.hand = WMR_HAND_RIGHT;
    f[10] = 0x20;
    f[11] = 0x1A;
    seal_input_crc(f);
    memcpy(frame.data, f, sizeof(f));
    CHECK(wmr_psvr2_stamp_frame_ticks(&frame));
    CHECK(wmr_decoded_from_frame(&frame, record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK(d.flags == 0);
    CHECK(nearf(d.gyro[0], 210.0f * pi / 1024.0f, 1e-5f));

    /* Corrupt CRC is rejected even when calibration is present. */
    frame.hand = WMR_HAND_LEFT;
    memcpy(frame.data, f, sizeof(f));
    seal_input_crc(frame.data);
    frame.data[20] ^= 0x01u;
    CHECK(!wmr_psvr2_stamp_frame_ticks(&frame));
    CHECK(!wmr_decoded_from_frame(&frame, record));
    uint8_t direct[WMR_DECODED_SIZE];
    CHECK(!wmr_decoded_from_psvr2_frame(&frame, direct));

    /* Reset returns LEFT to the default scales. */
    wmr_psvr2_calibration_reset(WMR_HAND_LEFT);
    build_input(f);
    memcpy(frame.data, f, sizeof(f));
    CHECK(wmr_psvr2_stamp_frame_ticks(&frame));
    CHECK(wmr_decoded_from_frame(&frame, record));
    CHECK(wmr_decoded_unpack(record, sizeof(record), &d));
    CHECK(d.flags == 0);
    CHECK(nearf(d.gyro[0], 210.0f * pi / 1024.0f, 1e-5f));
}

int main(void){
    test_crc32();
    test_input_crc();
    test_feature_crc();
    test_parse_calibration();
    test_chunks();
    test_ticks();
    test_stamp_and_replay();
    test_calibrated_decode();
    printf("\n%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
