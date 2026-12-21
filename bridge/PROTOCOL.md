# Alterego / REG station protocol (port 4007)

Worked out from captures of the traffic between a station and the vendor cloud. Everything here was observed, not documented by the vendor: treat it as a description of what one firmware does.

## Transport

- The station resolves `entry.s5a.eu` (hosted on AWS, eu-west-1) and opens a TCP connection to port 4007.
- Plain TCP: no TLS, no certificates.
- About every 15 minutes it opens a new connection. The old ones can stay ESTABLISHED but are no longer answered.
- Keepalive: a single `00` byte outside any frame, station to cloud, every 120 s.
- The station does not listen on any TCP port on the LAN.

## Frames

```
10 02 <body> <crc_lo> <crc_hi> 10 03
```

- DLE stuffing: every `10` byte inside body and CRC is doubled (`10 10`).
- CRC-16/ARC (polynomial 0x8005 reflected = 0xA001, init 0, no final xor) over the unstuffed body, little-endian.

## Requests

The cloud is the master and the station answers. A cloud frame carries one or more requests in a row:

- read: `80 <addr_lo> <addr_hi> <n>`, n bytes of memory starting at addr
- write: `00 <addr_lo> <addr_hi> <n> <n bytes>`

The station answers with one frame holding, for each request in order:

- read: `06 <n> <n bytes>`
- write: `06 00` (ACK)

The station handles one frame at a time and answers with at most about 250 bytes per frame: 7 + 156 + 64 + 64 bytes of reads in one frame fail.

After a write to a setpoint or a forcing, the zone status (active setpoint, mode) read in the same frame still shows the old value. In the next frame, half a second later, it has already been recomputed. The bridge therefore reads the status in a separate frame after each write.

## Memory

- Byte addressed. 16-bit values are little-endian; D10 means tenths, signed.
- The UBYTE / ENUM / BOOL addresses are the same as the registers in the vendor's Modbus manual for the REG station: 4096 enable, 4097 season (0 winter, 1 summer); 8193 and 8194 write enable and season.
- The D10 Modbus registers (16384 and up) are aliases. The real address is in the zone configuration block, e.g. Modbus 29315, zone 1 summer comfort setpoint, is 9479 in memory.
- 4098 (int16, D10): outside temperature.
- 16..22: clock (seconds, minutes, hours, day, month, year minus 2000, weekday with 0 = Monday). The cloud writes it at every connection.
- 400..407: identity (`f1` followed by the MAC address).

### Zones (z = 1..32)

Status, 12 bytes at **4224 + 12·(z−1)**. The cloud reads 4224 with length 156, i.e. 13 zones.

- +0 sensor type (1 temperature only, 2 temperature and humidity)
- +1 bit7 dehumidification request, bit4 zone calling, bit3 condensation, bit2 forcing present, bits 1-0 mode (0 off, 1 antifreeze, 2 economy, 3 comfort)
- +2 active setpoint, +4 unknown (0), +6 temperature, +8 humidity (0x8001 = no sensor), +10 dew point

Configuration, 32 bytes at **9472 + 32·(z−1)** (same addresses as the Modbus manual):

- +0 ZCFG1: high nibble = clock (8..15 = clock 1..8; 1, 2, 3 = comfort, economy, off all day; 0 = zone disabled), low bits ECSW
- +1 ZCFG2, +6 associated dehumidifier
- +7 summer comfort, +9 summer economy, +11 winter comfort, +13 winter economy (D10)
- +15 forcing (0 auto, 1 off, 2 economy, 3 comfort), +18 humidity setpoint (D10), +20 description code, +21 output forcing

### Clocks (k = 1..8)

96 bytes at **8448 + 96·(k−1)**: 7 days × 6 slots × 2 bytes. Each slot is `mode << 11 | hour << 6 | minute` (mode 1 off, 2 economy, 3 comfort; 0 = unused). +84 is the clock forcing, +85 its description code.

### Dehumidifiers / VMC (d = 1..8)

- Status at **4896 + 8·(d−1)**: +0 requests, +1 state (bit7 air renewal, bit6/5/4 speed high/medium/low, bit2 integration, bit0 dehumidification), +3 boost timer, +7 use (0 none, 1 renewal only, 129 dehumidification and integration).
- Configuration at **11648 + 8·(d−1)**: +4 high nibble = clock (8..15 = 1..8), +6 speed forcing (0 auto, 1 low, 2 medium, 3 high), +7 description code.
- In renewal-only mode low, medium and high correspond to economy, comfort and boost. The speed percentages shown by the app are not in memory.

### Names

A table at **32768 + 16·(code−192)**, 16 ASCII bytes padded with zeros, codes 192..255. The zone description code (+20), the clock code (+85) and the dehumidifier code (+7) point into it. The cloud does not read this table back: renaming in the station does not change the name in the app.

## A typical session

1. The cloud reads the identity, `80 90 01 08`, and the station answers `06 08 f1 <MAC> ...`.
2. The cloud writes 46 (2 bytes, `09 22`) and the clock at 16 (7 bytes).
3. A full read in blocks, from address 6 up to about 11700, takes about 25 s.
4. Then silence, apart from one write per command from the app and an occasional read of 4128.

A write of the value already stored is not forwarded by the cloud.

## Cloud-compatible API

The bridge answers the same endpoints as `https://api.s5a.eu/api/v1/stations`, without OAuth:

- `GET /api/v1/stations`
- `GET /api/v1/stations/<id>/{zones,global,deums,timers}`
- `POST /api/v1/stations/<id>/global`
- `POST /api/v1/stations/<id>/{zones,deums,timers}/<n>`

Writes answer `{"param": "OK,VALUE"}` or `"ERROR,reason"`, only after the value has been read back from the station.

How the parameters map to memory: `global_set_season` → 8194, `global_enable` → 8193, zone setpoints → 9472 + 32·(z−1) + 7/9/11/13, humidity setpoint +18, zone `forcing` +15, clock slot `S_<DD>_<f>` → 8448 + 96·(k−1) + (day·6 + f)·2, clock `forcing` +84, dehumidifier `user_override` → 11648 + 8·(d−1) + 6.
