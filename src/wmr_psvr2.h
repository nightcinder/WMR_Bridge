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
 * wmr_psvr2.h - frame predicates, CRC and Feature 0x05 calibration for Sony PSVR2
 * Sense controllers.
 *
 * Pure C, no BTstack dependency, host-tested. Protocol facts (report layout, CRC,
 * feature report and calibration offsets) and the calibration formulas come from
 * Monado's pssense driver:
 *   src/xrt/drivers/pssense/pssense_protocol.h
 *   src/xrt/drivers/pssense/pssense_driver.c
 * The default (uncalibrated) gyro and accel scales are this firmware's documented
 * fallback, not constants defined by those Monado files. See WMR_Bridge
 * docs/PSVR2.md. Nothing here has run on a PSVR2 controller.
 *
 * The model is identified during discovery (wmr_discovery.h); this module answers
 * "is this frame PSVR2 input?", checks its CRC, collects and parses the two
 * Feature 0x05 calibration reports, unwraps the IMU tick counter and holds the
 * per-hand state for the PSVR2 decoder in wmr_decoded.c.
 */

#ifndef WMR_PSVR2_H
#define WMR_PSVR2_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include "wmr_codec.h"
#include "wmr_protocol.h"

/* True if `frame` is a PSVR2 input report as delivered by the HID host: A1 header,
 * report ID 0x31, 77 payload bytes (79 total, WMR_PSVR2_INPUT_FRAME_MAX). The length is
 * accepted up to WMR_CFG_MAX_FRAME so a firmware can be built before the exact report
 * length is confirmed on hardware; an exact-length check would be wrong here. */
static inline bool wmr_psvr2_is_input_report(const uint8_t *frame, uint16_t length){
    return frame != NULL && length >= 3 && length <= WMR_CFG_MAX_FRAME &&
           frame[0] == WMR_PSVR2_HID_HEADER && frame[1] == WMR_PSVR2_INPUT_REPORT_ID;
}

/* ---- CRC-32 ------------------------------------------------------------- */

/* Reflected IEEE 802.3 polynomial, as Monado's CRC_POLYNOMIAL (pssense_driver.c).
 * wmr_psvr2_crc32() has the same start/final XOR (0xFFFFFFFF) as Monado's
 * crc32_le() and can be chained the same way. */
#define WMR_PSVR2_CRC32_POLYNOMIAL   0xEDB88320u

/* Input report CRC (pssense_protocol.h: INPUT_REPORT_CRC32_SEED 0xA1,
 * INPUT_REPORT_BLUETOOTH_LENGTH 78; pssense_driver.c pssense_handle_read). Monado
 * seeds the CRC with 0xA1, feeds the 74 report bytes before the trailing
 * little-endian CRC (report ID 0x31 through padding[7]) and compares the result
 * with the last 4 bytes. In the bridge's captured 79-byte frame that is the 0xA1
 * header plus those 74 bytes = frame[0..75); the stored CRC is frame[75..79). */
#define WMR_PSVR2_INPUT_CRC_SEED     0xA1
#define WMR_PSVR2_INPUT_CRC_OFFSET   75
#define WMR_PSVR2_INPUT_CRC_BODY     (WMR_PSVR2_INPUT_CRC_OFFSET - 1)   /* 74 report bytes */

/* 32-bit LE IMU tick counter in the captured 79-byte frame (offset 30 = one
 * byte past Monado's pssense_input_report layout because frame[0] is the A1
 * HID header; pssense_protocol.h pssense_input_report_common). */
#define WMR_PSVR2_INPUT_OFF_IMU_TICKS 30

/* Feature report CRC (pssense_protocol.h: FEATURE_REPORT_CRC32_SEED 0xA3,
 * FEATURE_REPORT_LENGTH 64; pssense_driver.c pssense_get_calibration_data). Monado
 * seeds with 0xA3, feeds the 60 bytes before the trailing little-endian CRC
 * (report_id, part_id, data[58]) and compares with bytes 60..63. */
#define WMR_PSVR2_FEATURE_CRC_SEED   0xA3
#define WMR_PSVR2_FEATURE_CRC_OFFSET 60

