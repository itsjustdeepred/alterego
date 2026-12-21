# Alterego local bridge

The Alterego / REG station has no local API. It opens a connection to the vendor cloud and the cloud drives it from there. This bridge takes the place of the cloud on your own network: the station connects to it instead, and Home Assistant talks to the bridge. With the cloud turned off, nothing leaves the house.

It runs as a small Docker container. It answers the same REST API as the cloud, so the integration in this repository works unchanged in local mode, and it serves a simple web page (in Italian) for zones, schedules and dehumidifiers.

This is an unofficial project, built by observing the station's own traffic. It is not affiliated with the manufacturer, and a firmware update could change the protocol at any time. Use it at your own risk.

## How it was found

The station does not listen on any port on the LAN, so there is nothing to connect to. Capturing its traffic on the router shows what it does instead: it resolves `entry.s5a.eu` and opens a TCP connection to port 4007, and keeps it open.

That connection is plain TCP. There is no TLS, no certificate check and no shared secret. The cloud is the master: it sends frames with read and write requests on the station's memory, and the station answers each one. The memory layout matches the vendor's Modbus register manual for most addresses (season, zone setpoints, forcing, schedules), so once the framing was clear the rest could be checked against the manual and against what the app showed.

Since the station trusts whatever answers at `entry.s5a.eu:4007`, redirecting that one connection to a host on your network is enough. No firmware change, no hardware, nothing to open on the station itself.

The details are in [PROTOCOL.md](PROTOCOL.md).

## What the bridge does

With `ALTEREGO_CLOUD=on` (the default) the bridge is transparent: it opens its own connection to the real cloud and relays everything both ways, so the vendor app keeps working. It decodes the frames, keeps a copy of the station memory and slips its own requests in between the cloud's, one at a time, because the station handles one request at a time.

With `ALTEREGO_CLOUD=off` the bridge does what the cloud does when the station connects: it reads the station identity, does the initial full read and sets the station clock, which it sets again every 6 hours. The vendor app no longer sees the station.

Every write is read back from the station before the API answers, so a success means the station has stored the value. The zone status is read again right after, so the active setpoint is already up to date in the answer.

## Installation

You need a host on the LAN with Docker, reachable from the station on port 4007 and from Home Assistant on port 8099.

1. Copy this folder to the host.
2. Create a `.env` file next to `docker-compose.yml`:
   ```
   ALTEREGO_WEB_USER=admin
   ALTEREGO_WEB_PASSWORD=choose-a-long-password
   ALTEREGO_CLOUD=on
   ```
3. Create the data folder owned by the user the container runs as: `mkdir data && sudo chown 1000:1000 data`.
4. Optionally create `data/zone.json` (see below).
5. Start it: `docker compose up -d --build`.
6. Redirect the station to the bridge (next section). The log (`docker compose logs -f`) shows `centralina connessa` when the station arrives. With the cloud off it then shows `lettura completa fatta dal bridge` once the whole memory has been read.

### data/zone.json

The station does not store everything the cloud shows. The rest goes in `data/zone.json`, see [zone.example.json](zone.example.json):

- `stazione.id`: the station id. Use the same id the cloud uses (Home Assistant shows it in the integration options) so that existing entities keep their ids when you switch to local mode. Without it the bridge calls the station `LOCAL`.
- zone names by number, and clock names under `orologi`. Without them the names stored in the station are used.
- `deum`: the dehumidifiers / VMC units to list, with their name, whether they are visible, and the fan speed percentages. Only the units listed here are shown.
- `globali`: setpoint limits, if yours differ from the defaults (10 to 30 °C in winter, 15 to 30 °C in summer).

The names and the percentages are the ones you see in the app, so it is easiest to copy them while the cloud is still on.

## Redirecting the station

Two things are needed: the station must reach the bridge instead of the cloud, and the connection it already has open must be closed. Blocking the station from the internet is the last, optional step.

In the examples the bridge is `192.168.1.10` and the station is `192.168.1.50`. Give the station a fixed address (a DHCP reservation) first.

