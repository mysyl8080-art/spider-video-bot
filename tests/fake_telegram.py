"""A fake Telegram Bot API + a tiny static media server, for offline end-to-end tests."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeTelegram:
    def __init__(self, media_base: str, script: list[dict], choice_index: int = 0):
        self.media_base = media_base
        self.script = script           # list of message payloads to deliver, in order
        self.sent = []                 # every non-update API call, in order
        self.choice = None             # callback_data captured from a reply_markup
        self.choice_index = choice_index
        self.media = None              # last uploaded file
        self.message_id = 1000
        self.lock = threading.Lock()
        self.delivered = 0
        self.callback_sent = False
        self.server = None

    # ---- api
    def start(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                method = self.path.rsplit("/", 1)[-1]
                ctype = self.headers.get("Content-Type", "")
                payload = {}
                if "application/json" in ctype:
                    try:
                        payload = json.loads(raw.decode() or "{}")
                    except Exception:
                        payload = {}
                out = outer.handle(method, payload, raw, ctype)
                body = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()

    def _next_id(self):
        self.message_id += 1
        return self.message_id

    def handle(self, method, payload, raw, ctype):
        with self.lock:
            if method == "getUpdates":
                ups = []
                if self.delivered < len(self.script):
                    ups.append({"update_id": self.delivered + 1, "message": self.script[self.delivered]})
                    self.delivered += 1
                elif self.choice and not self.callback_sent:
                    self.callback_sent = True
                    ups.append({"update_id": 900, "callback_query": {
                        "id": "cb1", "data": self.choice,
                        "message": {"message_id": 1, "chat": {"id": 7}}}})
                if not ups:
                    time.sleep(0.15)
                return {"ok": True, "result": ups}

            if method in ("sendVideo", "sendAudio", "sendDocument", "sendPhoto", "sendMediaGroup"):
                fname = None
                m = re.search(rb'filename="([^"]+)"', raw)
                if m:
                    fname = m.group(1).decode()
                ctype_hdr = None
                m2 = re.search(rb"Content-Type: ([^\r]+)\r\n", raw)
                if m2:
                    ctype_hdr = m2.group(1).decode()
                self.media = {"method": method, "filename": fname, "ctype": ctype_hdr,
                              "bytes": len(raw), "raw": raw,
                              "parts": raw.count(b'filename="')}
                self.sent.append({"method": method, "filename": fname, "bytes": len(raw)})
                return {"ok": True, "result": {"message_id": self._next_id()}}

            if method in ("sendMessage", "editMessageText"):
                rm = payload.get("reply_markup")
                if isinstance(rm, str):
                    try:
                        rm = json.loads(rm)
                    except Exception:
                        rm = None
                buttons = []
                if isinstance(rm, dict):
                    for row in rm.get("inline_keyboard", []):
                        for b in row:
                            buttons.append(b.get("callback_data"))
                    if buttons and not self.choice:
                        self.choice = buttons[min(self.choice_index, len(buttons) - 1)]
                self.sent.append({"method": method, "text": payload.get("text"),
                                  "buttons": buttons})
                return {"ok": True, "result": {"message_id": self._next_id()}}

            self.sent.append({"method": method})
            return {"ok": True, "result": True}

    # ---- helpers for assertions
    def texts(self):
        return [s.get("text") or "" for s in self.sent if s["method"] in ("sendMessage", "editMessageText")]

    def wait_media(self, timeout=180):
        end = time.time() + timeout
        while time.time() < end:
            if self.media:
                return self.media
            time.sleep(0.2)
        return None


def serve_dir(path):
    import functools
    from http.server import SimpleHTTPRequestHandler

    class H(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
