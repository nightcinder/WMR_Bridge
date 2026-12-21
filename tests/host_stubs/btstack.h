/*
 * Host-test stand-in for the small part of BTstack's public API that the
 * BTstack-side firmware modules use. The packet layout matches BTstack's:
 * an event buffer is [0] event code, [1] parameter length, [2..] parameters.
 * Accessors are inline so a test can build an event with plain bytes.
 */

#ifndef HOST_STUBS_BTSTACK_H
#define HOST_STUBS_BTSTACK_H

#include <stdint.h>
#include <stdbool.h>
#include <stdarg.h>
#include <string.h>
#include "btstack_run_loop.h"

typedef uint16_t hci_con_handle_t;
typedef uint8_t  bd_addr_t[6];

typedef struct {
    uint16_t opcode;
} hci_cmd_t;

/* ---- constants ---------------------------------------------------------- */

#define BTSTACK_EVENT_STATE                 0x30

#define HCI_STATE_OFF                       0
#define HCI_STATE_INITIALIZING              1
#define HCI_STATE_WORKING                   2
#define HCI_STATE_FALLING_ASLEEP            3
#define HCI_STATE_SLEEPING                  4
#define HCI_STATE_HALTING                   5
#define HCI_STATE_HALTED                    6

#define HCI_EVENT_CONNECTION_COMPLETE       0x03
#define HCI_EVENT_CONNECTION_REQUEST        0x04
#define HCI_EVENT_DISCONNECTION_COMPLETE    0x05
#define HCI_EVENT_AUTHENTICATION_COMPLETE   0x06
#define HCI_EVENT_REMOTE_NAME_REQUEST_COMPLETE 0x07
#define HCI_EVENT_ENCRYPTION_CHANGE         0x08
#define HCI_EVENT_COMMAND_COMPLETE          0x0e
#define HCI_EVENT_ROLE_CHANGE               0x12
#define HCI_EVENT_MODE_CHANGE               0x14
#define HCI_EVENT_PIN_CODE_REQUEST          0x16
#define HCI_EVENT_SIMPLE_PAIRING_COMPLETE   0x36
#define HCI_EVENT_USER_CONFIRMATION_REQUEST 0x33
#define HCI_EVENT_HID_META                  0x6e

#define GAP_EVENT_INQUIRY_RESULT            0xb1
#define GAP_EVENT_INQUIRY_COMPLETE          0xb2

#define HCI_LINK_TYPE_ACL                   0x01

#define HCI_CON_HANDLE_INVALID              0xffffu

typedef enum {
    HCI_ROLE_MASTER = 0,
    HCI_ROLE_SLAVE  = 1,
    HCI_ROLE_INVALID = 0xff
} hci_role_t;

typedef uint8_t hci_link_type_t;

#define HCI_COMMAND_DATA_PACKET             0x01
#define HCI_ACL_DATA_PACKET                 0x02
#define HCI_EVENT_PACKET                    0x04

#define ERROR_CODE_SUCCESS                  0x00
#define ERROR_CODE_CONNECTION_LIMIT_EXCEEDED 0x09
#define ERROR_CODE_COMMAND_DISALLOWED       0x0c

#define HID_PROTOCOL_MODE_REPORT            0x01
#define HID_REPORT_TYPE_FEATURE             0x03

#define HID_HANDSHAKE_PARAM_TYPE_SUCCESSFUL             0x00
#define HID_HANDSHAKE_PARAM_TYPE_NOT_READY              0x01
#define HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_REPORT_ID  0x02
#define HID_HANDSHAKE_PARAM_TYPE_ERR_UNSUPPORTED_REQUEST 0x03
#define HID_HANDSHAKE_PARAM_TYPE_ERR_INVALID_PARAMETER  0x04
#define HID_HANDSHAKE_PARAM_TYPE_ERR_UNKNOWN            0x0e
#define HID_HANDSHAKE_PARAM_TYPE_ERR_FATAL              0x0f
#define HID_HANDSHAKE_PARAM_TYPE_ERR_DISCONNECT         0x10