### Option A: DNS rewrite

Make `entry.s5a.eu` resolve to the bridge, for the station only. With AdGuard Home, add a custom filtering rule:

```
||entry.s5a.eu^$dnsrewrite=NOERROR;A;192.168.1.10,client='192.168.1.50'
```

Limit the rewrite to the station whenever your DNS server allows it. If the bridge host resolves `entry.s5a.eu` to itself too, with the cloud on the bridge connects to itself. If you can only add a global override (dnsmasq `address=`, a Pi-hole local record, an Unbound host override), either run with `ALTEREGO_CLOUD=off`, or give the container a public resolver with `dns: [1.1.1.1]` in `docker-compose.yml`. The `UPSTREAM_HOST` environment variable can also point the bridge at another name or address for the cloud.

The station must use your DNS server. If it gets a public resolver from DHCP, change that, or redirect its port 53 to your resolver with a NAT rule.

### Option B: NAT redirect

On the router, add a destination NAT (port forward) rule on the LAN interface: TCP from the station to any address on port 4007 goes to the bridge on port 4007. This works whatever DNS the station uses. On OPNsense or pfSense it is a Port Forward rule; on a Linux router:

```
iptables -t nat -A PREROUTING -s 192.168.1.50 -p tcp --dport 4007 -j DNAT --to-destination 192.168.1.10:4007
```

If the bridge is on the same subnet as the station, the replies go straight from the bridge to the station without passing through the router, and the station drops them. In that case also masquerade that traffic, or put the bridge on another VLAN. On Linux:

```
iptables -t nat -A POSTROUTING -s 192.168.1.50 -d 192.168.1.10 -p tcp --dport 4007 -j MASQUERADE
```

The rule only matches the station's address, so the bridge's own connection to the cloud is not caught.

### Close the open connection

The station keeps using the connection it already has. It opens a new one about every 15 minutes, but the old one can stay up for a long time. Kill the firewall states for the station's address, or power cycle the station.

On pf (OPNsense, pfSense), states created by policy routing (`route-to`, multi-WAN gateway groups) are not always killed by `pfctl -k <host>`. List them with `pfctl -ss -vv` and kill them by id with `pfctl -k id -k <id>`.

### Local only

Once the bridge works, set `ALTEREGO_CLOUD=off` in `.env` and run `docker compose up -d`. Then you can block the station from the internet with a firewall rule (source the station, destination anything outside the LAN, block). Keep DNS to your resolver allowed if you use option A. The station needs nothing else from outside: the bridge keeps its clock set. Firmware updates from the vendor will not arrive while it is blocked.

## Home Assistant

When you add the integration, choose "Local bridge (no cloud)" and enter `http://192.168.1.10:8099` with the username and password from `.env`. For a station already set up with the cloud, open the integration options and enter the bridge URL there instead; entities and automations stay as they are. Leaving the URL empty goes back to the cloud.

## Security

The page and the API ask for the username and password from `.env`: a session cookie after logging in on the page, HTTP Basic (used by Home Assistant), or a Bearer token if you set `ALTEREGO_API_TOKEN`. Without a password the bridge refuses every request. After 8 failed attempts an address is blocked for 5 minutes.

Keep port 8099 on the LAN or behind a VPN. Do not publish it on the internet. The link between the station and the bridge is plain TCP like the original link to the cloud, and whoever answers on port 4007 controls the heating, so keep that inside your network too.

## Limits

- The station answers at most about 250 bytes per frame and one request at a time.
- Dehumidifier speed percentages and display names are not in the station memory: they come from `zone.json`.
- Renaming a zone from the page writes the station's own name table, but the vendor cloud does not read it back, so the app keeps the old name.
- The web page is in Italian.

## Tests

`pip install aiohttp && python test_bridge.py` runs the bridge against a fake station and a fake cloud, no hardware needed. `python test_bridge.py capture.pcap` also checks the frame parser against a real capture of the station traffic.