/* Monado's crc32_le(crc, data, len): the caller starts at 0, the function XORs the
 * running value with 0xFFFFFFFF before and after the bytes. */
uint32_t wmr_psvr2_crc32(uint32_t crc, const uint8_t *data, size_t len);

/* True when `frame` is an exact 79-byte A1 31 frame and its trailing CRC matches.
 * Other lengths (including the partially confirmed frames the input predicate
 * accepts) and wrong headers return false. */
bool wmr_psvr2_input_crc_ok(const uint8_t *frame, uint16_t length);

/* ---- Feature 0x05 calibration ------------------------------------------- */

/* Feature report 0x05 as read by Monado (pssense_protocol.h:
 * CALIBRATION_DATA_FEATURE_REPORT_ID 0x05, FEATURE_REPORT_LENGTH 64,
 * CALIBRATION_DATA_LENGTH 116, CALIBRATION_DATA_PART_ID_1 0,
 * CALIBRATION_DATA_PART_ID_2 0x81, struct pssense_feature_report). One 64-byte
 * report carries report_id, part_id, 58 data bytes and a trailing CRC. Two reads
 * (part IDs 0 and 0x81) carry the 116-byte calibration block. In the bridge's
 * BTstack GET_REPORT response the report buffer starts at report_id (the HID
 * handshake header is already stripped by BTstack's hid_host). */
#define WMR_PSVR2_CAL_FEATURE_ID     0x05
#define WMR_PSVR2_FEATURE_REPORT_SIZE 64
#define WMR_PSVR2_CAL_PART_ID_1      0x00
#define WMR_PSVR2_CAL_PART_ID_2      0x81
#define WMR_PSVR2_CAL_CHUNK_SIZE     58
#define WMR_PSVR2_CAL_DATA_SIZE      116

/* Offsets into the assembled 116-byte struct pssense_calibration_data
 * (pssense_protocol.h). All fields are little-endian signed 16-bit. */
#define WMR_PSVR2_CAL_OFF_ACCEL_PLUS_X   0x00
#define WMR_PSVR2_CAL_OFF_ACCEL_MINUS_X  0x06
#define WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Y   0x0E
#define WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Y  0x14
#define WMR_PSVR2_CAL_OFF_ACCEL_PLUS_Z   0x1C
#define WMR_PSVR2_CAL_OFF_ACCEL_MINUS_Z  0x22
#define WMR_PSVR2_CAL_OFF_GYRO_BIAS_X    0x24
#define WMR_PSVR2_CAL_OFF_GYRO_BIAS_Y    0x26
#define WMR_PSVR2_CAL_OFF_GYRO_BIAS_Z    0x28
#define WMR_PSVR2_CAL_OFF_GYRO_PLUS_X    0x2A
#define WMR_PSVR2_CAL_OFF_GYRO_MINUS_X   0x30
#define WMR_PSVR2_CAL_OFF_GYRO_PLUS_Y    0x38
#define WMR_PSVR2_CAL_OFF_GYRO_MINUS_Y   0x3E
#define WMR_PSVR2_CAL_OFF_GYRO_PLUS_Z    0x46
#define WMR_PSVR2_CAL_OFF_GYRO_MINUS_Z   0x4C
#define WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF1 0x4E
#define WMR_PSVR2_CAL_OFF_GYRO_SPEED_REF2 0x50

typedef struct {
    bool     valid;           /* all scales usable; false falls back to default scales */
    int32_t  gyro_bias[3];    /* raw counts subtracted before scaling (Monado gyro_bias) */
    float    gyro_scale[3];   /* rad/s per raw count (Monado gyro_scale) */
    float    accel_bias[3];   /* raw counts subtracted before scaling (Monado accel_bias) */
    float    accel_scale[3];  /* m/s^2 per raw count (Monado accel_scale) */
} wmr_psvr2_calibration_t;

/* True when `report` is an exact 64-byte Feature 0x05 report and its CRC matches.
 * The part ID is not checked here. */
bool wmr_psvr2_feature_crc_ok(const uint8_t *report, uint16_t length);