#define HID_SUBEVENT_INCOMING_CONNECTION    0x01
#define HID_SUBEVENT_CONNECTION_OPENED      0x02
#define HID_SUBEVENT_CONNECTION_CLOSED      0x03
#define HID_SUBEVENT_GET_REPORT_RESPONSE    0x04
#define HID_SUBEVENT_SET_PROTOCOL_RESPONSE  0x05
#define HID_SUBEVENT_DESCRIPTOR_AVAILABLE   0x06
#define HID_SUBEVENT_REPORT                 0x07

#define LM_LINK_POLICY_DISABLE_ALL_LM_MODES 0x0000u
#define LM_LINK_POLICY_ENABLE_ROLE_SWITCH   0x0001u
#define LM_LINK_POLICY_ENABLE_SNIFF_MODE    0x0004u

#define HCI_OPCODE_HCI_WRITE_LINK_SUPERVISION_TIMEOUT 0x0c37u
#define HCI_OPCODE_HCI_READ_LINK_POLICY_SETTINGS      0x080cu
#define HCI_OPCODE_HCI_WRITE_LINK_POLICY_SETTINGS     0x080du

typedef uint8_t link_key_t[16];
typedef uint8_t link_key_type_t;
typedef void (*btstack_packet_handler_t)(uint8_t packet_type, uint16_t channel,
                                         uint8_t *packet, uint16_t size);

#define HCI_DUMP_LOG_LEVEL_DEBUG            0
#define HCI_DUMP_LOG_LEVEL_INFO             1
#define HCI_DUMP_LOG_LEVEL_ERROR            2
#define HCI_DUMP_LOG_LEVEL_OFF              3

/* ---- commands ----------------------------------------------------------- */

extern const hci_cmd_t hci_read_rssi;
extern const hci_cmd_t hci_read_failed_contact_counter;
extern const hci_cmd_t hci_read_link_quality;
extern const hci_cmd_t hci_le_read_buffer_size;
extern const hci_cmd_t hci_le_read_buffer_size_v2;
extern const hci_cmd_t hci_set_connection_encryption;
extern const hci_cmd_t hci_write_link_supervision_timeout;
extern const hci_cmd_t hci_read_link_policy_settings;
extern const hci_cmd_t hci_write_link_policy_settings;

bool     hci_can_send_command_packet_now(void);
uint8_t  hci_send_cmd(const hci_cmd_t *cmd, ...);

/* ---- HID host ----------------------------------------------------------- */

void    hid_host_init(uint8_t *hid_descriptor_storage, uint16_t hid_descriptor_storage_len);
void    hid_host_register_packet_handler(btstack_packet_handler_t callback);
uint8_t hid_host_connect(bd_addr_t remote_addr, uint8_t protocol_mode, uint16_t *hid_cid);
void    hid_host_disconnect(uint16_t hid_cid);
void    hid_host_accept_connection(uint16_t hid_cid, uint8_t protocol_mode);
void    hid_host_decline_connection(uint16_t hid_cid);
uint8_t hid_host_send_get_report(uint16_t hid_cid, uint8_t report_type, uint8_t report_id);
uint8_t hid_host_send_report(hci_con_handle_t hid_cid, uint8_t report_id,
                             const uint8_t *report, uint16_t report_len);

/* ---- GAP / LE device DB ------------------------------------------------- */

typedef int (*gap_classic_connection_filter_t)(bd_addr_t address, hci_link_type_t link_type);

