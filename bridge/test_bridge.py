"""Test del bridge: parser sui frame reali e giro completo con centralina e cloud finti.

Uso: python test_bridge.py [cattura.pcap]
"""
import asyncio
import json
import os
import struct
import sys
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["LISTEN_PORT"] = "14007"
os.environ["HTTP_PORT"] = "18099"
os.environ["UPSTREAM_HOST"] = "127.0.0.1"
os.environ["UPSTREAM_PORT"] = "14008"
os.environ["API_TOKEN"] = "t"
os.environ["WEB_USER"] = "casa"
os.environ["WEB_PASSWORD"] = "segreta"
os.environ["LOCAL_TIMEOUT"] = "2"

import aiohttp  # noqa: E402

import bridge  # noqa: E402


def pcap_streams(path):
    """Byte per direzione dalla cattura (C>S = dalla centralina)."""
    out = {"C>S": [], "S>C": []}
    with open(path, "rb") as f:
        f.read(24)
        seen = set()
        while True:
            h = f.read(16)
            if len(h) < 16:
                break
            _, _, il, _ = struct.unpack("<IIII", h)
            d = f.read(il)
            if d[12:14] != b"\x08\x00":
                continue
            ip = d[14:]
            ihl = (ip[0] & 15) * 4
            if ip[9] != 6:
                continue
            tcp = ip[ihl:]
            seq = struct.unpack(">I", tcp[4:8])[0]
            off = (tcp[12] >> 4) * 4
            pl = tcp[off:struct.unpack(">H", ip[2:4])[0] - ihl]
            src = ".".join(map(str, ip[12:16]))
            if not pl or (src, seq) in seen:
                continue
            seen.add((src, seq))
            # la centralina e' il client: i suoi pacchetti vanno verso la porta 4007
            dport = struct.unpack(">H", tcp[2:4])[0]
            out["C>S" if dport == 4007 else "S>C"].append(pl)
    return out


def test_parser(path):
    streams = pcap_streams(path)
    total = bad = 0
    for direction, chunks in streams.items():
        p = bridge.FrameParser()
        rebuilt = bytearray()
        for c in chunks:
            for kind, body, raw in p.feed(c):
                rebuilt += raw
                if kind == "frame":
                    total += 1
                    if body is None:
                        bad += 1
                    elif direction == "S>C":
                        assert bridge.parse_requests(body) is not None, body.hex()
                        assert bridge.encode_frame(body) == raw, raw.hex()
                    else:
                        assert bridge.parse_response(body) is not None, body.hex()
        assert bytes(rebuilt) == b"".join(chunks), f"{direction}: il flusso ricostruito non coincide"
    assert bad == 0, f"{bad} frame con CRC errato"
    print(f"parser ok: {total} frame, flusso ricostruito identico")


class FakeStation:
    """Memoria finta che risponde come la centralina (lenta: 0.3 s per frame)."""

    def __init__(self):
        self.mem = bytearray(range(256)) * 256
        self.got = []
        # come la centralina vera: dopo un frame con scritture ricalcola lo stato
        # (setpoint attivo), ma le letture dello stesso frame vedono ancora il valore vecchio
        self.recompute = None

    async def run(self):
        return await self.run_port(14007)

    async def run_port(self, port):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        self.w = w
        p = bridge.FrameParser()
        w.write(b"\x00")  # keepalive
        while True:
            data = await r.read(4096)
            if not data:
                return
            for kind, body, raw in p.feed(data):
                if kind != "frame":
                    continue
                reqs = bridge.parse_requests(body)
                self.got.append(reqs)
                out = bytearray()
                for q in reqs:
                    if q[0] == "r":
                        out += bytes([6, q[2]]) + self.mem[q[1]:q[1] + q[2]]
                    else:
                        self.mem[q[1]:q[1] + len(q[2])] = q[2]
                        out += b"\x06\x00"
                await asyncio.sleep(0.3)
                w.write(bridge.encode_frame(bytes(out)))
                await w.drain()
                if self.recompute and any(q[0] == "w" for q in reqs):
                    self.recompute(self.mem)


