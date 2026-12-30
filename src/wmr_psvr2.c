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

#include "wmr_psvr2.h"

#include <math.h>
#include <string.h>

/* ---- CRC-32 ------------------------------------------------------------- */

uint32_t wmr_psvr2_crc32(uint32_t crc, const uint8_t *data, size_t len){
    crc ^= 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++){
        crc ^= (uint32_t) data[i];
        for (int bit = 0; bit < 8; bit++){
            if (crc & 1u) crc = (crc >> 1) ^ WMR_PSVR2_CRC32_POLYNOMIAL;
            else          crc >>= 1;
        }
    }
    return crc ^ 0xFFFFFFFFu;
}

static uint32_t psvr2_get_le32(const uint8_t *p){
    return (uint32_t) p[0] | ((uint32_t) p[1] << 8) |
           ((uint32_t) p[2] << 16) | ((uint32_t) p[3] << 24);
}

static int16_t psvr2_get_le16(const uint8_t *p){
    return (int16_t) (uint16_t) ((uint16_t) p[0] | ((uint16_t) p[1] << 8));
}

/* Monado's pssense_handle_read(): seed 0xA1, CRC over the 74 report bytes before
 * the trailing LE CRC. frame[0] is the HID handshake 0xA1, frame[1] is report ID
 * 0x31 (the first byte Monado feeds after the seed). */
bool wmr_psvr2_input_crc_ok(const uint8_t *frame, uint16_t length){
    if (frame == NULL || length != WMR_PSVR2_INPUT_FRAME_MAX) return false;
    if (frame[0] != WMR_PSVR2_HID_HEADER || frame[1] != WMR_PSVR2_INPUT_REPORT_ID) return false;
    uint8_t seed = WMR_PSVR2_INPUT_CRC_SEED;
    uint32_t crc = wmr_psvr2_crc32(0, &seed, 1);
    crc = wmr_psvr2_crc32(crc, frame + 1, WMR_PSVR2_INPUT_CRC_BODY);
    return crc == psvr2_get_le32(frame + WMR_PSVR2_INPUT_CRC_OFFSET);
}

/* Monado's pssense_get_calibration_data(): seed 0xA3, CRC over the 60 report bytes
 * before the trailing LE CRC. A response starts at report_id 0x05. */
bool wmr_psvr2_feature_crc_ok(const uint8_t *report, uint16_t length){
    if (report == NULL || length != WMR_PSVR2_FEATURE_REPORT_SIZE) return false;
    if (report[0] != WMR_PSVR2_CAL_FEATURE_ID) return false;
    uint8_t seed = WMR_PSVR2_FEATURE_CRC_SEED;
    uint32_t crc = wmr_psvr2_crc32(0, &seed, 1);
    crc = wmr_psvr2_crc32(crc, report, WMR_PSVR2_FEATURE_CRC_OFFSET);
    return crc == psvr2_get_le32(report + WMR_PSVR2_FEATURE_CRC_OFFSET);
}

/* ---- Feature 0x05 calibration ------------------------------------------- */

/* Monado's parse_pssense_calibration() (pssense_driver.c). Offsets, field names and
 * the 3*pi reference-rate fallback come from there; the finite/zero-span guards only
 * decide between calibrated decode and the documented default-scale fallback. */
bool wmr_psvr2_parse_calibration(const uint8_t data[WMR_PSVR2_CAL_DATA_SIZE],
                                 wmr_psvr2_calibration_t *out){
    if (data == NULL || out == NULL) return false;
    memset(out, 0, sizeof(*out));

    const float deg_to_rad = 3.14159265358979323846f / 180.0f;
    int32_t ref1 = (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF1);
    int32_t ref2 = (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF2);
    float rad_per_sec_ref = ((float) ref1 + (float) ref2) * 0.5f * deg_to_rad;
    if (!(rad_per_sec_ref > 0.0f)) rad_per_sec_ref = 3.14159265358979323846f * 3.0f;

    /* Gyro biases, plus/minus endpoints and reference rates. */
    int32_t gyro_bias[3]       = {
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_X),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Y),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_BIAS_Z),
    };
    int32_t gyro_plus[3]       = {
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_X),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Y),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_PLUS_Z),
    };
    int32_t gyro_minus[3]      = {
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_X),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Y),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_GYRO_MINUS_Z),
    };
    int32_t accel_plus[3]      = {
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_X),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Y),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Z),
    };
    int32_t accel_minus[3]     = {
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_X),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Y),
        (int32_t) psvr2_get_le16(data + WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Z),
    };

    bool ok = true;
    for (int axis = 0; axis < 3; axis++){
        out->gyro_bias[axis] = gyro_bias[axis];
        float span = (fabsf((float) gyro_plus[axis] - (float) gyro_bias[axis]) +
                      fabsf((float) gyro_minus[axis] - (float) gyro_bias[axis])) / 2.0f;
        if (span > 0.0f && isfinite(span)) {
            out->gyro_scale[axis] = rad_per_sec_ref / span;
        } else {
            out->gyro_scale[axis] = 0.0f;
            ok = false;
        }

        float bias = ((float) accel_plus[axis] + (float) accel_minus[axis]) / 2.0f;
        float one_g = (float) accel_plus[axis] - bias;
        out->accel_bias[axis] = bias;
        if (one_g != 0.0f && isfinite(one_g)) {
            out->accel_scale[axis] = (1.0f / one_g) * 9.80665f;
        } else {
            out->accel_scale[axis] = 0.0f;
            ok = false;
        }
    }

    out->valid = ok;
    return ok;
}