void     gap_delete_all_link_keys(void);
uint8_t  gap_disconnect(hci_con_handle_t handle);
bool     gap_get_link_key_for_bd_addr(bd_addr_t addr, link_key_t link_key, link_key_type_t *type);
bool     gap_drop_link_key_for_bd_addr(bd_addr_t addr);
hci_role_t gap_get_role(hci_con_handle_t handle);
uint8_t  gap_request_role(bd_addr_t addr, hci_role_t role);
void     gap_set_link_supervision_timeout(uint16_t timeout);
int      gap_inquiry_start(uint8_t duration_in_1280ms_units);
void     gap_inquiry_stop(void);
uint8_t  gap_remote_name_request(const bd_addr_t addr, uint8_t page_scan_repetition_mode, uint16_t clock_offset);
uint8_t  gap_pin_code_negative(bd_addr_t addr);
uint8_t  gap_ssp_confirmation_response(bd_addr_t addr);
void     gap_register_classic_connection_filter(gap_classic_connection_filter_t filter);
int      le_device_db_count(void);
int      le_device_db_max_count(void);
void     le_device_db_remove(int index);

/* ---- stdin -------------------------------------------------------------- */

void btstack_stdin_setup(void (*stdin_handler)(char c));

/* ---- HCI dump ----------------------------------------------------------- */

typedef struct {
    void (*reset)(void);
    void (*packet)(uint8_t packet_type, uint8_t in, uint8_t *packet, uint16_t len);
    void (*log_message)(int log_level, const char *format, va_list argptr);
} hci_dump_t;

void hci_dump_init(const hci_dump_t *dump);
void hci_dump_enable_packet_log(bool enabled);
void hci_dump_enable_log_level(int log_level, bool enabled);

/* ---- event accessors ---------------------------------------------------- */

static inline uint8_t hci_event_packet_get_type(const uint8_t *packet){
    return packet[0];
}

static inline uint8_t btstack_event_state_get_state(const uint8_t *packet){
    return packet[2];
}

static inline uint8_t hci_event_connection_complete_get_status(const uint8_t *packet){
    return packet[2];
}

static inline hci_con_handle_t hci_event_connection_complete_get_connection_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[3] | (packet[4] << 8));
}

static inline void hci_event_connection_complete_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[5], 6);
}

static inline uint8_t hci_event_connection_complete_get_link_type(const uint8_t *packet){
    return packet[11];
}

static inline void hci_event_connection_request_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[2], 6);
}

static inline uint8_t hci_event_connection_request_get_link_type(const uint8_t *packet){
    return packet[11];
}

static inline uint8_t hci_event_disconnection_complete_get_status(const uint8_t *packet){
    return packet[2];
}

static inline hci_con_handle_t hci_event_disconnection_complete_get_connection_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hci_event_disconnection_complete_get_reason(const uint8_t *packet){
    return packet[5];
}

static inline uint8_t hci_event_authentication_complete_get_status(const uint8_t *packet){
    return packet[2];
}

static inline hci_con_handle_t hci_event_authentication_complete_get_connection_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hci_event_encryption_change_get_status(const uint8_t *packet){
    return packet[2];
}

static inline hci_con_handle_t hci_event_encryption_change_get_connection_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hci_event_encryption_change_get_encryption_enabled(const uint8_t *packet){
    return packet[5];
}

static inline uint8_t hci_event_role_change_get_status(const uint8_t *packet){
    return packet[2];
}

static inline void hci_event_role_change_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[3], 6);
}

static inline uint8_t hci_event_role_change_get_role(const uint8_t *packet){
    return packet[9];
}

static inline uint8_t hci_event_simple_pairing_complete_get_status(const uint8_t *packet){
    return packet[2];
}

static inline void hci_event_simple_pairing_complete_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[3], 6);
}

static inline void hci_event_pin_code_request_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[2], 6);
}

static inline void hci_event_user_confirmation_request_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[2], 6);
}

static inline uint8_t hci_event_remote_name_request_complete_get_status(const uint8_t *packet){
    return packet[2];
}

static inline void hci_event_remote_name_request_complete_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[3], 6);
}

static inline const char *hci_event_remote_name_request_complete_get_remote_name(const uint8_t *packet){
    return (const char *) &packet[9];
}

static inline void gap_event_inquiry_result_get_bd_addr(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[2], 6);
}

