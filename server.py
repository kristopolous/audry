#!/usr/bin/env python3
"""Agent display server.

Serves display.html (the dumb browser sink) and streams SSE events to it.

Usage:
  python3 server.py say "hello"            # show a message from "agent"
  python3 server.py say "hi" --who me      # label the sender
  python3 server.py system "restarting"    # system-flavored note
  python3 server.py clear                  # wipe the display
  python3 server.py demo                   # a few example messages
  python3 server.py status                 # how many browser(s) are connected

Send events with plain HTTP too:
  curl -X POST -d '{"text":"hi"}' http://lappy.local:8787/message
  curl -X POST http://lappy.local:8787/clear
"""
import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from urllib.parse import quote, urlparse

PORT = int(os.environ.get("PORT", "8787"))
HERE = os.path.dirname(os.path.abspath(__file__))


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = {}  # id -> queue

    def subscribe(self):
        q = Queue()
        sid = uuid.uuid4().hex
        with self.lock:
            self.subs[sid] = q
        return q, sid

    def unsubscribe(self, sid):
        with self.lock:
            self.subs.pop(sid, None)

    def count(self):
        with self.lock:
            return len(self.subs)

    def publish(self, event, data):
        payload = f"event: {event}\ndata: {json.dumps(data)}\n\n"
        with self.lock:
            subs = list(self.subs.values())
        for q in subs:
            q.put(payload)


hub = Hub()


def send_event(event, data):
    """Push an event to the running server (works from a separate CLI process)."""
    url = f"http://127.0.0.1:{PORT}/event?event={quote(event)}"
    body = json.dumps(data).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=2) as resp:
        resp.read()


def say(text, who="agent", type="message", user=None, src=None):
    data = {"type": type, "who": who, "text": text, "ts": time.time()}
    if user:
        data["user"] = user
    if src:
        data["src"] = src
    send_event(type, data)


def thinking(text=""):
    send_event("thinking", {"text": text})


def idle():
    send_event("idle", {})


class Handler(BaseHTTPRequestHandler):
    server_version = "agentdisplay/1.0"

    def log_message(self, fmt, *args):
        pass  # keep projector-side logs quiet; set NOISE=1 to see them

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "display.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q, sid = hub.subscribe()
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            try:
                while True:
                    payload = q.get()
                    self.wfile.write(payload.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                hub.unsubscribe(sid)
        elif path == "/status":
            self._json(200, {"connected": hub.count(), "time": time.time()})
        else:
            self._json(404, {"error": "not found"})

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return None

    def do_POST(self):
        path = urlparse(self.path).path
        data = self._body()
        if data is None:
            self._json(400, {"error": "expected JSON body"})
            return
        if path == "/message":
            send_event("message", {
                "type": data.get("type", "message"),
                "who": data.get("who", "agent"),
                "text": data.get("text", ""),
                "ts": time.time(),
            })
            self._json(200, {"ok": True})
        elif path == "/clear":
            hub.publish("clear", {})
            self._json(200, {"ok": True})
        elif path == "/event":
            event = urlparse(self.path).query
            event = event.split("=")[1] if "=" in event else "message"
            hub.publish(event, data)
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("say", help="display a message")
    p.add_argument("text", nargs="?", default=None)
    p.add_argument("--who", default="agent")
    p.add_argument("--system", action="store_true", help="style as a system note")
    p.add_argument("--user", default=None, help="show 'you: ...' above the message")
    p.add_argument("--src", default=None, help="source citation line under the message")
    p.add_argument("--stdin", action="store_true", help="read text from stdin")

    p = sub.add_parser("system", help="display a system note")
    p.add_argument("text", nargs="?")
    p.add_argument("--stdin", action="store_true")

    sub.add_parser("clear", help="clear the display")
    p = sub.add_parser("thinking", help="show the thinking state")
    p.add_argument("text", nargs="?", default="")
    sub.add_parser("idle", help="show the idle listening state")
    sub.add_parser("demo", help="send a few sample messages")
    sub.add_parser("status", help="show connected browser count")

    args = ap.parse_args()

    if args.cmd is None:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        print(f"agent display on http://{lan_ip()}:{PORT}/  (Ctrl-C to stop)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return

    if args.cmd == "say":
        text = sys.stdin.read().rstrip("\n") if args.stdin else args.text
        if not text:
            print("nothing to say (pass text or --stdin)", file=sys.stderr)
            sys.exit(1)
        say(text, who=args.who, type="system" if args.system else "message",
            user=args.user, src=args.src)
        print("sent.")
    elif args.cmd == "thinking":
        thinking(args.text)
        print("sent.")
    elif args.cmd == "idle":
        idle()
        print("sent.")
    elif args.cmd == "system":
        text = sys.stdin.read().rstrip("\n") if args.stdin else args.text
        if text:
            send_event("system", {"type": "system", "who": "system", "text": text, "ts": time.time()})
            print("sent.")
    elif args.cmd == "clear":
        hub.publish("clear", {})
        print("cleared.")
    elif args.cmd == "demo":
        say("Hey — I'm Audry. This panel **replaces** itself for every answer.")
        time.sleep(0.3)
        say("**Bold**, `inline code`, and lists:\n\n- bullet one\n- bullet two",
            user="show me some formatting")
    elif args.cmd == "status":
        print(f"connected browsers: {hub.count()}")


if __name__ == "__main__":
    main()
