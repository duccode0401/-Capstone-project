# SmartCharge MQTT payment contract

Protocol revision **SC-PAYMENT-1** uses the existing JSON envelope `protocol_version=2`. This document describes the wire contract for Django and ESP32. Firmware 2.1 under `firmware 1.0/` implements the public MQTT profile with the existing device provisioning flow.

## Transport and identity

Namespace `iot/charge_station/v1/payment/{routing_id}/{kind}`. Each station has one logical device ID such as `ESP32_001`, one unique routing ID (the MQTT alias or logical ID), one independently provisioned 32-byte secret and port 1. Device and Web verify topic, routing ID and logical ID against their configured binding. Secrets are 64 hexadecimal characters in Web configuration and decoded to raw bytes for HMAC. Use TLS with server certificate validation. In public mode, monitoring and payment use `broker.hivemq.com:8883`. The firmware sends its exact provisioned `SC_TEST_…` alias as the routing ID and the device code provisioned in NVS as the logical ID. On the public broker other clients can see payloads and interrupt delivery. The private HMAC key authenticates commands and device state. On a private broker, restrict the device's topics with ACLs.

Use QoS 1 and `retain=false` for all payment messages. Keep telemetry, heartbeat, logs and their ACK topics unchanged. The payment ACK is a signed application response. MQTT PUBACK records broker delivery only.

## Fields and direction

Every message has these fields in canonical order: `protocol_version`, `message_id`, `device`, `logical_device`. `message_id` follows the v2 format, with 16 lower-case hex digits and 8 lower-case hex digits separated by a hyphen for Web messages. Legacy 8+8 hexadecimal IDs are accepted for ESP32. IDs are unique per device across topics and directions. Routing ID uses 1–31 ASCII letters, digits, dots, underscores or hyphens. Web supports logical IDs `ESP_NNNN` and legacy `ESP32_NNN`. The unified public firmware preserves the provisioned logical ID and uses the provisioned public alias for routing.

| Kind | Direction | Additional fields in canonical order |
|---|---|---|
| `station` | Web → ESP32 | `assigned`, `expires_at` |
| `qr` | Web → ESP32 | `session_id`, `amount_vnd`, `payment_content`, `qr_payload`, `expires_at`, `seq` |
| `cancel` | Web → ESP32 | `session_id`, `expires_at`, `seq` |
| `start` | Web → ESP32 | `session_id`, `amount_vnd`, `port`, `expires_at`, `seq` |
| `state` | ESP32 → Web | `session_id`, `status`, `energy_wh`, `expires_at`, `seq` |
| `sync` | ESP32 → Web | Same fields as `state` |
| `ack` | Both directions | `acked_message_id`, `acked_type`, `status` |

All messages also carry `signature`. Reject unknown fields, duplicate keys and invalid types. `protocol_version`, `amount_vnd`, `port`, `expires_at` and `seq` are JSON integers, with decimal canonical representation and no leading zeros. Amount is 10000 and port is 1. In a station binding, `assigned` is the integer 0 or 1. The worker refreshes the signed binding every five seconds with a 20-second expiry. The ESP acknowledges a verified binding with a signed ACK and `acked_type=station`. For public payment the station ACK must append `firmware_version` to its signed fields in canonical order. Web requires a current positive assignment and its ACK before issuing QR. On expiry the firmware clears the binding and switches the relay off if charging. Sequence is in [1, 2^63−1]. Session ID is eight uppercase hex characters, globally unique in Web, allocated before payment and never reused. For READY only, send the empty string or omit `session_id`; omission signs as an empty field. Other statuses require the exact session ID.

`expires_at` is Unix UTC seconds. Verify against a trusted clock and reject expired messages, including 0. Web issues QR for up to 10 minutes and START for up to 90 seconds. ESP32 sets STATE and SYNC expiry to no more than 120 seconds in the future. ACK binds to the referenced command or state ID and carries neither a sequence nor an expiry. `energy_wh` is a JSON string in decimal Wh with exactly three fractional digits, e.g. `"0.000"`, and at most nine integer digits. Use unsigned fixed-point values with no leading zeros except for zero itself.