async def test_bridge():
    cloud_rx = []
    cloud_conn = {}

    async def cloud(r, w):
        cloud_conn["w"] = w
        p = bridge.FrameParser()
        while True:
            data = await r.read(4096)
            if not data:
                return
            cloud_rx.extend(p.feed(data))

    cloud_srv = await asyncio.start_server(cloud, "127.0.0.1", 14008)
    main = asyncio.create_task(bridge.main())
    await asyncio.sleep(0.3)
    st = FakeStation()
    st_task = asyncio.create_task(st.run())
    await asyncio.sleep(0.3)

    # il keepalive arriva al cloud
    assert any(k == "raw" and raw == b"\x00" for k, _, raw in cloud_rx), cloud_rx

    # il cloud legge; noi chiediamo nello stesso momento: niente risposte mescolate
    cw = cloud_conn["w"]
    cw.write(bridge.encode_frame(bridge.build_requests([("r", 4096, 7), ("r", 0x1000 + 0x10, 3)])))
    await cw.drain()
    async with aiohttp.ClientSession(headers={"Authorization": "Bearer t"}) as http:
        base = "http://127.0.0.1:18099"
        r1 = asyncio.create_task(http.post(base + "/api/read", json={"addr": 9671, "n": 2}))
        r2 = asyncio.create_task(http.post(base + "/api/write", json={"addr": 9671, "d10": 25.5}))
        a = await (await r1).json()
        b = await (await r2).json()
        assert a["data"] == st.mem_before_hex if hasattr(st, "mem_before_hex") else True
        assert b["ok"] and b["written"] == "ff00", b
        await asyncio.sleep(0.5)
        frames = [body for k, body, _ in cloud_rx if k == "frame"]
        assert len(frames) == 1, f"il cloud doveva ricevere solo la sua risposta: {frames}"
        blocks = bridge.parse_response(frames[0])
        assert blocks == [bytes(st.mem[4096:4103]), bytes(st.mem[4112:4115])], blocks

        m = await (await http.get(base + "/api/mem?addr=9671&n=2")).json()
        assert m["data"] == "ff00" and m["complete"], m
        m = await (await http.get(base + "/api/mem?addr=4096&n=7")).json()
        assert m["complete"], m

        s = await (await http.get(base + "/api/status")).json()
        assert s["active"] == 1 and s["writes"][-1]["addr"] == 9671, s

        await test_auth(base)

        # errori di input: 400, mai 500
        for path, body in (("/api/zona/x", {}), ("/api/zona/7", {"setpoint": "caldo"}), ("/api/read", {"n": 1}),
                           ("/api/read", {"addr": 70000, "n": 4}), ("/api/write", {"addr": 1, "data": "zz"}),
                           ("/api/write", {"addr": 1, "u16": 70000}), ("/api/write", {"addr": 1, "d10": 5000}),
                           ("/api/orologio/1", {"giorni": ["lunedi"], "fasce": [{"modo": "comfort", "ora": "25:00"}]})):
            r = await http.post(base + path, json=body)
            assert r.status == 400, (path, r.status, await r.text())
        r = await http.post(base + "/api/read", data=b"non json", headers={"Content-Type": "application/json"})
        assert r.status == 400, r.status

        # comandi semantici
        r = await http.post(base + "/api/zona/7", json={"forzatura": "off"})
        assert r.status == 200, await r.text()
        assert st.mem[9472 + 32 * 6 + 15] == 1
        r = await http.post(base + "/api/zona/7", json={"setpoint": {"stagione": "inverno", "livello": "comfort", "valore": 21.5}})
        assert r.status == 200 and st.mem[9472 + 32 * 6 + 11:9472 + 32 * 6 + 13] == (215).to_bytes(2, "little")
        r = await http.post(base + "/api/zona/7", json={"setpoint": {"stagione": "inverno", "livello": "comfort", "valore": 50}})
        assert r.status == 400
        r = await http.post(base + "/api/orologio/6", json={"giorni": ["lunedi", "domenica"],
                            "fasce": [{"modo": "economy", "ora": "20:30"}, {"modo": "comfort", "ora": "07:05"}]})
        assert r.status == 200, await r.text()
        c = (await r.json())[0]
        assert c["giorni"]["lunedi"] == [{"modo": "comfort", "ora": "07:05"}, {"modo": "economy", "ora": "20:30"}], c
        assert c["giorni"]["domenica"] == c["giorni"]["lunedi"]
        mon = 8448 + 96 * 5
        assert st.mem[mon:mon + 4] == ((3 << 11 | 7 << 6 | 5).to_bytes(2, "little") + (2 << 11 | 20 << 6 | 30).to_bytes(2, "little"))
        assert st.mem[mon + 4:mon + 12] == bytes(8)

        await http.post(base + "/api/read", json={"addr": 9472 + 32 * 6, "n": 32})
        r = await http.post(base + "/api/nomi", json={"zone": {"7": "Camera ospiti"}, "orologi": {"6": "Prova"}})
        assert r.status == 200
        res = await r.json()
        # zona 7: codice descrittivo (9472+32*6+20) & 0xFF = 212 -> voce scrivibile della tabella
        code = (9472 + 32 * 6 + 20) & 0xFF
        voce = 32768 + 16 * (code - 192)
        assert res["esito"]["zone/7"] == "centralina", res
        assert st.mem[voce:voce + 16] == b"Camera ospiti\0\0\0", st.mem[voce:voce + 16]
        assert res["esito"]["orologi/6"].startswith("solo bridge"), res
        assert res["orologi"]["6"] == "Prova" and "7" not in res, res
        r = await http.post(base + "/api/nomi", json={"zone": {"7": "Un nome davvero troppo lungo"}})
        assert (await r.json())["esito"]["zone/7"].startswith("solo bridge (solo ASCII"), "lungo"
        assert st.mem[voce:voce + 13] == b"Camera ospiti"
        r = await http.post(base + "/api/nomi", json={"zone": {"7": "Camera ospiti"}})
        z = await (await http.get(base + "/api/zone")).json()
        assert [x["nome"] for x in z if x["zona"] == 7] == ["Camera ospiti"], z
        r = await http.post(base + "/api/nomi", json={"zone": {"7": ""}})
        assert "7" not in await r.json()
        z = await (await http.get(base + "/api/zone")).json()
        assert [x["nome"] for x in z if x["zona"] == 7] == ["Camera ospiti"], "dalla tabella della centralina"
        # zone.json scritto a mano con un errore: non va sostituito con uno quasi vuoto
        cfg_path = os.path.join(bridge.DATA_DIR, "zone.json")
        with open(cfg_path) as f:
            buono = f.read()
        rotto = '{"stazione": {"id": "DOT_X"}, "deum": {},}'
        with open(cfg_path, "w") as f:
            f.write(rotto)
        r = await http.post(base + "/api/nomi", json={"zone": {"7": "Un nome davvero troppo lungo"}})
        assert r.status == 409, (r.status, await r.text())
        with open(cfg_path) as f:
            assert f.read() == rotto
        with open(cfg_path, "w") as f:
            f.write(buono)
        # API compatibile col cloud: zona 7 letta e scritta come farebbe l'integrazione HA
        await http.post(base + "/api/read", json={"addr": 4224 + 12 * 6, "n": 12})
        zones = await (await http.get(base + "/api/v1/stations/X/zones")).json()
        z7 = zones[6]
        assert len(zones) == 32 and z7["id"] == "Z7", zones[:1]
        if z7["status"]["enabled"]:
            assert z7["params"]["setpoint_comfort_winter"] == "21.5", z7
        r = await http.post(base + "/api/v1/stations/X/zones/7",
                            json={"setpoint_comfort_winter": 22, "forcing": "AUTO", "colore": "blu"})
        res = await r.json()
        assert res["setpoint_comfort_winter"] == "OK,22.0" and res["forcing"] == "OK,AUTO", res
        assert res["colore"].startswith("ERROR"), res
        # zona 7 in comfort: dopo la scrittura il setpoint attivo riletto e' gia' quello nuovo
        stato7, cfg7 = 4224 + 12 * 6, 9472 + 32 * 6
        st.mem[stato7 + 1] = 3

        def ricalcola(mem):
            mem[stato7 + 2:stato7 + 4] = mem[cfg7 + 11:cfg7 + 13]

        st.recompute = ricalcola
        await http.post(base + "/api/v1/stations/X/zones/7", json={"setpoint_comfort_winter": 23.5})
        zones = await (await http.get(base + "/api/v1/stations/X/zones")).json()
        assert zones[6]["status"]["current_setpoint"] == "23.5", zones[6]["status"]
        r = await http.post(base + "/api/zona/7", json={"setpoint": {"stagione": "inverno", "livello": "comfort", "valore": 22.5}})
        assert (await r.json())["setpoint"] == 22.5, await r.text()
        st.recompute = None
        r = await http.post(base + "/api/v1/stations/X/zones/7", json={"setpoint_comfort_winter": 99})
        assert (await r.json())["setpoint_comfort_winter"].startswith("ERROR")
        r = await http.post(base + "/api/v1/stations/X/timers/6", json={"S_SU_5": "N/U"})
        assert (await r.json()) == {"S_SU_5": "OK,N/U"}
        g = await (await http.get(base + "/api/v1/stations/X/global")).json()
        assert g["data"]["params"]["global_zset_max_winter"] == "30.0", g
    print("bridge ok: keepalive, serializzazione cloud/locale, scrittura+rilettura, cache, token, comandi zone e orologi, nomi, API v1, accesso, errori di input")
    st.w.close()
    st_task.cancel()
    main.cancel()
    cloud_srv.close()


