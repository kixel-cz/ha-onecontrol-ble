# 1Control SoloMini BLE for Home Assistant

[![HACS Custom][hacs-badge]][hacs-url]
[![License: MIT][license-badge]][license-url]
[![HA Version][ha-badge]][ha-url]

Local Home Assistant integration for **1Control SoloMini** garage door openers via Bluetooth. No cloud dependency during operation — everything works directly over BLE.

## Features

- ✅ Open garage door / gate with one tap
- ✅ Battery level sensor with device info
- ✅ Learn new remotes directly from HA
- ✅ Clone existing remotes (rolling code)
- ✅ User management (view, add, delete, rename)
- ✅ Device settings (name, daylight saving time)
- ✅ Fully local operation — no cloud, no internet required after setup
- ✅ Works with any HA Bluetooth adapter (built-in or USB dongle)
- ✅ HACS installation

---

## Prerequisites

- A SoloMini already set up in the 1Control app, and its 8-digit PIN
- A Bluetooth adapter or proxy in HA within range of the device
- One free user slot in the device

---

## Installation via HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kixel-cz&repository=ha-onecontrol-ble&category=integration)

Or manually:

1. Open **HACS** → **Integrations**
2. Click ⋮ (top right) → **Custom repositories**
3. URL: `https://github.com/kixel-cz/ha-onecontrol-ble`, Category: **Integration**
4. Click **Add** → find **1Control SoloMini BLE** → **Install**
5. Restart Home Assistant

---

## Configuration

1. HA discovers the device by itself. If not, open **Settings → Devices & Services → Add Integration** and search for **1Control SoloMini BLE**
2. Choose **Pair with the device PIN**
3. Enter the PIN and submit. Close the 1Control app meanwhile

HA registers as a new user named `HA`, just like another phone would, and gets its own keys and packet counter. The app keeps working. The PIN is not stored.

> **Note:** Check the PIN before you submit it. HA tries it only once, because the device may limit the number of attempts.

> **Note:** PIN pairing was derived from the official app and tested only against a simulated device.

### Alternative: keys captured from the app

If pairing with the PIN does not work, HA can share the user of your phone. Capture its keys once:

1. Install [mitmproxy](https://mitmproxy.org/) on your computer
2. Configure your phone to use your computer as an HTTP/HTTPS proxy
3. Install the mitmproxy CA certificate on your phone
4. Start `mitmdump -w onecontrol.log` on your computer
5. Open the 1Control app and trigger a gate open
6. Stop mitmproxy

Then choose **Enter keys captured from the app** and paste the log, or extract the keys first:

```bash
python3 tools/parse_mitm_log.py onecontrol.log
```

Afterwards give HA [its own user](#own-user-for-home-assistant).

### Where do I find the BLE address?

- In HA: **Settings → System → Bluetooth** → list of visible devices
- Using a BLE scanner app (e.g. nRF Connect) — search for service UUID `D973F2E0-B19E-11E2-9E96-0800200C9A66`

---

## Entities

| Entity | Type | Description |
|--------|------|-------------|
| Gate | Cover | Open the gate |
| Battery | Sensor | Battery level (%) |
| Device Name | Sensor | Name configured in the 1Control app |
| Firmware Version | Sensor | Device firmware version |
| Production Date | Sensor | Manufacturing date |
| Serial Number | Sensor | Device serial number |
| Max Actions | Sensor | Number of configured actions |
| Max Users | Sensor | Maximum number of users |
| Users | Sensor | Number of users + list as attributes |
| Clone remote | Button | Clone rolling code remote |
| 1. Start learning | Button | Begin learning a new remote |
| 2. Test remote | Button | Send test signal to verify |
| 3. Save remote | Button | Save the learned remote |
| Cancel learning | Button | Cancel without saving |
| Device name | Text | Set device name (max 4 chars, BLE limit) |
| Daylight saving time | Switch | Enable/disable DST |

---

## Learning a new remote

To teach the SoloMini a new physical remote:

1. Press **"1. Start learning"** in HA
2. Press the button on your physical remote
3. Press **"2. Test remote"** — the gate should activate
4. Verify physically that the gate responded
5. Press **"3. Save remote"** to store the remote
6. Or press **"Cancel learning"** to abort without saving

To clone a rolling code remote, press **"Clone remote"** and then press the button on your physical remote.

---

## User management

Users stored on the device can be viewed in the **Users** sensor attributes. User management is available via HA services in **Developer Tools → Actions**:

| Service | Description |
|---------|-------------|
| `onecontrol_ble.create_own_user` | Give HA its own user and counter, see [Own user](#own-user-for-home-assistant) |
| `onecontrol_ble.use_app_user` | Return to the user shared with the official app |
| `onecontrol_ble.add_user` | Add a new user — returns uid and LTK in the HA log |
| `onecontrol_ble.delete_user` | Delete a user by uid (not possible for users that require the device PIN — delete those in the official app) |
| `onecontrol_ble.set_user_name` | Rename a user |

> **Note:** When adding a user, the new user's LTK is logged as a WARNING in the HA log. Save it — it cannot be retrieved again.

> **Limitation:** User type and access restrictions (days, time slots) are set via a server-signed token which cannot be generated locally. Users added via HA will have default permissions as assigned by the device.

User types:
- **type 1** — admin (permanent access, no restrictions)
- **type 0** — standard user (time-limited access with day/time restrictions)

Changing user type is not supported by the BLE protocol.

---

## Automation example

```yaml
automation:
  - alias: "Open gate on arrival"
    trigger:
      - platform: zone
        entity_id: person.me
        zone: zone.home
        event: enter
    action:
      - service: cover.open_cover
        target:
          entity_id: cover.solumini_gate
```

---

## Troubleshooting

| Issue | Solution |
|---|---|
| Device not visible in HA | Check HA Bluetooth adapter, restart integration |
| Gate doesn't open | Verify the security keys — they must match the paired device |
| Integration disconnects | Normal — SoloMini is wake-on-demand over BLE |
| Wrong action number | Try action number 1 instead of 0 in integration settings |
| Battery shows unknown | Wait for the next refresh, or run `homeassistant.update_entity` on the battery sensor |
| Official app stops working after using HA | Both share one packet counter, see [Using the official app alongside HA](#using-the-official-app-alongside-ha) |
| Sensors show unknown after restart | The device was out of reach; the refresh is retried every hour, or trigger it manually via Developer Tools |

---

## Using the official app alongside HA

The device keeps a packet counter for each user. HA uses the keys of your app user, so HA and the app share one counter and each has to catch up after the other was used. Both do it automatically: the device reports its current counter and the command is sent again.

To keep the counters close, HA does not start new sessions, stores the counter after every connection, and reads the sensors only every 12 hours.

### Own user for Home Assistant

HA can use a device user of its own. It then has its own counter, and nothing HA does affects the app. If you set HA up with the PIN, it has one already; this section is for setups with keys captured from the app.

1. Open **Developer Tools → Actions** and run `onecontrol_ble.create_own_user`. Stay clear of other use of the device meanwhile; the gate does not move.
2. The integration adds a user named `HA`, starts a session for it, and checks that the session survives a reconnect and that the user may open the gate. Only then does it switch over. If any check fails, HA keeps using the current user and the action reports the reason.
3. Open the gate from HA, then from the app.

To return to the shared user, run `onecontrol_ble.use_app_user`. The `HA` user stays on the device and is reused next time.

> **Note:** The user takes one of the device's user slots. Its key is stored in the HA configuration, like the keys entered during setup. If you delete the `HA` user in the app, run `use_app_user` first.

---

## Technical details

<details>
<summary>BLE protocol (for enthusiasts)</summary>

Reverse-engineered from `it.onecontrol.apk` v2.6.4 and iOS btsnoop captures.

### BLE characteristics

| UUID | Direction | Type |
|---|---|---|
| `D973F2E1-B19E-11E2-9E96-0800200C9A66` | HA → device | Write |
| `D973F2E2-B19E-11E2-9E96-0800200C9A66` | device → HA | Indicate |

### Communication flow

```
1. SESSION (only when pairing — the app never repeats it later):
   HA → device:  [00][0A][90][02][randomA_8B]        (StartSession)
   device → HA:  [00][0A][90][00][randomB_8B]
   sessionID  = SHA256(randomA || randomB)[0:8]
   sessionKey = SHA256(LTK || sessionID)[0:16]

2. COMMAND (stored session, last known counter):
   CC      = lastCC + 1
   nonce   = sessionID || CC as uint32 LE               (12 B)
   aad     = [userID 2B] || [CC uint32 LE] || [cmd]     (7 B)
   CCM_out = AES-CCM-128(sessionKey, nonce, aad, plaintext, mac_len=6)
   packet: [00][len][cmd][CCM_out][userID_2B][CC_4B]

3. RESPONSE (same encryption, carries request CC + 1):
   plaintext = [status][data...]
   status 00: OK — for Open the data is [counter][battery_2B]
   status 07: device date not set, 08: user not allowed
   status CC: wrong counter — take CC from this response and send the command again
   unencrypted [00][02][cmd][CD|CE]: session expired / pairing needed

4. TRANSMIT commands (cmd=0x01, different plaintext):
   Open:            [0x01, action]
   CloneRemote:     [0x02, action]
   StartScanner:    [0x0C, action]
   ConfirmScanner:  [0x0D, action]
   CompleteScanner: [0x0E, action]
   UndoScanner:     [0x0F, action]

5. SETTINGS commands (cmd=0x10):
   SetDate:         [0x01, epoch_4B_LE]
   SetDeviceName:   [0x02, name_bytes] (max 4 chars, BLE MTU limit)
   SetDaylightSaving: [0x03, 0/1]

6. USER commands (cmd=0x07):
   GetUser:         [0x01, uid_lo, uid_hi]
   GetUsersCount:   [0x02]
   ListUsers:       [0x03, offset_lo, offset_hi]
   SetUserName:     [0x04, uid_lo, uid_hi, name_bytes]
   UpdateUserToken: [0x05, token_bytes]
   DeleteUser:      [0x06, uid_lo, uid_hi]
   AddUser:         [0x0C] → returns uid_2B + ltk_16B

7. GET SYSTEM INFO (cmd=0x14):
   Request:  plaintext [0xFF]
   Response: fragmented packets (type 4), assembled and decrypted
   Contains: serial, battery_raw, firmware version, device name, etc.

8. PAIRING (adds a new admin user, all unencrypted, within one connection):
   TX: [90][01][public_key 64B]     RX: [90][00][device_public_key 64B]
   LTK = SHA256(ECDH(private_key, device_public_key))[0:16]
   Session as in 1.
   TX: [90][03]                     RX: [90][00][challenge 8B]
   TX: [90][04][SHA256(challenge || PIN as uint32 LE)]
   RX: [90][00][uid 2B]             status 08: no free user slot

9. FRAGMENTS (payload over 18 bytes, both directions):
   [40][len+2][count][index][data, up to 16B]
```

### Key APK source files

| File | Description |
|---|---|
| `w2.java` | StartSession — session key derivation |
| `x2.java` | ECDH pairing |
| `d9/e.java` | AES-CCM packet builder |
| `d9/j.java` | SHA256 KDF, ECDH helpers |
| `request/solo/TransmitRequest.java` | Open/Clone/Scanner commands |
| `request/solo/GetSystemInfoRequest.java` | System info including battery |
| `request/StartPairingRequest.java` | Pairing packet format |
| `request/AddUserRequest.java` | User management |
| `request/SetDeviceNameRequest.java` | Device settings |

</details>

---

## License

MIT — see [LICENSE](LICENSE)

[hacs-badge]: https://img.shields.io/badge/HACS-Custom-orange.svg
[hacs-url]: https://hacs.xyz
[license-badge]: https://img.shields.io/badge/License-MIT-blue.svg
[license-url]: LICENSE
[ha-badge]: https://img.shields.io/badge/HA-2023.12%2B-green.svg
[ha-url]: https://www.home-assistant.io
