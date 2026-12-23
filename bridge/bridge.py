"""Bridge locale tra la centralina Alterego/REG e il cloud s5a.eu (porta 4007).

La centralina viene deviata qui via DNS (entry.s5a.eu -> questo host). Il bridge:
- apre la connessione verso il cloud vero e inoltra tutto in modo trasparente;
- decodifica i frame e tiene una copia della memoria della centralina;
- espone una API HTTP per leggere/scrivere, inserendo le richieste quando il
  cloud non ha richieste in corso (la centralina ne gestisce una alla volta).

Protocollo: vedi PROTOCOL.md.
"""
import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import secrets
import socket
import time

from aiohttp import web

LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "4007"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8099"))
UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "entry.s5a.eu")
# indirizzo da usare se UPSTREAM_HOST non si risolve (vuoto = senza cloud finche' il DNS non risponde)
UPSTREAM_FALLBACK_IP = os.environ.get("UPSTREAM_FALLBACK_IP", "")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "4007"))
CLOUD = os.environ.get("CLOUD", "on") == "on"
API_TOKEN = os.environ.get("API_TOKEN", "")
# Accesso alla pagina e alle API: utente e password scelti nel compose. Senza password il bridge
# rifiuta ogni richiesta HTTP, a meno di WEB_AUTH=off (solo per prove in locale).
WEB_USER = os.environ.get("WEB_USER", "")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
WEB_AUTH = os.environ.get("WEB_AUTH", "on") != "off"
SESSION_DAYS = float(os.environ.get("SESSION_DAYS", "30"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
WEB_DIR = os.environ.get("WEB_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "web"))
LOCAL_TIMEOUT = float(os.environ.get("LOCAL_TIMEOUT", "10"))
CLOUD_TIMEOUT = float(os.environ.get("CLOUD_TIMEOUT", "30"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "60"))   # 0 = spento

log = logging.getLogger("bridge")

# ---------------------------------------------------------------- protocollo

DLE, STX, ETX = 0x10, 0x02, 0x03


def crc16_arc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def encode_frame(body: bytes) -> bytes:
    payload = body + crc16_arc(body).to_bytes(2, "little")
    return b"\x10\x02" + payload.replace(b"\x10", b"\x10\x10") + b"\x10\x03"


class FrameParser:
    """Separa un flusso di byte in frame DLE e byte sciolti (keepalive).

    feed() restituisce una lista di ('raw', None, bytes) e ('frame', body|None, raw).
    body e' None se il CRC non torna.
    """

    def __init__(self):
        self.inside = False
        self.esc = False
        self.buf = bytearray()   # contenuto non stuffato del frame
        self.raw = bytearray()   # byte originali (frame o sciolti)

    def feed(self, data: bytes):
        out = []
        for b in data:
            if not self.inside:
                if self.esc:
                    self.esc = False
                    if b == STX:
                        if len(self.raw) > 1:
                            out.append(("raw", None, bytes(self.raw[:-1])))
                        self.raw = bytearray(b"\x10\x02")
                        self.buf = bytearray()
                        self.inside = True
                        continue
                    self.raw.append(b)
                    if b == DLE:
                        self.esc = True
                    continue
                if b == DLE:
                    self.esc = True
                self.raw.append(b)
                continue
            # dentro un frame
            self.raw.append(b)
            if self.esc:
                self.esc = False
                if b == DLE:
                    self.buf.append(DLE)
                elif b == ETX:
                    out.append(("frame", self._check(bytes(self.buf)), bytes(self.raw)))
                    self.inside = False
                    self.raw = bytearray()
                    self.buf = bytearray()
                elif b == STX:  # frame troncato, riparte
                    out.append(("raw", None, bytes(self.raw[:-2])))
                    self.raw = bytearray(b"\x10\x02")
                    self.buf = bytearray()
                else:
                    self.buf += bytes([DLE, b])
            elif b == DLE:
                self.esc = True
            else:
                self.buf.append(b)
        if not self.inside and self.raw and not self.esc:
            out.append(("raw", None, bytes(self.raw)))
            self.raw = bytearray()
        return out

    @staticmethod
    def _check(payload: bytes):
        if len(payload) < 3:
            return None
        body, crc = payload[:-2], int.from_bytes(payload[-2:], "little")
        return body if crc16_arc(body) == crc else None


def parse_requests(body: bytes):
    """Richieste del master: [('r', addr, n)] o [('w', addr, data)]. None se sconosciute."""
    reqs, i = [], 0
    while i < len(body):
        if i + 4 > len(body):
            return None
        op, addr, n = body[i], body[i + 1] | body[i + 2] << 8, body[i + 3]
        if op == 0x80:
            reqs.append(("r", addr, n))
            i += 4
        elif op == 0x00:
            if i + 4 + n > len(body):
                return None
            reqs.append(("w", addr, body[i + 4:i + 4 + n]))
            i += 4 + n
        else:
            return None
    return reqs


def parse_response(body: bytes):
    """Risposta della centralina: lista di blocchi dati (b'' per un ACK)."""
    blocks, i = [], 0
    while i < len(body):
        if body[i] != 0x06 or i + 2 > len(body):
            return None
        n = body[i + 1]
        if i + 2 + n > len(body):
            return None
        blocks.append(body[i + 2:i + 2 + n])
        i += 2 + n
    return blocks


def summarize(direction, body):
    if body is None:
        return "frame con CRC errato"
    if direction == "C>S":
        blocks = parse_response(body)
        if blocks is None:
            return f"risposta non riconosciuta ({len(body)} B)"
        if all(b == b"" for b in blocks):
            return "ACK" if len(blocks) == 1 else f"{len(blocks)} ACK"
        return f"risposta: {len(blocks)} blocchi, {sum(map(len, blocks))} byte"
    reqs = parse_requests(body)
    if reqs is None:
        return f"comando sconosciuto {body[:8].hex()}"
    parts = []
    for r in reqs[:6]:
        parts.append(f"legge {r[1]}×{r[2]}" if r[0] == "r" else f"scrive {r[1]} = {r[2].hex()}")
    if len(reqs) > 6:
        parts.append(f"… +{len(reqs) - 6}")
    return ", ".join(parts)


def build_requests(reqs) -> bytes:
    out = bytearray()
    for r in reqs:
        if r[0] == "r":
            out += bytes([0x80, r[1] & 0xFF, r[1] >> 8, r[2]])
        else:
            out += bytes([0x00, r[1] & 0xFF, r[1] >> 8, len(r[2])]) + r[2]
    return bytes(out)


# ---------------------------------------------------------------- stato

class Memory:
    def __init__(self, path):
        self.path = path
        self.data = bytearray(65536)
        self.known = bytearray(65536)
        self.stamp = [0.0] * 65536
        self.dirty = False
        try:
            with open(path, "rb") as f:
                blob = f.read()
            if len(blob) == 2 * 65536:
                self.data[:] = blob[:65536]
                self.known[:] = blob[65536:]
                log.info("memoria ricaricata da %s", path)
        except FileNotFoundError:
            pass

    def update(self, addr, data):
        now = time.time()
        for k, b in enumerate(data):
            a = (addr + k) & 0xFFFF
            self.data[a] = b
            self.known[a] = 1
            self.stamp[a] = now
        self.dirty = True

    def get(self, addr, n):
        if addr < 0 or n < 0 or addr + n > 65536:
            return bytes(n if n > 0 else 0), False, 0
        sl = range(addr, addr + n)
        return (bytes(self.data[addr:addr + n]),
                all(self.known[a] for a in sl),
                min((self.stamp[a] for a in sl), default=0))

    def save(self):
        if not self.dirty:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(bytes(self.data) + bytes(self.known))
        os.replace(tmp, self.path)
        self.dirty = False


class Item:
    def __init__(self, origin, raw, reqs, fut=None):
        self.origin, self.raw, self.reqs, self.fut = origin, raw, reqs, fut


class Session:
    counter = 0

    def __init__(self, bridge, sreader, swriter):
        Session.counter += 1
        self.id = Session.counter
        self.bridge = bridge
        self.sreader, self.swriter = sreader, swriter
        self.ureader = self.uwriter = None
        self.peer = swriter.get_extra_info("peername")
        self.queue: asyncio.Queue[Item] = asyncio.Queue()
        self.current: Item | None = None
        self.response = None
        self.response_event = asyncio.Event()
        self.started = time.time()
        self.last_station_frame = 0.0
        self.discard_until = 0.0
        self.last_keepalive = 0.0
        self.closed = False

    # ---- verso la centralina, una richiesta alla volta
    async def sender(self):
        while not self.closed:
            item = await self.queue.get()
            self.current, self.response = item, None
            self.response_event.clear()
            self.swriter.write(item.raw)
            await self.swriter.drain()
            timeout = LOCAL_TIMEOUT if item.origin == "local" else CLOUD_TIMEOUT
            try:
                await asyncio.wait_for(self.response_event.wait(), timeout)
            except asyncio.TimeoutError:
                log.warning("s%d: nessuna risposta (%s) in %ss", self.id, item.origin, timeout)
                if item.fut and not item.fut.done():
                    item.fut.set_exception(TimeoutError("la centralina non ha risposto"))
                if item.origin == "local":
                    # una risposta tardiva non deve finire al cloud come risposta a un'altra richiesta
                    self.current = None
                    self.discard_until = time.time() + 5
                    await asyncio.sleep(5)
            self.current = None

    async def station_loop(self):
        parser = FrameParser()
        while True:
            data = await self.sreader.read(4096)
            if not data:
                break
            for kind, body, raw in self._parts(parser, data):
                if kind == "raw":
                    if raw == b"\x00":
                        self.last_keepalive = time.time()
                    await self._to_cloud(raw)
                    continue
                self.last_station_frame = time.time()
                self.bridge.active = self
                item = self.current
                if item is None and time.time() < self.discard_until:
                    log.warning("s%d: scartata risposta tardiva %s", self.id, raw.hex())
                    continue
                blocks = parse_response(body) if body is not None else None
                self.bridge.log_frame("C>S", self.id, raw, body)
                if item is not None and blocks is not None and item.reqs is not None \
                        and len(blocks) == len(item.reqs):
                    self.bridge.apply(item.reqs, blocks)
                if item is not None and item.origin == "local":
                    if item.fut and not item.fut.done():
                        if blocks is None or len(blocks) != len(item.reqs):
                            item.fut.set_exception(ValueError(f"risposta inattesa {raw.hex()}"))
                        else:
                            item.fut.set_result(blocks)
                    self.response_event.set()
                    continue  # le risposte alle nostre richieste non vanno al cloud
                await self._to_cloud(raw)
                if item is not None:
                    self.response_event.set()

    async def cloud_loop(self):
        parser = FrameParser()
        while True:
            data = await self.ureader.read(4096)
            if not data:
                break
            for kind, body, raw in self._parts(parser, data):
                if kind == "raw":
                    self.swriter.write(raw)
                    await self.swriter.drain()
                    continue
                self.bridge.log_frame("S>C", self.id, raw, body)
                reqs = parse_requests(body) if body is not None else None
                await self.queue.put(Item("cloud", raw, reqs))

    @staticmethod
    def _parts(parser, data):
        return parser.feed(data)

    async def _to_cloud(self, raw):
        if self.uwriter is not None:
            self.uwriter.write(raw)
            await self.uwriter.drain()

    async def request(self, reqs):
        if self.closed:
            raise ConnectionError("centralina non connessa")
        fut = asyncio.get_running_loop().create_future()
        body = build_requests(reqs)
        raw = encode_frame(body)
        self.bridge.log_frame("L>C", self.id, raw, body)
        await self.queue.put(Item("local", raw, reqs, fut))
        return await fut

    def fail_pending(self):
        """Alla chiusura: chi aspetta una risposta riceve un errore invece di restare appeso."""
        items = [self.current] if self.current else []
        while not self.queue.empty():
            items.append(self.queue.get_nowait())
        for it in items:
            if it.fut and not it.fut.done():
                it.fut.set_exception(ConnectionError("connessione con la centralina chiusa"))

    def info(self):
        return {
            "id": self.id, "peer": self.peer, "since": self.started,
            "last_station_frame": self.last_station_frame,
            "last_keepalive": self.last_keepalive,
            "cloud": self.uwriter is not None, "queue": self.queue.qsize(),
        }


class Bridge:
    def __init__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.mem = Memory(os.path.join(DATA_DIR, "memoria.bin"))
        self.sessions: dict[int, Session] = {}
        self.active: Session | None = None
        self.events = collections.deque(maxlen=200)
        self.recent = collections.deque(maxlen=80)
        self.started = time.time()
        self.counts = collections.Counter()
        fl = logging.getLogger("frames")
        fl.propagate = False
        h = logging.handlers.RotatingFileHandler(
            os.path.join(DATA_DIR, "frames.jsonl"), maxBytes=20_000_000, backupCount=3)
        fl.addHandler(h)
        fl.setLevel(logging.INFO)
        self.frames = fl

    def log_frame(self, direction, sid, raw, body):
        rec = {"t": round(time.time(), 3), "d": direction, "s": sid,
               "body": body.hex() if body is not None else None,
               "raw": None if body is not None else raw.hex()}
        self.frames.info(json.dumps(rec))
        self.counts[direction] += 1
        self.recent.append({"t": rec["t"], "d": direction, "s": sid, "n": len(raw),
                            "txt": summarize(direction, body)})
        if body is not None and direction != "C>S" and body[:1] == b"\x00":
            reqs = parse_requests(body) or []
            for r in reqs:
                if r[0] == "w":
                    ev = {"t": rec["t"], "da": "cloud" if direction == "S>C" else "bridge",
                          "addr": r[1], "data": r[2].hex()}
                    self.events.append(ev)
                    log.info("scrittura %s addr=%d data=%s", ev["da"], r[1], ev["data"])

    def apply(self, reqs, blocks):
        for r, blk in zip(reqs, blocks):
            if r[0] == "r" and len(blk) == r[2]:
                self.mem.update(r[1], blk)
            elif r[0] == "w" and blk == b"":
                self.mem.update(r[1], r[2])

    async def handle_station(self, sreader, swriter):
        s = Session(self, sreader, swriter)
        sock = swriter.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # una centralina sparita senza chiudere lascia la vecchia sessione aperta: la nuova la sostituisce
        for old in list(self.sessions.values()):
            if old.peer and s.peer and old.peer[0] == s.peer[0]:
                log.info("s%d: sostituita da una nuova connessione", old.id)
                old.swriter.close()
        self.sessions[s.id] = s
        log.info("s%d: centralina connessa da %s", s.id, s.peer)
        tasks = []
        try:
            if CLOUD:
                try:
                    host = UPSTREAM_HOST
                    try:
                        await asyncio.get_running_loop().getaddrinfo(host, UPSTREAM_PORT)
                    except socket.gaierror:
                        if not UPSTREAM_FALLBACK_IP:
                            raise
                        host = UPSTREAM_FALLBACK_IP
                    s.ureader, s.uwriter = await asyncio.wait_for(
                        asyncio.open_connection(host, UPSTREAM_PORT), 15)
                    log.info("s%d: collegata al cloud %s", s.id, host)
                except Exception as e:  # noqa: BLE001
                    log.error("s%d: cloud non raggiungibile (%s), proseguo senza", s.id, e)
                    s.ureader = s.uwriter = None
            tasks.append(asyncio.create_task(s.sender()))
            if s.uwriter is None:
                tasks.append(asyncio.create_task(self.act_as_cloud(s)))
            loops = [asyncio.create_task(s.station_loop())]
            if s.ureader is not None:
                loops.append(asyncio.create_task(s.cloud_loop()))
            done, pending = await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.exception():
                    log.warning("s%d: %r", s.id, t.exception())
            tasks += list(pending)
        finally:
            s.closed = True
            s.fail_pending()
            for t in tasks:
                t.cancel()
            for w in (swriter, s.uwriter):
                if w is not None:
                    w.close()
            self.sessions.pop(s.id, None)
            if self.active is s:
                self.active = None
            log.info("s%d: chiusa", s.id)

    async def act_as_cloud(self, s):
        """Senza cloud: fa quello che il cloud fa a ogni connessione, poi tiene l'orologio in passo."""
        await asyncio.sleep(2)
        try:
            await s.request([("r", 400, 8)])
            await s.request([("w", 46, bytes.fromhex("0922"))])
            await set_clock(s)
            for frame in FULL_READ:
                await s.request([("r", a, n) for a, n in frame])
            log.info("s%d: lettura completa fatta dal bridge", s.id)
            while True:
                await asyncio.sleep(CLOCK_SYNC)
                await set_clock(s)
        except Exception as e:  # noqa: BLE001
            log.warning("s%d: sessione senza cloud: %s", s.id, e)

    def pick_session(self):
        if self.active and not self.active.closed:
            return self.active
        live = [s for s in self.sessions.values() if not s.closed]
        return max(live, key=lambda s: s.started) if live else None


# ---------------------------------------------------------------- senza cloud

CLOCK_SYNC = float(os.environ.get("CLOCK_SYNC", str(6 * 3600)))
# La lettura completa che il cloud fa a ogni connessione (frame per frame, come lui).
FULL_READ = [
    [(6, 4), (166, 2), (4096, 7), (4112, 6), (4120, 1), (4125, 1), (4128, 14), (4156, 1), (4160, 2),
     (4164, 2), (4168, 2), (4172, 2), (4176, 2), (4180, 1), (4184, 1), (4188, 1), (4190, 1), (4198, 1),
     (4206, 1), (4215, 7), (4224, 138)],
    [(4362, 19), (4392, 1), (4404, 1), (4416, 1), (4428, 1), (4440, 1), (4452, 1), (4464, 1), (4476, 1),
     (4488, 1), (4500, 1), (4512, 1), (4524, 1), (4536, 1), (4548, 1), (4560, 1), (4572, 1), (4584, 1),
     (4596, 1), (4608, 6), (4624, 2), (4776, 1), (4786, 2), (4800, 10), (4814, 12), (4830, 12), (4846, 28),
     (4880, 5), (4896, 32)],
    [(4933, 9), (4943, 7), (4951, 7), (4959, 4), (4965, 13), (4980, 3), (4985, 13), (5000, 3), (5005, 13),
     (5035, 1), (5055, 1), (5075, 1), (5095, 1), (5115, 1), (5121, 28), (5172, 24), (5216, 2), (5219, 3),
     (5224, 8), (5234, 30), (5268, 16), (5285, 4), (5292, 1)],
    [(5293, 25), (5328, 8), (5338, 12), (7936, 16), (8193, 3), (8448, 88), (8544, 72)],
    [(8616, 16), (8640, 88), (8736, 88), (8832, 38)],
    [(8870, 50), (9112, 8), (9208, 8), (9319, 4), (9327, 1), (9472, 156)],
    [(9628, 237)],
    [(9865, 23), (10496, 22), (10528, 22), (10560, 22), (11072, 140)],
    [(11212, 52), (11654, 1), (11662, 1), (11670, 1), (11678, 1), (11686, 1), (11694, 1), (11702, 1),
     (11710, 1)],
]


def clock_bytes(t=None) -> bytes:
    lt = time.localtime(t)
    return bytes([lt.tm_sec, lt.tm_min, lt.tm_hour, lt.tm_mday, lt.tm_mon, lt.tm_year - 2000, lt.tm_wday])


async def set_clock(s):
    data = clock_bytes()
    await s.request([("w", 16, data)])
    log.info("s%d: orologio centralina impostato %s", s.id, data.hex())


# ---------------------------------------------------------------- zone

# Byte +1 dello stato zona (manuale, ZST): bit7 richiesta deumidifica, bit5 secondo stadio, bit4 termostato
# attivo (zona in chiamata), bit3 condensa, bit2 forzatura presente, bit1-0 modo (0 spenta, 1 antigelo, 2, 3).
MODI = {0: "off", 1: "off", 2: "economy", 3: "comfort"}
FORZATURE = {0: "auto", 1: "off", 2: "economy", 3: "comfort"}
ZONA_STATO, ZONA_STATO_LEN = 4224, 12   # blocco di stato letto dal cloud
ZONA_CFG, ZONA_CFG_LEN = 9472, 32       # blocco di configurazione (indirizzi del manuale)


def d10(b: bytes, off: int):
    v = int.from_bytes(b[off:off + 2], "little", signed=True)
    return None if v in (-32767, -32768) else v / 10


def decode_zones(mem: Memory, names: dict):
    zones = []
    for z in range(1, 33):
        st, st_ok, st_ts = mem.get(ZONA_STATO + ZONA_STATO_LEN * (z - 1), ZONA_STATO_LEN)
        cfg, cfg_ok, _ = mem.get(ZONA_CFG + ZONA_CFG_LEN * (z - 1), ZONA_CFG_LEN)
        if not (st_ok and cfg_ok) or cfg[0] >> 4 == 0:
            continue
        timer = cfg[0] >> 4
        zones.append({
            "zona": z,
            "nome": names.get(z) or nome_predefinito(mem, "zone", z, f"Zona {z}"),
            "temperatura": d10(st, 6),
            "umidita": d10(st, 8),
            "rugiada": d10(st, 10),
            "setpoint": d10(st, 2),
            "modo": MODI[st[1] & 0x03],
            "chiamata": bool(st[1] & 0x10),
            "forzatura": FORZATURE.get(cfg[15], f"?{cfg[15]}"),
            "orologio": timer - 7 if timer >= 8 else None,
            "setpoint_estate": {"comfort": d10(cfg, 7), "economy": d10(cfg, 9)},
            "setpoint_inverno": {"comfort": d10(cfg, 11), "economy": d10(cfg, 13)},
            "letto": st_ts,
        })
    return zones


# ---------------------------------------------------------------- orologi (programmazione oraria)

OROLOGIO, OROLOGIO_LEN, FASCE = 8448, 96, 6
GIORNI = ["lunedi", "martedi", "mercoledi", "giovedi", "venerdi", "sabato", "domenica"]
FASCIA_MODI = {1: "off", 2: "economy", 3: "comfort"}
FASCIA_CODICI = {v: k for k, v in FASCIA_MODI.items()}


def decode_timph(v: int):
    p = (v >> 11) & 3
    if p == 0:
        return None
    return {"modo": FASCIA_MODI[p], "ora": f"{(v >> 6) & 31:02d}:{v & 63:02d}"}


def encode_timph(modo: str, ora: str) -> int:
    h, m = (int(x) for x in ora.split(":"))
    if modo not in FASCIA_CODICI or not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"fascia non valida: {modo} {ora}")
    return FASCIA_CODICI[modo] << 11 | h << 6 | m


# Tabella dei nomi in centralina: 16 byte ASCII (riempiti di zeri) per i codici descrizione 192..255.
# Le zone (+20), gli orologi (+85) e i deum (+7) puntano a una voce col loro codice descrittivo.
NOMI, NOMI_LEN, NOMI_PRIMO = 32768, 16, 192
DEUM_STATO, DEUM_CFG = 4896, 11648   # blocchi da 8 byte per deumidificatore


def nome_tabella(mem, code):
    """Nome della voce `code` della tabella, None se non letta, vuota o fuori tabella."""
    if not NOMI_PRIMO <= code <= 255:
        return None
    raw, ok, _ = mem.get(NOMI + NOMI_LEN * (code - NOMI_PRIMO), NOMI_LEN)
    if not ok or raw[0] in (0, 0xFF):
        return None
    return raw.split(b"\0", 1)[0].decode("latin-1").strip() or None


def codici_nome(mem):
    """{(tipo, n): codice} per zone abilitate, orologi e deum, letti dalla config."""
    out = {}
    for z in range(1, 33):
        cf, ok, _ = mem.get(ZONA_CFG + ZONA_CFG_LEN * (z - 1), ZONA_CFG_LEN)
        if ok and cf[0] >> 4:
            out[("zone", z)] = cf[20]
    for k in range(1, 9):
        c, ok, _ = mem.get(OROLOGIO + OROLOGIO_LEN * (k - 1) + 85, 1)
        if ok:
            out[("orologi", k)] = c[0]
    for d in range(1, 9):
        c, ok, _ = mem.get(DEUM_CFG + 8 * (d - 1) + 7, 1)
        if ok:
            out[("deum", d)] = c[0]
    return out


def codice_nome(mem, kind, n):
    """Codice descrittivo di una zona, di un orologio o di un deum; None se non ancora letto."""
    addr = {"zone": ZONA_CFG + ZONA_CFG_LEN * (n - 1) + 20,
            "orologi": OROLOGIO + OROLOGIO_LEN * (n - 1) + 85,
            "deum": DEUM_CFG + 8 * (n - 1) + 7}[kind]
    c, ok, _ = mem.get(addr, 1)
    return c[0] if ok else None


def nome_predefinito(mem, kind, n, default):
    code = codice_nome(mem, kind, n)
    return (nome_tabella(mem, code) if code is not None else None) or default


def orologio_abilitato(mem, k):
    """Codice descrittivo 0 = orologio non usato (il cloud non lo elenca)."""
    return bool(codice_nome(mem, "orologi", k))


def load_names(kind):
    try:
        with open(os.path.join(DATA_DIR, "zone.json")) as f:
            j = json.load(f)
    except (FileNotFoundError, ValueError):
        return {}
    j = j.get(kind, {}) if kind == "orologi" else {k: v for k, v in j.items() if k.isdigit()}
    return {int(k): v for k, v in j.items()}


def decode_clocks(mem: Memory, names: dict):
    out = []
    for k in range(1, 9):
        raw, ok, ts = mem.get(OROLOGIO + OROLOGIO_LEN * (k - 1), 7 * FASCE * 2)
        if not ok:
            continue
        giorni = {}
        for d, g in enumerate(GIORNI):
            fasce = []
            for f in range(FASCE):
                v = int.from_bytes(raw[(d * FASCE + f) * 2:(d * FASCE + f) * 2 + 2], "little")
                x = decode_timph(v)
                if x:
                    fasce.append(x)
            giorni[g] = sorted(fasce, key=lambda x: x["ora"])
        out.append({"orologio": k, "nome": names.get(k) or nome_predefinito(mem, "orologi", k, f"Orologio {k}"),
                    "abilitato": orologio_abilitato(mem, k), "giorni": giorni, "letto": ts})
    return out


# ---------------------------------------------------------------- API compatibile col cloud s5a.eu
# Stesse risorse e stesso JSON di https://api.s5a.eu/api/v1/stations, ricavati dalla memoria della
# centralina; i nomi e i parametri che la centralina non conserva stanno in data/zone.json.

GIORNI_CLOUD = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
MODI_ZONA_CLOUD = {0: "OFF", 1: "OFF", 2: "ECONOMY", 3: "COMFORT"}
OVERRIDE_DEUM = {"AUTO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
GLOBALI_DEFAULT = {
    "zone_deicing_setpoint": "5.0", "global_zset_min_summer": "15.0", "global_zset_max_summer": "30.0",
    "global_zset_min_winter": "10.0", "global_zset_max_winter": "30.0",
    "global_rh_set_min": "45.0", "global_rh_set_max": "80.0",
}


def load_cfg():
    try:
        with open(os.path.join(DATA_DIR, "zone.json")) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def f1(v):
    return "N/C" if v is None else f"{v:.1f}"


class CloudView:
    """Costruisce le risposte del cloud a partire dalla memoria."""

    def __init__(self, bridge):
        self.bridge, self.mem = bridge, bridge.mem
        self.cfg = load_cfg()
        self.sid = self.cfg.get("stazione", {}).get("id", "LOCAL")

    def href(self, kind, n):
        return f"/api/v1/stations/{self.sid}/{kind}/{n}"

    def stations(self):
        return [{"statid": self.sid, "href": f"/api/v1/stations/{self.sid}",
                 "href_zones": f"/api/v1/stations/{self.sid}/zones",
                 "href_timers": f"/api/v1/stations/{self.sid}/timers",
                 "descr": self.cfg.get("stazione", {}).get("descrizione", "Alterego"),
                 "custid": "LOCAL", "current_user_read_level": 1, "current_user_write_level": 1}]

    def zones(self):
        out = []
        for z in range(1, 33):
            st, st_ok, _ = self.mem.get(ZONA_STATO + ZONA_STATO_LEN * (z - 1), ZONA_STATO_LEN)
            cf, cf_ok, _ = self.mem.get(ZONA_CFG + ZONA_CFG_LEN * (z - 1), ZONA_CFG_LEN)
            if not (st_ok and cf_ok) or cf[0] >> 4 == 0:
                out.append({"id": f"Z{z}", "status": {"enabled": 0}, "params": []})
                continue
            forcing = FORZATURE.get(cf[15], "AUTO").upper()
            mode = "FORCED OFF" if forcing == "OFF" else MODI_ZONA_CLOUD[st[1] & 0x03]
            timer = cf[0] >> 4
            out.append({"id": f"Z{z}", "status": {
                "user_visible": True, "type": "T+RH" if st[0] == 2 else "T", "enabled": 1,
                "current_mode": mode, "zone_output": "ON" if st[1] & 0x10 else "OFF",
                "require_dehumidification": "ON" if st[1] & 0x80 else "OFF",
                "dew_condition": "ON" if st[1] & 0x08 else "OFF",
                "current_setpoint": f1(d10(st, 2)), "temperature": f1(d10(st, 6)),
                "humidity": f1(d10(st, 8)), "dewpoint": f1(d10(st, 10)),
                "forcing_options": ["AUTO", "OFF", "ECONOMY", "COMFORT"],
                "description": str(self.cfg.get(str(z)) or nome_tabella(self.mem, cf[20]) or f"Zona {z}"),
                "dehumidification_active": "OFF",
            }, "params": {
                "href_timer": self.href("timers", timer - 7 if timer >= 8 else 0),
                "href_deum": self.href("deums", cf[6] & 0x0F),
                "href_integ": self.href("deums", cf[6] >> 4),
                "setpoint_comfort_summer": f1(d10(cf, 7)), "setpoint_economy_summer": f1(d10(cf, 9)),
                "setpoint_comfort_winter": f1(d10(cf, 11)), "setpoint_economy_winter": f1(d10(cf, 13)),
                "forcing": forcing, "setpoint_humidity": f1(d10(cf, 18)), "force_comfort_chn": "0",
                "href_linked_zone": self.href("zones", 1),
            }})
        return out

    def globale(self):
        en, en_ok, _ = self.mem.get(4096, 3)
        cfg_g, g_ok, _ = self.mem.get(8193, 2)
        s = self.bridge.pick_session()
        last = s.last_station_frame if s else 0
        season = "SUMMER" if en_ok and en[1] == 1 else "WINTER"
        return {"data": {"id": "global", "status": {
            "outside_temp": f1(d10(en, 2)) if en_ok else "N/C", "dhw_temp": "N/C",
            "last_connection_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(last)) if last else "",
            "last_connection": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "",
            "global_status": "ON" if en_ok and en[0] == 1 else "OFF",
            "global_season": season, "user_can_set_season": "YES",
        }, "params": {
            "global_enable": "ON" if g_ok and cfg_g[0] == 1 else "OFF",
            "global_set_season": ("SUMMER" if cfg_g[1] == 1 else "WINTER") if g_ok else season,
            **GLOBALI_DEFAULT, **self.cfg.get("globali", {}),
        }, "alarms": []}}

    def deums(self):
        """Stato (DST) e richieste (DRC) a 4896+8(d-1), config a 11648+8(d-1).

        DST: bit7 rinnovo, bit6/5/4 velocita' alta/media/bassa, bit2 integrazione, bit0 deumidifica.
        Le percentuali delle velocita' non sono in memoria: stanno in zone.json, prese dal cloud.
        In solo rinnovo le velocita' sono economy/comfort/boost, con deumidifica o integrazione bassa/media/alta.
        """
        out = []
        for k, info in sorted(self.cfg.get("deum", {}).items(), key=lambda x: int(x[0])):
            d = int(k)
            st, st_ok, _ = self.mem.get(DEUM_STATO + 8 * (d - 1), 8)
            cf, cf_ok, _ = self.mem.get(DEUM_CFG + 8 * (d - 1), 8)
            vel = {**{f"vent_speed_{x}": "0" for x in ("low", "medium", "high", "boost", "economy", "comfort")},
                   **{kk: str(v) for kk, v in info.get("velocita", {}).items()}}
            status = {"user_visible": bool(info.get("visibile")), "enabled": 1,
                      "description": info.get("nome") or (nome_tabella(self.mem, cf[7]) if cf_ok else None) or ""}
            if st_ok:
                dst = st[1]
                level = "HIGH" if dst & 0x40 else "MEDIUM" if dst & 0x20 else "LOW" if dst & 0x10 else "OFF"
                deum_or_integ = dst & 0x05
                key = {"LOW": "low", "MEDIUM": "medium", "HIGH": "high"} if deum_or_integ else \
                      {"LOW": "economy", "MEDIUM": "comfort", "HIGH": "boost"}
                status.update({
                    "current_speed_mode": level,
                    "renewal_active": "ON" if dst & 0x80 else "OFF",
                    "dehumidification_active": "ON" if dst & 0x01 else "OFF",
                    "integration_active": "ON" if dst & 0x04 else "OFF",
                    "current_speed_value": vel.get(f"vent_speed_{key[level]}", "0") if level != "OFF" else "0",
                    "vmc_functions_active": "ON" if dst & 0x80 else "OFF",
                })
            else:
                status.update({x: "N/C" for x in ("current_speed_mode", "renewal_active", "dehumidification_active",
                                                  "integration_active", "current_speed_value", "vmc_functions_active")})
            params = {"boost_timer": str(int.from_bytes(st[3:5], "little")) if st_ok else "0", **vel,
                      "user_override": {v: n for n, v in OVERRIDE_DEUM.items()}.get(cf[6], "AUTO") if cf_ok else "AUTO"}
            if cf_ok and cf[4] >> 4 >= 8:
                params["href_timer"] = self.href("timers", (cf[4] >> 4) - 7)
            out.append({"id": f"D{d}", "status": status, "params": params})
        return out

    def timers(self):
        names = self.cfg.get("orologi", {})
        lt = time.localtime()
        now_d, now_m = lt.tm_wday, lt.tm_hour * 60 + lt.tm_min
        out = []
        for k in range(1, 9):
            raw, ok, _ = self.mem.get(OROLOGIO + OROLOGIO_LEN * (k - 1), 7 * FASCE * 2)
            if not ok or not orologio_abilitato(self.mem, k):
                continue   # come il cloud: solo gli orologi abilitati
            params, current = {}, None
            # modo attuale: l'ultima transizione passata, cercando all'indietro fino a una settimana
            events = []
            for d in range(7):
                for f in range(FASCE):
                    v = int.from_bytes(raw[(d * FASCE + f) * 2:(d * FASCE + f) * 2 + 2], "little")
                    x = decode_timph(v)
                    params[f"S_{GIORNI_CLOUD[d]}_{f}"] = f"{x['modo'].upper()} {x['ora']}" if x else "N/U"
                    if x:
                        events.append((d * 1440 + (v >> 6 & 31) * 60 + (v & 63), x["modo"].upper()))
            if events:
                nowk = now_d * 1440 + now_m
                past = [e for e in events if e[0] <= nowk] or events
                current = max(past, key=lambda e: e[0])[1]
            fz, fz_ok, _ = self.mem.get(OROLOGIO + OROLOGIO_LEN * (k - 1) + 84, 1)
            params["forcing"] = FORZATURE.get(fz[0], "auto").upper() if fz_ok else "AUTO"
            out.append({"id": f"T{k}", "status": {"user_visible": True, "enabled": 1,
                                                    "current_mode": current or "OFF",
                                                    "description": names.get(str(k)) or nome_predefinito(
                                                        self.mem, "orologi", k, f"Orologio {k}")},
                        "params": params})
        return out


# ---------------------------------------------------------------- HTTP

COOKIE = "alterego_session"
PUBLIC_PATHS = {"/login", "/healthz", "/manifest.webmanifest", "/icon.svg"}
PROXY_NETS = ("172.", "127.")   # Traefik e loopback: solo da li' vale X-Forwarded-For


class Auth:
    """Accesso con utente e password: cookie di sessione firmato, HTTP Basic o Bearer API_TOKEN."""

    MAX_FAILS, LOCK_SECONDS = 8, 300

    def __init__(self, data_dir):
        self.fails: dict[str, list] = {}   # ip -> [tentativi falliti, bloccato fino a]
        path = os.path.join(data_dir, "session.key")
        try:
            with open(path, "rb") as f:
                self.key = f.read()
        except FileNotFoundError:
            self.key = b""
        if len(self.key) != 32:
            self.key = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(self.key)

    @staticmethod
    def configured():
        return bool(WEB_USER and WEB_PASSWORD)

    @staticmethod
    def check_password(user, password):
        ok_u = hmac.compare_digest(user.encode(), WEB_USER.encode())
        ok_p = hmac.compare_digest(password.encode(), WEB_PASSWORD.encode())
        return ok_u and ok_p

    def _sign(self, user, exp):
        # la password entra nella firma: cambiarla chiude tutte le sessioni aperte
        msg = f"{user}|{exp}|{WEB_PASSWORD}".encode()
        return hmac.new(self.key, msg, hashlib.sha256).hexdigest()

    def make_cookie(self):
        exp = int(time.time() + SESSION_DAYS * 86400)
        return f"{exp}.{self._sign(WEB_USER, exp)}"

    def cookie_valid(self, value):
        try:
            exp, sig = value.split(".", 1)
            return int(exp) > time.time() and hmac.compare_digest(sig, self._sign(WEB_USER, int(exp)))
        except (ValueError, AttributeError, TypeError):   # TypeError: firma non ASCII
            return False

    def authorized(self, request):
        if self.cookie_valid(request.cookies.get(COOKIE)):
            return True
        header = request.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                user, _, password = base64.b64decode(header[6:]).decode().partition(":")
            except (ValueError, UnicodeDecodeError):
                return False
            return self.login_attempt(request, user, password)
        if API_TOKEN and header.startswith("Bearer "):
            return hmac.compare_digest(header[7:].encode(), API_TOKEN.encode())
        return False

    @staticmethod
    def client_ip(request):
        ip = request.remote or "?"
        fwd = request.headers.get("X-Forwarded-For")
        if fwd and ip.startswith(PROXY_NETS):
            ip = fwd.split(",")[-1].strip()
        return ip

    def locked(self, request):
        f = self.fails.get(self.client_ip(request))
        return bool(f and f[1] > time.time())

    def login_attempt(self, request, user, password):
        """Verifica le credenziali contando i fallimenti per indirizzo."""
        ip = self.client_ip(request)
        if self.locked(request):
            return False
        if self.check_password(user, password):
            self.fails.pop(ip, None)
            return True
        f = self.fails.setdefault(ip, [0, 0.0])
        f[0] += 1
        if f[0] >= self.MAX_FAILS:
            f[0], f[1] = 0, time.time() + self.LOCK_SECONDS
            log.warning("accesso: troppi tentativi falliti da %s, bloccato per %d s", ip, self.LOCK_SECONDS)
        if len(self.fails) > 1000:
            self.fails.clear()
        return False


def make_middlewares(auth: Auth):
    @web.middleware
    async def errors(request, handler):
        """Input sbagliato = 400, centralina assente = 503: mai un 500 per un parametro mancante."""
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
            raise web.HTTPBadRequest(text=f"richiesta non valida: {e}")
        except ConnectionError as e:
            raise web.HTTPServiceUnavailable(text=str(e))
        except TimeoutError as e:
            raise web.HTTPGatewayTimeout(text=str(e) or "la centralina non ha risposto")

    @web.middleware
    async def security(request, handler):
        if WEB_AUTH and request.path not in PUBLIC_PATHS:
            if not auth.configured():
                raise web.HTTPServiceUnavailable(text="imposta WEB_USER e WEB_PASSWORD nel compose")
            if not auth.authorized(request):
                if request.method == "GET" and not request.path.startswith("/api/"):
                    raise web.HTTPFound("/login")
                raise web.HTTPUnauthorized(text="accesso richiesto")
        if request.method == "POST":
            # un'altra pagina non puo' far partire comandi col cookie di chi e' collegato
            origin = request.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != request.headers.get("Host", ""):
                raise web.HTTPForbidden(text="origine non ammessa")
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    return [security, errors]


def make_app(bridge: Bridge):
    routes = web.RouteTableDef()
    auth = Auth(DATA_DIR)

    def static(name, content_type=None):
        headers = {"Cache-Control": "no-cache"}
        if content_type:
            headers["Content-Type"] = content_type
        return web.FileResponse(os.path.join(WEB_DIR, name), headers=headers)

    @routes.get("/healthz")
    async def healthz(request):
        return web.json_response({"ok": True, "centralina": bridge.pick_session() is not None})

    @routes.get("/login")
    async def login_page(request):
        if not WEB_AUTH or auth.authorized(request):
            raise web.HTTPFound("/")
        return static("login.html")

    @routes.post("/login")
    async def login(request):
        if not auth.configured():
            raise web.HTTPServiceUnavailable(text="imposta WEB_USER e WEB_PASSWORD nel compose")
        j = await request.json()
        if auth.locked(request):
            raise web.HTTPTooManyRequests(text="troppi tentativi: riprova tra qualche minuto")
        if not auth.login_attempt(request, str(j.get("utente", "")), str(j.get("password", ""))):
            await asyncio.sleep(1)
            raise web.HTTPUnauthorized(text="utente o password errati")
        resp = web.json_response({"ok": True})
        secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
        resp.set_cookie(COOKIE, auth.make_cookie(), max_age=int(SESSION_DAYS * 86400), httponly=True,
                        samesite="Strict", secure=secure, path="/")
        return resp

    @routes.post("/logout")
    async def logout(request):
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    @routes.get("/manifest.webmanifest")
    async def manifest(request):
        return static("manifest.webmanifest", "application/manifest+json")

    @routes.get("/icon.svg")
    async def icon(request):
        return static("icon.svg")

    @routes.get("/api/status")
    async def status(request):
        mem = bridge.mem
        clock = None
        raw, ok, ts = mem.get(16, 7)
        if ok:
            sec, mi, h, d, mo, y, wd = raw
            clock = {"text": f"{d:02d}/{mo:02d}/{2000 + y} {h:02d}:{mi:02d}:{sec:02d}", "at": ts}
        def byte(a):
            v, k, t = mem.get(a, 1)
            return {"v": v[0], "at": t} if k else None
        return web.json_response({
            "now": time.time(),
            "uptime": time.time() - bridge.started,
            "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
            "counts": bridge.counts,
            "recent": list(bridge.recent)[-40:][::-1],
            "values": {"abilitazione": byte(4096), "stagione": byte(4097), "orologio": clock,
                       "esterna": d10(*mem.get(4098, 2)[:1], 0) if mem.get(4098, 2)[1] else None},
            "zone": decode_zones(mem, load_names("zone")),
            "orologi": decode_clocks(mem, load_names("orologi")),
            "deum": [d for d in CloudView(bridge).deums() if d["status"]["user_visible"]],
            "auth": WEB_AUTH,
            "cloud": CLOUD,
            "active": bridge.active.id if bridge.active else None,
            "sessions": [s.info() for s in bridge.sessions.values()],
            "known_bytes": sum(bridge.mem.known),
            "writes": list(bridge.events)[-20:],
        })

    @routes.get("/api/zone")
    async def zone(request):
        return web.json_response(decode_zones(bridge.mem, load_names("zone")))

    @routes.get("/api/orologi")
    async def orologi(request):
        return web.json_response(decode_clocks(bridge.mem, load_names("orologi")))

    @routes.get("/api/mem")
    async def mem(request):
        addr, n = int(request.query["addr"]), int(request.query.get("n", "1"))
        if not 0 < n <= 4096 or not 0 <= addr <= 65536 - n:
            raise web.HTTPBadRequest(text="addr/n fuori intervallo")
        data, known, oldest = bridge.mem.get(addr, n)
        return web.json_response({"addr": addr, "n": n, "data": data.hex(),
                                  "complete": known, "oldest": oldest})

    async def run(reqs):
        s = bridge.pick_session()
        if s is None:
            raise web.HTTPServiceUnavailable(text="centralina non connessa")
        for r in reqs:
            n = r[2] if r[0] == "r" else len(r[2])
            if not (0 <= r[1] and 0 < n <= 255 and r[1] + n <= 65536):
                raise web.HTTPBadRequest(text=f"indirizzo o lunghezza fuori intervallo: {r[1]} x {n}")
        try:
            return await asyncio.wait_for(s.request(reqs), CLOUD_TIMEOUT + LOCAL_TIMEOUT + 5)
        except (TimeoutError, asyncio.TimeoutError) as e:
            raise web.HTTPGatewayTimeout(text=str(e) or "la centralina non ha risposto")
        except ValueError as e:   # risposta della centralina non interpretabile
            raise web.HTTPBadGateway(text=str(e))

    @routes.post("/api/read")
    async def read(request):
        j = await request.json()
        addr, n = int(j["addr"]), int(j.get("n", 1))
        if not 0 < n <= 240:
            raise web.HTTPBadRequest(text="n tra 1 e 240")
        blocks = await run([("r", addr, n)])
        return web.json_response({"addr": addr, "data": blocks[0].hex()})

    @routes.post("/api/write")
    async def write(request):
        j = await request.json()
        addr = int(j["addr"])
        if "d10" in j:
            data = int(round(float(j["d10"]) * 10)).to_bytes(2, "little", signed=True)
        elif "u16" in j:
            data = int(j["u16"]).to_bytes(2, "little")
        elif "u8" in j:
            data = bytes([int(j["u8"])])
        else:
            data = bytes.fromhex(j["data"])
        if not 0 < len(data) <= 32:
            raise web.HTTPBadRequest(text="da 1 a 32 byte")
        await run([("w", addr, data)])
        back = await run([("r", addr, len(data))])
        return web.json_response({"addr": addr, "written": data.hex(), "readback": back[0].hex(),
                                  "ok": back[0] == data})

    combined = {"ok": True}   # scrittura + rilettura nello stesso frame, se la centralina lo accetta

    async def write_verified(addr, data, extra=()):
        """Scrive e rilegge per verifica; poi, in un frame a parte, fa le letture extra.

        Le letture extra (lo stato della zona: setpoint attivo, modo) non vanno nel frame
        della scrittura: li' la centralina risponde ancora col valore di prima, che restava
        nella copia del bridge fino al poll successivo (misurato il 21/12/2026). Nel frame
        dopo il valore e' gia' ricalcolato.
        """
        back = None
        if combined["ok"]:
            try:
                blocks = await run([("w", addr, data), ("r", addr, len(data))])
                back = blocks[1]
            except (web.HTTPGatewayTimeout, web.HTTPBadGateway) as e:
                log.warning("scrittura+lettura in un frame non accettata (%s): passo a frame separati", e.text)
                combined["ok"] = False
        if back is None:
            await run([("w", addr, data)])
            back = (await run([("r", addr, len(data))]))[0]
        if back != data:
            raise web.HTTPBadGateway(text=f"rilettura diversa: scritto {data.hex()}, letto {back.hex()}")
        log.info("comando: addr=%d data=%s ok", addr, data.hex())
        if extra:
            await run(list(extra))

    @routes.post("/api/zona/{z}")
    async def zona_cmd(request):
        z = int(request.match_info["z"])
        if not 1 <= z <= 32:
            raise web.HTTPBadRequest(text="zona tra 1 e 32")
        j = await request.json()
        base = ZONA_CFG + ZONA_CFG_LEN * (z - 1)
        stato = [("r", ZONA_STATO + ZONA_STATO_LEN * (z - 1), ZONA_STATO_LEN)]
        writes = []
        if "forzatura" in j:
            codes = {v: k for k, v in FORZATURE.items()}
            if j["forzatura"] not in codes:
                raise web.HTTPBadRequest(text="forzatura: auto, off, economy, comfort")
            writes.append((base + 15, bytes([codes[j["forzatura"]]])))
        if "setpoint" in j:
            sp = j["setpoint"]
            off = {("estate", "comfort"): 7, ("estate", "economy"): 9,
                   ("inverno", "comfort"): 11, ("inverno", "economy"): 13}.get((sp.get("stagione"), sp.get("livello")))
            v = float(sp.get("valore", "nan"))
            if off is None or not 5.0 <= v <= 35.0:
                raise web.HTTPBadRequest(text="setpoint: stagione estate/inverno, livello comfort/economy, valore 5-35")
            writes.append((base + off, int(round(v * 10)).to_bytes(2, "little", signed=True)))
        # dopo l'ultima scrittura si rilegge lo stato della zona (setpoint attivo, modo)
        for i, (a, d) in enumerate(writes):
            await write_verified(a, d, stato if i == len(writes) - 1 else ())
        if not writes:
            await run(stato)
        zs = [x for x in decode_zones(bridge.mem, load_names("zone")) if x["zona"] == z]
        return web.json_response(zs[0] if zs else {})

    @routes.post("/api/orologio/{k}")
    async def orologio_cmd(request):
        """{"giorni": ["lunedi", ...], "fasce": [{"modo": "comfort", "ora": "10:00"}, ...]} (max 6 fasce)."""
        k = int(request.match_info["k"])
        if not 1 <= k <= 8:
            raise web.HTTPBadRequest(text="orologio tra 1 e 8")
        j = await request.json()
        giorni = j.get("giorni", [])
        fasce = j.get("fasce", [])
        if not giorni or any(g not in GIORNI for g in giorni) or len(fasce) > FASCE:
            raise web.HTTPBadRequest(text=f"giorni tra {GIORNI}, al massimo {FASCE} fasce")
        try:
            vals = [encode_timph(f["modo"], f["ora"]) for f in fasce]
        except (KeyError, ValueError) as e:
            raise web.HTTPBadRequest(text=str(e))
        vals = sorted(vals, key=lambda v: ((v >> 6) & 31, v & 63))
        data = b"".join(v.to_bytes(2, "little") for v in vals) + b"\x00\x00" * (FASCE - len(vals))
        for g in giorni:
            await write_verified(OROLOGIO + OROLOGIO_LEN * (k - 1) + GIORNI.index(g) * FASCE * 2, data)
        await run([("r", OROLOGIO + OROLOGIO_LEN * (k - 1), 7 * FASCE * 2)])
        return web.json_response([c for c in decode_clocks(bridge.mem, load_names("orologi")) if c["orologio"] == k])

    @routes.post("/api/nomi")
    async def nomi(request):
        """{"zone": {"7": "Camera ospiti"}, "orologi": {"1": "Giorno"}}; nome vuoto = torna al nome della centralina.

        Il nome va nella tabella della centralina (lo vedono pannello touch e cloud) se e' ASCII, al massimo
        16 caratteri e la voce non e' condivisa con altre entita'; altrimenti resta solo nel bridge.
        """
        j = await request.json()
        path = os.path.join(DATA_DIR, "zone.json")
        try:
            with open(path) as f:
                cur = json.load(f)
        except FileNotFoundError:
            cur = {}
        except ValueError as e:
            # il file e' scritto a mano: riscriverlo da capo perderebbe id della stazione, deum e nomi
            raise web.HTTPConflict(text=f"zone.json non e' un JSON valido, va corretto prima: {e}")
        richieste = []
        for kind, top in (("zone", 32), ("orologi", 8)):
            for k, v in (j.get(kind) or {}).items():
                if not (str(k).isdigit() and 1 <= int(k) <= top):
                    raise web.HTTPBadRequest(text=f"{kind} {k} non valido")
                richieste.append((kind, int(k), str(v).strip()[:40]))
        codici = codici_nome(bridge.mem)
        uso = {}
        for c in codici.values():
            uso[c] = uso.get(c, 0) + 1
        esito = {}
        for kind, n, v in richieste:
            local = cur if kind == "zone" else cur.setdefault("orologi", {})
            if not v:
                local.pop(str(n), None)
                esito[f"{kind}/{n}"] = "nome della centralina"
                continue
            code = codici.get((kind, n))
            motivo = None
            if code is None or not NOMI_PRIMO <= code <= 255:
                motivo = "nessuna voce modificabile in centralina"
            elif uso.get(code, 0) > 1:
                motivo = "voce condivisa con altre entita'"
            elif len(v) > NOMI_LEN or not all(32 <= ord(ch) < 127 for ch in v):
                motivo = "solo ASCII, al massimo 16 caratteri"
            if motivo is None and bridge.pick_session() is None:
                motivo = "centralina non connessa"
            if motivo is None:
                try:
                    await write_verified(NOMI + NOMI_LEN * (code - NOMI_PRIMO), v.encode().ljust(NOMI_LEN, b"\0"))
                except web.HTTPException as e:
                    motivo = f"scrittura fallita: {e.text}"
            if motivo is None:
                local.pop(str(n), None)
                esito[f"{kind}/{n}"] = "centralina"
            else:
                local[str(n)] = v
                esito[f"{kind}/{n}"] = f"solo bridge ({motivo})"
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return web.json_response({**cur, "esito": esito})

    @routes.post("/api/orologio-centralina")
    async def clock_cmd(request):
        s = bridge.pick_session()
        if s is None:
            raise web.HTTPServiceUnavailable(text="centralina non connessa")
        await set_clock(s)
        return web.json_response({"ok": True})

    # ------------------------------------------------ API compatibile col cloud
    @routes.get("/api/v1/stations")
    async def v1_stations(request):
        return web.json_response(CloudView(bridge).stations())

    @routes.get("/api/v1/stations/{sid}/{res}")
    async def v1_get(request):
        v = CloudView(bridge)
        res = request.match_info["res"]
        fn = {"zones": v.zones, "global": v.globale, "deums": v.deums, "timers": v.timers}.get(res)
        if fn is None:
            raise web.HTTPNotFound(text=res)
        if bridge.pick_session() is None:
            raise web.HTTPServiceUnavailable(text="centralina non connessa")
        return web.json_response(fn())

    async def v1_write(res, n, data):
        """Traduce i parametri del cloud in scritture; risponde {"param": "OK,VALORE"} come il cloud."""
        result, writes, after = {}, [], []
        cfg = load_cfg()
        lim = {**GLOBALI_DEFAULT, **cfg.get("globali", {})}

        def bad(k, why):
            result[k] = f"ERROR,{why}"

        for k, val in data.items():
            sval = str(val).strip().upper()
            if res == "global" and k == "global_set_season" and sval in ("WINTER", "SUMMER"):
                writes.append((8194, bytes([1 if sval == "SUMMER" else 0]), k, sval))
                after = [("r", 4096, 7)]
            elif res == "global" and k == "global_enable" and sval in ("ON", "OFF"):
                writes.append((8193, bytes([1 if sval == "ON" else 0]), k, sval))
                after = [("r", 4096, 7)]
            elif res == "zones" and 1 <= n <= 32:
                base = ZONA_CFG + ZONA_CFG_LEN * (n - 1)
                after = [("r", ZONA_STATO + ZONA_STATO_LEN * (n - 1), ZONA_STATO_LEN)]
                offs = {"setpoint_comfort_summer": 7, "setpoint_economy_summer": 9,
                        "setpoint_comfort_winter": 11, "setpoint_economy_winter": 13, "setpoint_humidity": 18}
                if k == "forcing" and sval in ("AUTO", "OFF", "ECONOMY", "COMFORT"):
                    code = {v.upper(): c for c, v in FORZATURE.items()}[sval]
                    writes.append((base + 15, bytes([code]), k, sval))
                elif k in offs:
                    try:
                        x = float(val)
                    except (TypeError, ValueError):
                        bad(k, "valore")
                        continue
                    if k == "setpoint_humidity":
                        lo, hi = float(lim["global_rh_set_min"]), float(lim["global_rh_set_max"])
                    else:
                        season = "summer" if "summer" in k else "winter"
                        lo, hi = float(lim[f"global_zset_min_{season}"]), float(lim[f"global_zset_max_{season}"])
                    if not lo <= x <= hi:
                        bad(k, f"fuori {lo}-{hi}")
                        continue
                    writes.append((base + offs[k], int(round(x * 10)).to_bytes(2, "little", signed=True), k, f"{x:.1f}"))
                else:
                    bad(k, "non supportato")
            elif res == "deums" and 1 <= n <= 8:
                if k == "user_override" and sval in OVERRIDE_DEUM:
                    writes.append((DEUM_CFG + 6 + 8 * (n - 1), bytes([OVERRIDE_DEUM[sval]]), k, sval))
                else:
                    bad(k, "non supportato")
            elif res == "timers" and 1 <= n <= 8 and k == "forcing" and sval in ("AUTO", "OFF", "ECONOMY", "COMFORT"):
                code = {v.upper(): c for c, v in FORZATURE.items()}[sval]
                writes.append((OROLOGIO + OROLOGIO_LEN * (n - 1) + 84, bytes([code]), k, sval))
            elif res == "timers" and 1 <= n <= 8 and k.startswith("S_"):
                try:
                    _, day, slot = k.split("_")
                    d, f = GIORNI_CLOUD.index(day), int(slot)
                    if not 0 <= f < FASCE:
                        raise ValueError
                    if sval == "N/U":
                        v = 0
                    else:
                        modo, ora = sval.split()
                        v = encode_timph(modo.lower(), ora)
                except ValueError:
                    bad(k, "fascia")
                    continue
                writes.append((OROLOGIO + OROLOGIO_LEN * (n - 1) + (d * FASCE + f) * 2, v.to_bytes(2, "little"), k, sval))
            else:
                bad(k, "non supportato")
        for i, (addr, payload, k, shown) in enumerate(writes):
            await write_verified(addr, payload, after if i == len(writes) - 1 else ())
            result[k] = f"OK,{shown}"
        return result

    @routes.post("/api/v1/stations/{sid}/{res}")
    async def v1_post_global(request):
        if request.match_info["res"] != "global":
            raise web.HTTPNotFound()
        return web.json_response(await v1_write("global", 0, await request.json()))

    @routes.post("/api/v1/stations/{sid}/{res}/{n}")
    async def v1_post_item(request):
        res, n = request.match_info["res"], int(request.match_info["n"])
        if res not in ("zones", "deums", "timers"):
            raise web.HTTPNotFound()
        return web.json_response(await v1_write(res, n, await request.json()))

    @routes.get("/")
    async def index(request):
        return static("index.html")

    app = web.Application(middlewares=make_middlewares(auth), client_max_size=64 * 1024)
    app.add_routes(routes)
    return app


async def poller(bridge):
    """Rilegge ogni POLL_INTERVAL lo stato generale e quello delle zone."""
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        s = bridge.pick_session()
        if s is None or time.time() - s.started < 60:
            continue  # lascia finire al cloud la lettura completa iniziale
        try:
            # risposta massima della centralina ~250 byte: deum in un frame a parte
            await s.request([("r", 4096, 7), ("r", ZONA_STATO, 13 * ZONA_STATO_LEN)])
            await s.request([("r", DEUM_STATO, 64), ("r", DEUM_CFG, 64)])
            if not bridge.mem.get(NOMI, NOMI_LEN * 64)[1]:
                for a in range(NOMI, NOMI + NOMI_LEN * 64, 128):
                    await s.request([("r", a, 128)])
        except Exception as e:  # noqa: BLE001
            log.warning("poll fallito: %s", e)


async def saver(bridge):
    while True:
        await asyncio.sleep(60)
        try:
            bridge.mem.save()
        except OSError as e:
            log.error("salvataggio memoria: %s", e)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bridge = Bridge()
    server = await asyncio.start_server(bridge.handle_station, "0.0.0.0", LISTEN_PORT)
    runner = web.AppRunner(make_app(bridge))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", HTTP_PORT).start()
    log.info("in ascolto su :%d (centralina) e :%d (API), cloud=%s", LISTEN_PORT, HTTP_PORT, CLOUD)
    if not WEB_AUTH:
        log.warning("WEB_AUTH=off: pagina e API sono aperte a chiunque raggiunga la porta %d", HTTP_PORT)
    elif not (WEB_USER and WEB_PASSWORD):
        log.error("WEB_USER/WEB_PASSWORD non impostati: pagina e API rispondono 503 finche' mancano")
    asyncio.create_task(saver(bridge))
    if POLL_INTERVAL > 0:
        asyncio.create_task(poller(bridge))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