New orders use a memo such as `ESP000110000A7F3C921` in `payment_content` and VietQR 62/08. The station prefix, fixed VND amount and session code fit the 25-character limit. Amount is in tag 54. `qr_payload` is the same raw ASCII EMVCo/NAPAS string rendered by Web and firmware. Its tag 63 contains uppercase CRC-16/CCITT-FALSE (initial 0xffff, polynomial 0x1021) over the ASCII payload through `6304`.

## Canonical HMAC

Sign ASCII bytes consisting of `SC-PAYMENT-1`, the lower-case kind, the envelope field values in the order above, then the additional field values in table order. Separate lines with exactly one LF (0x0a), with no terminal LF, spaces added, field names, JSON escaping, or BOM. Strings are their exact ASCII values and cannot contain control characters. Sign with HMAC-SHA256 using the raw 32-byte key. Encode the digest as 64 lower-case hex characters. Compare using a constant-time comparison. The signed kind binds the signature to the topic.

## Delivery and state

- Maintain durable monotonic counters per routing ID and direction. Web shares one counter across QR, START and CANCEL. ESP32 shares one counter across STATE and SYNC. Persist the accepted counter and deduplication outcome across reboot. Validate sequence after checking whether the exact previously accepted ID is a retry. Reject conflicting payloads or stale sequences. Recover a lost counter through controlled reprovisioning.
- Retry a packet with its original ID, sequence, expiry and signed fields. A newly generated message for a distinct event uses a new ID and sequence. ACK identifies the exact packet via `acked_message_id` and `acked_type`, and its `status` is `SUCCESS` or `FAILED`. On repeated accepted packets return the same application result without repeating side effects. An untrusted or conflicting message can be dropped without ACK. An ACK must never trigger relay activation.
- STATE statuses are READY, QR_DISPLAYED, STARTED, CHARGING, DONE, ABORTED and ERROR. READY asserts station idle, safe and ready, without a live charging session. Refresh READY or the current signed state before Web's station freshness interval lapses. QR_DISPLAYED is tied to the current unpaid session. Clear expired QR and send READY when safe. STARTED/CHARGING assert actual hardware state, not acceptance of a command. DONE closes the matching session. A subsequent signed READY is required to issue another QR. After ESP reports QR_DISPLAYED for the matching session, the web can display the same payload on customer request and authorize START on a matching transfer. ABORTED/ERROR preserve the paid session for reconciliation in Web.
- ESP32 sends SYNC with a fresh ID and sequence after reconnect or reboot. Use the real current state and the persisted session ID where applicable. A device without an active charging session can send READY, or QR_DISPLAYED with the pending QR's session ID. Web retains its current unpaid QR order and can replay the same signed QR after SYNC. After reboot preserve the command outcome and restore or re-render a still-valid QR without generating a new payment order. A paid session whose physical state is unclear remains blocked for reconciliation.
- Before accepting START, firmware must validate signature, binding, expiry, port, amount, session identity, replay protection and all local hardware interlocks. Clear its displayed QR and persist command outcome before acknowledging acceptance. Apply fail-safe relay handling across reset, clock failure and loss of session state. Web stops publishing START after verified application ACK or signed hardware state. An expired or rejected START requires reconciliation. Legacy telemetry and legacy DONE cannot transition the new payment session.

During an already-authorized charge, MQTT or Wi-Fi loss alone does not stop local energy measurement or release the session. Sensor, timeout and storage faults still turn the relay off. Firmware checkpoints Wh in NVS at most once every two seconds while energy advances. On reset or power loss the relay stays off, firmware restores the last checkpoint and publishes the interrupted session after reconnect. The last unsaved interval can be lost on sudden power failure.

Reports may append `reason` to STATE/SYNC canonical fields. A session continuing or completing after a link interruption sends `MQTT_RECONNECTED`. An aborted session sends `POWER_LOSS`, `RESET`, or `LOCAL_FAULT`. Web records the greatest signed Wh it has received for the session and keeps a paid interrupted order available for review.

An admin cancellation remains pending until ESP receives a signed CANCEL for the open session. ESP stops the relay, saves Wh and reports `CANCELLED`. Web releases the station after that report and keeps the SePay receipt and cancelled session for reconciliation. An offline ESP receives the command after reconnecting.

## Shared vectors

Use the public test key consisting of byte `01` repeated 32 times and the values below. These fixed timestamps are fixtures only. Compare both the canonical bytes and the expected signature. To validate expiry independently, use a reference time just before the test packet expiry.