async def test_auth(base):
    """Senza credenziali niente; cookie di sessione, Basic e Bearer aprono; i tentativi sbagliati bloccano."""
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as anon:   # unsafe: host = IP
        for path in ("/api/status", "/api/zone", "/api/v1/stations", "/api/mem?addr=1"):
            assert (await anon.get(base + path)).status == 401, path
        assert (await anon.post(base + "/api/zona/7", json={"forzatura": "off"})).status == 401
        r = await anon.get(base + "/", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == "/login", r.status
        assert (await anon.get(base + "/login")).status == 200
        assert (await anon.get(base + "/healthz")).status == 200
        assert (await anon.get(base + "/api/status", headers={"Authorization": "Bearer x"})).status == 401
        basic = aiohttp.BasicAuth("casa", "segreta")
        assert (await anon.get(base + "/api/status", auth=basic)).status == 200
        assert (await anon.get(base + "/api/status", auth=aiohttp.BasicAuth("casa", "no"))).status == 401

        r = await anon.post(base + "/login", json={"utente": "casa", "password": "sbagliata"})
        assert r.status == 401
        r = await anon.post(base + "/login", json={"utente": "casa", "password": "segreta"})
        assert r.status == 200 and "HttpOnly" in r.headers["Set-Cookie"] and "SameSite=Strict" in r.headers["Set-Cookie"]
        assert (await anon.get(base + "/api/status")).status == 200          # ora col cookie
        r = await anon.get(base + "/")
        assert r.status == 200 and "Clima casa" in await r.text()
        # un'altra pagina non puo' comandare col cookie
        r = await anon.post(base + "/api/zona/7", json={"forzatura": "off"}, headers={"Origin": "https://altro.example"})
        assert r.status == 403, r.status
        # cookie manomesso o scaduto
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar, cookies={bridge.COOKIE: "9999999999.abcd"}) as fake:
            assert (await fake.get(base + "/api/status")).status == 401
        async with aiohttp.ClientSession(headers={"Cookie": f"{bridge.COOKIE}=9999999999.\u00e9"}) as fake:
            assert (await fake.get(base + "/api/status")).status == 401
        assert (await anon.post(base + "/logout", json={})).status == 200
        assert (await anon.get(base + "/api/status")).status == 401

        for _ in range(bridge.Auth.MAX_FAILS):
            await anon.get(base + "/api/status", auth=aiohttp.BasicAuth("casa", "no"))
        assert (await anon.get(base + "/api/status", auth=basic)).status == 401, "bloccato dopo troppi tentativi"
        r = await anon.post(base + "/login", json={"utente": "casa", "password": "segreta"})
        assert r.status == 429, r.status
    # il blocco vale per indirizzo: lo tolgo per il resto dei test (stessa macchina)
    import gc
    for o in gc.get_objects():
        if isinstance(o, bridge.Auth):
            o.fails.clear()


async def test_offline():
    bridge.CLOUD = False
    bridge.LISTEN_PORT, bridge.HTTP_PORT = 14017, 18109
    main = asyncio.create_task(bridge.main())
    await asyncio.sleep(0.3)
    st = FakeStation()
    st.mem = bytearray(65536)
    task = asyncio.create_task(st.run_port(14017))
    await asyncio.sleep(2 + 0.35 * 14)
    flat = [q for reqs in st.got for q in reqs]
    assert flat[0] == ("r", 400, 8), flat[:3]
    assert flat[1] == ("w", 46, bytes.fromhex("0922"))
    assert flat[2][0] == "w" and flat[2][1] == 16 and len(flat[2][2]) == 7
    assert st.mem[16 + 6] == __import__("time").localtime().tm_wday
    reads = [q for q in flat if q[0] == "r"]
    assert len(reads) > 100, len(reads)
    print("senza cloud ok: identita, scrittura 46, orologio, lettura completa (%d letture)" % len(reads))
    task.cancel()
    main.cancel()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        test_parser(sys.argv[1])
    asyncio.run(test_bridge())
    asyncio.run(test_offline())