static inline uint8_t gap_event_inquiry_result_get_page_scan_repetition_mode(const uint8_t *packet){
    return packet[8];
}

static inline uint16_t gap_event_inquiry_result_get_clock_offset(const uint8_t *packet){
    return (uint16_t) (packet[9] | (packet[10] << 8));
}

static inline uint8_t gap_event_inquiry_result_get_name_available(const uint8_t *packet){
    return packet[11];
}

static inline uint8_t gap_event_inquiry_result_get_name_len(const uint8_t *packet){
    return packet[12];
}

static inline const uint8_t *gap_event_inquiry_result_get_name(const uint8_t *packet){
    return &packet[13];
}

static inline uint8_t hci_event_hid_meta_get_subevent_code(const uint8_t *packet){
    return packet[2];
}

static inline uint16_t hid_subevent_incoming_connection_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hid_subevent_incoming_connection_get_status(const uint8_t *packet){
    return packet[5];
}

static inline hci_con_handle_t hid_subevent_incoming_connection_get_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[6] | (packet[7] << 8));
}

static inline void hid_subevent_incoming_connection_get_address(const uint8_t *packet, bd_addr_t address){
    memcpy(address, &packet[8], 6);
}

static inline uint16_t hid_subevent_connection_opened_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hid_subevent_connection_opened_get_status(const uint8_t *packet){
    return packet[5];
}

static inline uint16_t hid_subevent_connection_closed_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint16_t hid_subevent_descriptor_available_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hid_subevent_descriptor_available_get_status(const uint8_t *packet){
    return packet[5];
}

static inline uint16_t hid_subevent_get_report_response_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hid_subevent_get_report_response_get_handshake_status(const uint8_t *packet){
    return packet[5];
}

static inline uint16_t hid_subevent_get_report_response_get_report_len(const uint8_t *packet){
    return (uint16_t) (packet[6] | (packet[7] << 8));
}

static inline const uint8_t *hid_subevent_get_report_response_get_report(const uint8_t *packet){
    return &packet[8];
}

static inline uint16_t hid_subevent_report_get_hid_cid(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline uint16_t hid_subevent_report_get_report_len(const uint8_t *packet){
    return (uint16_t) (packet[5] | (packet[6] << 8));
}

static inline const uint8_t *hid_subevent_report_get_report(const uint8_t *packet){
    return &packet[7];
}

static inline uint8_t hid_subevent_set_protocol_response_get_handshake_status(const uint8_t *packet){
    return packet[3];
}

static inline uint16_t little_endian_read_16(const uint8_t *buffer, int position){
    return (uint16_t) (buffer[position] | (buffer[position + 1] << 8));
}

static inline uint8_t hci_event_mode_change_get_status(const uint8_t *packet){
    return packet[2];
}

static inline hci_con_handle_t hci_event_mode_change_get_handle(const uint8_t *packet){
    return (hci_con_handle_t) (packet[3] | (packet[4] << 8));
}

static inline uint8_t hci_event_mode_change_get_mode(const uint8_t *packet){
    return packet[5];
}

static inline uint16_t hci_event_mode_change_get_interval(const uint8_t *packet){
    return (uint16_t) (packet[6] | (packet[7] << 8));
}

static inline uint16_t hci_event_command_complete_get_command_opcode(const uint8_t *packet){
    return (uint16_t) (packet[3] | (packet[4] << 8));
}

static inline const uint8_t *hci_event_command_complete_get_return_parameters(const uint8_t *packet){
    return &packet[5];
}

static inline const char *bd_addr_to_str(const bd_addr_t address){
    static char text[18];
    static const char hex[] = "0123456789ABCDEF";
    for (unsigned i = 0; i < 6; i++){
        text[i * 3]     = hex[address[i] >> 4];
        text[i * 3 + 1] = hex[address[i] & 0x0f];
        text[i * 3 + 2] = i == 5 ? '\0' : ':';
    }
    return text;
}

#endif /* HOST_STUBS_BTSTACK_H */