```json
[
  {
    "kind": "qr",
    "canonical": "SC-PAYMENT-1\nqr\n2\n0102030405060708-00000001\nalias-1\nESP32_001\nA7F3C921\n10000\nESP00129112026A7F3C921\n00020101021238560010A0000007270126000697043601129999999999990208QRIBFTTA53037045405100005802VN62260822ESP00129112026A7F3C9216304A19B\n1795957200\n1",
    "payload": {
      "protocol_version": 2,
      "message_id": "0102030405060708-00000001",
      "device": "alias-1",
      "logical_device": "ESP32_001",
      "session_id": "A7F3C921",
      "amount_vnd": 10000,
      "payment_content": "ESP00129112026A7F3C921",
      "qr_payload": "00020101021238560010A0000007270126000697043601129999999999990208QRIBFTTA53037045405100005802VN62260822ESP00129112026A7F3C9216304A19B",
      "expires_at": 1795957200,
      "seq": 1,
      "signature": "3f63dfde849ffdf447dfa065fffbc581b7024899c6f9853f5aa69e972080a2fb"
    }
  },
  {
    "kind": "start",
    "canonical": "SC-PAYMENT-1\nstart\n2\n0102030405060708-00000002\nalias-1\nESP32_001\nA7F3C921\n10000\n1\n1795957200\n2",
    "payload": {
      "protocol_version": 2,
      "message_id": "0102030405060708-00000002",
      "device": "alias-1",
      "logical_device": "ESP32_001",
      "session_id": "A7F3C921",
      "amount_vnd": 10000,
      "port": 1,
      "expires_at": 1795957200,
      "seq": 2,
      "signature": "fecdd6a92e76fa0334843d21525d176874ae1033bf59eb259341b09bc3d06984"
    }
  },
  {
    "kind": "state",
    "canonical": "SC-PAYMENT-1\nstate\n2\n0102030405060708-00000003\nalias-1\nESP32_001\nA7F3C921\nDONE\n0.125\n1795957200\n4",
    "payload": {
      "protocol_version": 2,
      "message_id": "0102030405060708-00000003",
      "device": "alias-1",
      "logical_device": "ESP32_001",
      "session_id": "A7F3C921",
      "status": "DONE",
      "energy_wh": "0.125",
      "expires_at": 1795957200,
      "seq": 4,
      "signature": "e5578a8f33dbc4b17da9c0a1e7301d52499d784d4db05b1aa6106c7053cf1000"
    }
  },
  {
    "kind": "sync",
    "canonical": "SC-PAYMENT-1\nsync\n2\n0102030405060708-00000004\nalias-1\nESP32_001\n\nREADY\n0.000\n1795957200\n5",
    "payload": {
      "protocol_version": 2,
      "message_id": "0102030405060708-00000004",
      "device": "alias-1",
      "logical_device": "ESP32_001",
      "session_id": "",
      "status": "READY",
      "energy_wh": "0.000",
      "expires_at": 1795957200,
      "seq": 5,
      "signature": "222e99e51e6d8db07dab58263e375818bb1562f20c261a8baa43e59d5a46cdb5"
    }
  },
  {
    "kind": "ack",
    "canonical": "SC-PAYMENT-1\nack\n2\n0102030405060708-00000005\nalias-1\nESP32_001\n0102030405060708-00000002\nstart\nSUCCESS",
    "payload": {
      "protocol_version": 2,
      "message_id": "0102030405060708-00000005",
      "device": "alias-1",
      "logical_device": "ESP32_001",
      "acked_message_id": "0102030405060708-00000002",
      "acked_type": "start",
      "status": "SUCCESS",
      "signature": "6363878d9288def743794bc8c19cf8ddbdde8a3e5d6626bfca2bd6dc3d27c514"
    }
  },
  {
    "kind": "station",
    "canonical": "SC-PAYMENT-1\nstation\n2\n0000000000000001-00000001\nESP_0001\nESP_0001\n1\n1795968020",
    "payload": {
      "protocol_version": 2,
      "message_id": "0000000000000001-00000001",
      "device": "ESP_0001",
      "logical_device": "ESP_0001",
      "assigned": 1,
      "expires_at": 1795968020,
      "signature": "1506136e7199b9b143e9358231864b4e904456e05b0fefb838e4cda3952822b2"
    }
  }
]
```
