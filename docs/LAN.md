# LAN API: Local Device Control

The LAN API lets Govee2MQTT control your devices directly over your home
network — no internet required. This means faster response times and
continued operation even if your internet goes down.

**Not all devices support the LAN API.** Check
[Govee's LAN API guide](https://app-h5.govee.com/user-manual/wlan-guide)
for a list of supported devices.

## Prerequisites

Before troubleshooting, make sure you've done these:

1. **Enable LAN API on each device** — In the Govee Home app, go to
   the device's settings (gear icon) and turn on "LAN Control."
2. **Govee2MQTT must be on the same network** as your Govee devices.
3. **UDP ports 4001, 4002, and 4003** must not be blocked by your
   router or firewall.

## If your devices aren't found

Govee2MQTT discovers devices by sending a message to a special network
address (multicast). Some routers and Wi-Fi setups block this traffic.

**Try these in order:**

### 1. Enable "Broadcast to Each Network Interface"

This sends discovery messages to every network adapter on your system
instead of using multicast. In most cases, this solves the problem.

Set `broadcast_all` to `true` in the app config (or `GOVEE_LAN_BROADCAST_ALL=true`
in Docker).

### 2. Target specific device IPs

If broadcasting doesn't work, you can tell Govee2MQTT exactly where your
devices are:

1. Assign a **static IP address** to each Govee device in your router's
   DHCP settings (this prevents the IP from changing).
2. Enter those IPs in the `scan` field (comma-separated), e.g.
   `10.0.0.50,10.0.0.51`.

### 3. Check your router settings

- Some routers block multicast traffic between Wi-Fi and wired networks.
  Look for "multicast" or "IGMP" settings in your router's admin panel.
- If your Govee devices are on a separate network or VLAN, make sure
  your firewall allows UDP traffic on ports 4001-4003 between networks.
- Don't confuse "multicast DNS" (mDNS/Bonjour) with general multicast —
  having mDNS working doesn't guarantee other multicast traffic works.

## Technical details

For those who want the full picture:

- Govee devices with LAN API listen on **UDP port 4001** and join
  multicast group **239.255.255.250**.
- Govee2MQTT binds to **UDP port 4002** to receive responses.
- When a device responds, it sends to the **source IP** of the discovery
  packet but always uses **port 4002** (not the originating port).
  Your network must allow this return traffic.
- Status queries go to **UDP port 4003** with a bounded retry schedule
  (3 attempts, doubling backoff). Devices that repeatedly time out are
  suspended from background polling by a per-device circuit breaker.
  Any packet from a suspended device — for example a discovery
  response, sent within about a minute of it coming back — triggers an
  immediate status probe, and the first successful status reply lifts
  the suspension. Commands and their confirmation polls are never
  suspended. See
  [Configuration → Polling behavior on congested networks](CONFIG.md#polling-behavior-on-congested-networks)
  for tuning.
- **Unacknowledged `ptReal` writes (e.g. H2800 zones, gradient, hardware and
  motion settings):** Govee's LAN protocol has no acknowledgement or readback
  for these `ptReal` registers. When written over LAN, the bridge records the
  new value optimistically as unconfirmed so Home Assistant updates immediately;
  when AWS IoT is configured, the bridge keeps asking IoT for confirmation
  (every 300 s until an IoT status or readback reports the register), so a lost
  datagram or unpowered light bar is corrected once it comes back online. These
  reads also happen for devices listed in `GOVEE_NO_IOT_CONTROL`; only writes
  stay off AWS IoT for them.
- **H2800 settings without AWS IoT:** the zone, gradient, power-off memory, and
  ambient brightness preference entities remain `unknown` in Home Assistant
  until set from Home Assistant. `Button Indicator` and the motion entities
  (`Motion Mode`, `Motion Distance`, and `Motion Timeout`) are not offered:
  their registers also hold settings saved by the Govee app (the indicator
  schedule, and the motion schedule with the weekday of its next activation),
  and the bridge writes them only after reading them over AWS IoT. Until the
  first readback arrives, a change to them is refused with "retry shortly".
- **H2800 changes made in the Govee app over Bluetooth:** when the phone is
  close enough to talk to the light bar over Bluetooth, the app writes to it
  directly and nothing reaches AWS IoT, so Home Assistant keeps showing the old
  value until the bridge next reads that setting (a status push, its own write,
  or a restart). Changes the app sends over Wi-Fi are announced over AWS IoT,
  and the bridge reads them back within a few seconds. This matters most for
  writes from Home Assistant, which start from the bridge's copy:
  - A motion change rewrites the whole `aa 47 01` frame. The bridge reads it
    again first when its copy is more than 60 s old. When the copy is newer,
    or the new read gets no answer within 2 s, the copy is written, so a
    schedule changed over Bluetooth in the meantime is overwritten.
  - `Button Indicator` always writes from its last read copy, so an indicator
    schedule changed over Bluetooth since then is overwritten.
- **Brief flicker after a settings change:** a reply to an earlier query can
  arrive after a newer value and show the old value for a moment (for example
  80, then 100, then 80 again). The readback that follows the change corrects
  it. Govee's replies carry nothing that ties them to a request, so the bridge
  cannot tell such a late reply from a real change.

See [Configuration → LAN API Control](CONFIG.md#lan-api-control) for all
available settings.