typedef struct {
    uint8_t data[WMR_PSVR2_CAL_DATA_SIZE];
    uint8_t parts;   /* bit 0 = part ID 0 stored, bit 1 = part ID 0x81 stored */
} psvr2_cal_assembly_t;

static psvr2_cal_assembly_t cal_assembly[WMR_NUM_CONTROLLERS];
static wmr_psvr2_calibration_t cal_parsed[WMR_NUM_CONTROLLERS];

/* Per-hand IMU tick unwrap. Monado pssense_driver.c accumulates the unsigned
 * 32-bit delta and converts ticks with IMU_TICKS_TO_NS(ticks) = ticks * 1000 / 3 ns;
 * device_ticks are 100 ns units, so the ratio is 10/3. These are advanced once
 * per received frame by wmr_psvr2_stamp_frame_ticks(), never by decoding, so a
 * queued frame re-decoded after a failed notify keeps its device_ticks. */
static uint32_t tick_last[WMR_NUM_CONTROLLERS];
static uint64_t tick_total[WMR_NUM_CONTROLLERS];

wmr_psvr2_cal_chunk_result_t wmr_psvr2_calibration_chunk(unsigned hand,
                                                          const uint8_t *report,
                                                          uint16_t length){
    if (hand >= WMR_NUM_CONTROLLERS) return WMR_PSVR2_CAL_CHUNK_INVALID;
    if (!wmr_psvr2_feature_crc_ok(report, length)) return WMR_PSVR2_CAL_CHUNK_INVALID;

    uint8_t part = report[1];
    size_t offset;
    uint8_t bit;
    if (part == WMR_PSVR2_CAL_PART_ID_1) {
        offset = 0;
        bit = 1u;
    } else if (part == WMR_PSVR2_CAL_PART_ID_2) {
        offset = WMR_PSVR2_CAL_CHUNK_SIZE;
        bit = 2u;
    } else {
        return WMR_PSVR2_CAL_CHUNK_INVALID;
    }

    memcpy(cal_assembly[hand].data + offset, report + 2, WMR_PSVR2_CAL_CHUNK_SIZE);
    cal_assembly[hand].parts |= bit;

    if (cal_assembly[hand].parts != 3u) return WMR_PSVR2_CAL_CHUNK_STORED;

    wmr_psvr2_calibration_t parsed;
    wmr_psvr2_parse_calibration(cal_assembly[hand].data, &parsed);
    cal_parsed[hand] = parsed;
    cal_assembly[hand].parts = 0;
    return WMR_PSVR2_CAL_CHUNK_COMPLETE;
}

void wmr_psvr2_calibration_reset(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    memset(&cal_assembly[hand], 0, sizeof(cal_assembly[hand]));
    memset(&cal_parsed[hand], 0, sizeof(cal_parsed[hand]));
}

uint32_t wmr_psvr2_ticks_to_100ns(unsigned hand, uint32_t ticks){
    if (hand >= WMR_NUM_CONTROLLERS) return 0;
    uint32_t delta = ticks - tick_last[hand];   /* unsigned wrap: 2^32 modulo */
    tick_last[hand] = ticks;
    tick_total[hand] += (uint64_t) delta;
    return (uint32_t) (((tick_total[hand] * UINT64_C(10)) / UINT64_C(3)) &
                       UINT64_C(0xFFFFFFFF));
}

bool wmr_psvr2_stamp_frame_ticks(wmr_frame_t *frame){
    if (!frame || frame->hand >= WMR_NUM_CONTROLLERS) return false;
    if (!wmr_psvr2_input_crc_ok(frame->data, frame->length)) return false;
    const uint8_t *f = frame->data;
    frame->device_ticks = wmr_psvr2_ticks_to_100ns(
        frame->hand, psvr2_get_le32(f + WMR_PSVR2_INPUT_OFF_IMU_TICKS));
    frame->device_ticks_valid = true;
    return true;
}

void wmr_psvr2_ticks_reset(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return;
    tick_last[hand] = 0;
    tick_total[hand] = 0;
}

const wmr_psvr2_calibration_t *wmr_psvr2_get_calibration(unsigned hand){
    if (hand >= WMR_NUM_CONTROLLERS) return NULL;
    return &cal_parsed[hand];
}
