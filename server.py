"""Friends, invitations and game relay for Co-op Kitchen.

Needs only Python 3.8+. Run: python server.py   (the port comes from $PORT, default 8765)
Nothing is stored: each phone keeps its own secret and friend list.
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import struct
import time

MAX_MESSAGE = 1 << 20          # one WebSocket message
MAX_WAITING = 32 << 20         # unsent bytes before a slow phone is dropped
DROP_ABOVE = 128 << 10         # unreliable game packets are skipped above this
IDLE_SECONDS = 90
MAX_GUESTS = 5
MAX_PLAYERS_ONLINE = 500

players = {}                   # code -> Player


# the page behind a WhatsApp invitation; CODE is filled in after it was checked
INVITE = """<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>دعوة إلى Chef Together</title>
<meta property="og:title" content="دعوة إلى Chef Together 🍔"><meta property="og:description" content="صديقك ينتظرك في المطعم! Your friend is waiting in the kitchen!">
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#3b2314;font-family:system-ui,sans-serif;color:#fff3d6;text-align:center}
main{max-width:420px;margin:16px;padding:28px 22px;background:#8a5128;border:4px solid #f0c478;border-radius:24px}
h1{margin:0 0 6px;font-size:28px;color:#ffd75e}p{line-height:1.6;margin:10px 0}small{opacity:.85}
button{width:100%;padding:16px;margin:14px 0 6px;font:inherit;font-size:21px;font-weight:700;color:#fff;background:#1f9e55;border:3px solid #ffe7a6;border-radius:16px}
code{display:block;padding:10px;background:#3b2314;border-radius:10px;font-size:20px;direction:ltr;user-select:all}</style></head>
<body><main><h1>🍔 Chef Together</h1><p>صديقك يدعوك إلى مطعمه!</p>
<button id="b">نسخ الدعوة</button><code id="c">CODE</code>
<p>1. اضغط «نسخ الدعوة»<br>2. افتح اللعبة<br>3. اضغط «انضمام»</p>
<p dir="ltr"><small>Tap the button to copy the invitation, open the game, then tap Join.</small></p></main>
<script>b.onclick=async()=>{try{await navigator.clipboard.writeText(c.textContent)}catch(e){getSelection().selectAllChildren(c);document.execCommand("copy")}
b.textContent="تم النسخ ✓ افتح اللعبة الآن"}</script></body></html>"""


def web_page(target):
    """Body and type for a plain browser request."""
    found = re.fullmatch(r"/j/(CK-[A-Z2-7]{8}-[0-9]{4})(\?.*)?", target)
    if found:
        return INVITE.replace("CODE", found.group(1)).encode(), b"text/html; charset=utf-8"
    return b"ok", b"text/plain"


def friend_code(secret):
    """The code is derived from the secret, so nobody can take someone else's code."""
    digest = hashlib.sha256(secret.encode()).digest()
    return base64.b32encode(digest).decode()[:8]


def clean_name(text):
    text = "".join(c for c in str(text) if c.isprintable()).strip()
    return text[:12] or "?"


def clean_codes(value):
    if not isinstance(value, list):
        return set()
    return {str(c)[:8] for c in value[:100]}


def frame(opcode, data):
    size = len(data)
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([size])
    elif size < 65536:
        head += bytes([126]) + struct.pack(">H", size)
    else:
        head += bytes([127]) + struct.pack(">Q", size)
    return head + data


class Player:
    def __init__(self, writer):
        self.writer = writer
        self.code = ""
        self.name = "?"
        self.friends = set()
        self.hosting = False
        self.guests = {}       # id -> Player
        self.invited = set()
        self.host = None
        self.id = 0
        self.asks = []         # times of recent friend requests

    def waiting(self):
        return self.writer.transport.get_write_buffer_size()

    def raw(self, data):
        if self.writer.is_closing():
            return
        if self.waiting() > MAX_WAITING:
            self.writer.close()
            return
        self.writer.write(data)

    def send(self, kind, **fields):
        fields["t"] = kind
        self.raw(frame(1, json.dumps(fields, ensure_ascii=False).encode()))


def mutual(a, b):
    return b.code in a.friends and a.code in b.friends


def presence(player, online):
    for code in player.friends:
        other = players.get(code)
        if other and player.code in other.friends:
            other.send("presence", code=player.code, name=player.name, online=online)
            if online:
                player.send("presence", code=other.code, name=other.name, online=True)


def leave_room(player):
    if player.hosting:
        for guest in list(player.guests.values()):
            guest.host = None
            guest.send("closed")
        player.guests.clear()
        player.invited.clear()
        player.hosting = False
    host = player.host
    if host:
        host.guests.pop(player.id, None)
        host.send("left", id=player.id)
        player.host = None


def on_text(player, message):
    kind = message.get("t")
    if kind == "hello":
        secret = str(message.get("secret", ""))
        if player.code or len(secret) < 16:
            return
        code = friend_code(secret)
        old = players.get(code)
        if old:
            leave_room(old)
            old.writer.close()
        elif len(players) >= MAX_PLAYERS_ONLINE:
            player.send("error", why="full")
            return
        player.code = code
        player.name = clean_name(message.get("name"))
        player.friends = clean_codes(message.get("friends"))
        players[code] = player
        player.send("welcome", code=code)
        presence(player, True)
        return
    if not player.code:
        return
    if kind == "ping":
        player.send("pong")
        return
    if kind == "friends":
        player.friends = clean_codes(message.get("friends"))
        if "name" in message:
            player.name = clean_name(message.get("name"))
        presence(player, True)
        return
    if kind == "host":
        leave_room(player)
        player.hosting = True
        return
    if kind == "leave":
        leave_room(player)
        return
    if kind == "kick":
        guest = player.guests.get(message.get("id"))
        if guest:
            leave_room(guest)
            guest.send("closed")
        return
    code = str(message.get("code", ""))[:8]
    other = players.get(code)
    if kind == "add":
        now = time.monotonic()
        player.asks = [t for t in player.asks if now - t < 60]
        if len(player.asks) >= 20 or code == player.code:
            return
        player.asks.append(now)
        if other:
            other.send("request", code=player.code, name=player.name)
            player.send("asked", code=code)
        else:
            player.send("error", why="offline", code=code)
        return
    if other is None:
        if kind in ("invite", "join"):
            player.send("error", why="offline", code=code)
        return
    if kind == "accept":
        player.friends.add(code)
        other.send("accepted", code=player.code, name=player.name)
        presence(player, True)
    elif kind == "remove":
        player.friends.discard(code)
        other.send("removed", code=player.code)
    elif kind == "invite":
        if player.hosting and mutual(player, other):
            player.invited.add(code)
            other.send("invite", code=player.code, name=player.name)
            player.send("invited", code=code, name=other.name)
        else:
            player.send("error", why="not friends", code=code)
    elif kind == "decline":
        if player.code in other.invited:
            other.invited.discard(player.code)
            other.send("declined", code=player.code, name=player.name)
    elif kind == "join":
        if not (other.hosting and player.code in other.invited) or other is player:
            player.send("error", why="closed", code=code)
            return
        leave_room(player)
        free = next((n for n in range(2, 2 + MAX_GUESTS) if n not in other.guests), None)
        if free is None:
            player.send("error", why="full", code=code)
            return
        player.host = other
        player.id = free
        other.guests[free] = player
        # the host must hear about the guest before the guest's first packet
        other.send("peer", id=free, name=player.name)
        player.send("joined", id=free)


def on_binary(player, data):
    """Game packet: int32 target, byte mode, byte channel, payload."""
    if len(data) < 6:
        return
    target, mode = struct.unpack_from("<iB", data)
    if player.hosting:
        if target > 0:
            receivers = [player.guests[target]] if target in player.guests else []
        else:
            receivers = [g for i, g in player.guests.items() if i != -target]
        source = 1
    elif player.host:
        receivers = [player.host]
        source = player.id
    else:
        return
    packet = frame(2, struct.pack("<i", source) + data[4:])
    for receiver in receivers:
        if (mode & 0x0F) < 2 and receiver.waiting() > DROP_ABOVE:
            continue
        receiver.raw(packet)


async def read_message(reader, player):
    """One complete message (fragments joined). Returns (opcode, data) or None to close."""
    kind, data = 0, b""
    while True:
        first, second = await reader.readexactly(2)
        opcode, size = first & 0x0F, second & 0x7F
        if size == 126:
            size = struct.unpack(">H", await reader.readexactly(2))[0]
        elif size == 127:
            size = struct.unpack(">Q", await reader.readexactly(8))[0]
        if not second & 0x80 or size + len(data) > MAX_MESSAGE:
            return None
        mask = await reader.readexactly(4)
        body = await reader.readexactly(size)
        if size:
            key = (mask * (size // 4 + 1))[:size]
            body = (int.from_bytes(body, "little") ^ int.from_bytes(key, "little")).to_bytes(size, "little")
        if opcode == 8:
            return None
        if opcode == 9:
            player.raw(frame(10, body))
            continue
        if opcode == 10:
            continue
        kind = opcode or kind
        data += body
        if first & 0x80:
            return kind, data


async def serve(reader, writer):
    player = Player(writer)
    try:
        request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        headers = {}
        for line in request.decode("latin-1").split("\r\n")[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        key = headers.get("sec-websocket-key")
        if not key:
            # the hosting service checks that the server is alive
            # or a friend opened an invitation link
            words = request.decode("latin-1").split("\r\n")[0].split(" ")
            body, kind = web_page(words[1] if len(words) > 1 else "/")
            head = b"HTTP/1.1 200 OK\r\nContent-Type: " + kind + b"\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body)
            writer.write(head if words[0] == "HEAD" else head + body)
            await writer.drain()
            return
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        while True:
            message = await asyncio.wait_for(read_message(reader, player), IDLE_SECONDS)
            if message is None:
                break
            kind, data = message
            if kind == 2:
                on_binary(player, data)
            elif kind == 1:
                try:
                    value = json.loads(data)
                    if isinstance(value, dict):
                        on_text(player, value)
                except (ValueError, TypeError):
                    pass
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        pass
    finally:
        if player.code and players.get(player.code) is player:
            leave_room(player)
            del players[player.code]
            presence(player, False)
        writer.close()


async def main():
    port = int(os.environ.get("PORT", "8765"))
    server = await asyncio.start_server(serve, "0.0.0.0", port)
    print("Co-op Kitchen server on port", port, flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