/* Parse the assembled 116-byte calibration block as Monado's
 * parse_pssense_calibration() does (pssense_driver.c):
 *   - gyro reference rate = (gyro_speed_ref1 + gyro_speed_ref2) / 2 degrees/s
 *     converted to rad/s; if not positive, Monado falls back to 3*pi rad/s.
 *   - gyro span per axis = (|plus - bias| + |minus - bias|) / 2;
 *     gyro_scale = reference rate / span.
 *   - accel_bias = (plus + minus) / 2; accel_scale = gravity / (1 g * span)
 *     expressed as Monado does: (1 / (plus - bias)) * 9.80665.
 * The bridge-side validity guard rejects a zero or non-finite gyro span or accel
 * span instead of producing an infinite or NaN scale; the decoder then uses the
 * documented default scales and leaves CALIBRATED clear. It does not reject
 * every malformed endpoint: for example, zeroed gyro plus/minus references with
 * a non-zero gyro bias give a non-zero span and pass. */
bool wmr_psvr2_parse_calibration(const uint8_t data[WMR_PSVR2_CAL_DATA_SIZE],
                                 wmr_psvr2_calibration_t *out);

typedef enum {
    WMR_PSVR2_CAL_CHUNK_INVALID = 0,  /* wrong size, report ID, CRC or part ID */
    WMR_PSVR2_CAL_CHUNK_STORED,       /* valid half stored; the other part is needed */
    WMR_PSVR2_CAL_CHUNK_COMPLETE,     /* second half stored; calibration parsed and set */
} wmr_psvr2_cal_chunk_result_t;

/* Feed one Feature 0x05 response for `hand`. Both part IDs (0 and 0x81) may arrive
 * in either order; each is stored in its half of the 116-byte block (Monado copies
 * part 1 at offset 0 and part 2 at offset 58). When both halves are present the
 * block is parsed and becomes the hand's calibration. */
wmr_psvr2_cal_chunk_result_t wmr_psvr2_calibration_chunk(unsigned hand,
                                                          const uint8_t *report,
                                                          uint16_t length);

/* Clear the half-collected block and the parsed calibration for `hand`. Call when a
 * connection starts or ends so a new controller never decodes with old calibration. */
void wmr_psvr2_calibration_reset(unsigned hand);

/* Convert the report's 32-bit IMU tick counter to `device_ticks` (100 ns units)
 * for `hand`, unwrapping the raw counter per controller. Monado's
 * IMU_TICKS_TO_NS(ticks) is (ticks * 1000) / 3 ns, so one IMU tick is 10/3
 * device ticks. The raw 32-bit counter wraps; keeping only the last raw value
 * would turn a wrap into a jump of about 287.8 s. Returns 0 for an invalid hand.
 * This advances per-hand unwrap state, so call it once when a frame arrives via
 * wmr_psvr2_stamp_frame_ticks(); decoding must use the stamped value. */
uint32_t wmr_psvr2_ticks_to_100ns(unsigned hand, uint32_t ticks);

/* Stamp a valid, exact 79-byte PSVR2 0x31 frame with its per-hand unwrapped
 * `device_ticks` (100 ns units) at receipt. The IMU tick field is at frame offset
 * 30 (u32 LE; one byte past Monado's pssense_input_report offsets because
 * frame[0] is the HID 0xA1 header; pssense_protocol.h pssense_input_report_common).
 * Returns false without changing tick state for a non-PSVR2, malformed or
 * CRC-mismatched frame (and for an invalid hand or NULL frame). Call once
 * before queueing; decoding is then stateless and replay-safe. */
bool wmr_psvr2_stamp_frame_ticks(wmr_frame_t *frame);

/* Reset the per-hand tick unwrap state. Call on connection open/close beside
 * wmr_psvr2_calibration_reset(). */
void wmr_psvr2_ticks_reset(unsigned hand);

/* Calibration for `hand`, or NULL when hand >= WMR_NUM_CONTROLLERS. Check `valid`
 * before applying it. */
const wmr_psvr2_calibration_t *wmr_psvr2_get_calibration(unsigned hand);

#endif /* WMR_PSVR2_H */
