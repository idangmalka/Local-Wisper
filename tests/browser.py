"""Microsoft Edge without a visible window, to use the page the way the owner does: real clicks and keys on what is on the
screen. It is steered over its own debugging connection, with the standard library only."""

import base64
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.request

from conftest import OWNER_DATA, OWNER_NOTES
from local_wisper.hub import _EDGE

EDGE = next((path for path in _EDGE if path.is_file()), None)


class Browser:
    def __init__(self, folder):
        # It does not start in the pretend home folder. All it keeps is in `folder`.
        home = {"LOCALAPPDATA": str(OWNER_DATA.parent), "USERPROFILE": str(OWNER_NOTES.parents[1])}
        self._process = subprocess.Popen(
            [EDGE, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={folder}", "--no-first-run",
             "--disable-background-networking", "--disable-sync", "--disable-extensions", "--disable-component-update",
             "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1", "about:blank"],
            env={**os.environ, **home}, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        try:
            ready, deadline = folder / "DevToolsActivePort", time.monotonic() + 30
            while not (ready.exists() and "\n" in ready.read_text()):
                if time.monotonic() > deadline or self._process.poll() is not None:
                    raise RuntimeError("Edge did not start")
                time.sleep(0.05)
            self._port = int(ready.read_text().splitlines()[0])
        except BaseException:
            self.close()
            raise

    def open(self, url, width=1180, height=780):
        request = urllib.request.Request(f"http://127.0.0.1:{self._port}/json/new?about:blank", method="PUT")
        with urllib.request.urlopen(request, timeout=10) as reply:
            page = Page(json.load(reply)["webSocketDebuggerUrl"])
        page.size(width, height)
        page.ask("Page.navigate", url=url)
        return page

    def close(self):
        self._process.terminate()
        self._process.wait(10)


class Page:
    def __init__(self, url):
        host, port, path = re.fullmatch(r"ws://(.+?):(\d+)(/.+)", url).groups()
        self._socket = socket.create_connection((host, int(port)), 10)
        self._file = self._socket.makefile("rb")
        key = base64.b64encode(os.urandom(16)).decode()
        self._socket.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                             f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        assert b" 101 " in self._file.readline()
        while self._file.readline().strip():
            pass
        self._number, self.errors = 0, []
        self.ask("Runtime.enable")

    def ask(self, method, **params):
        self._number += 1
        data = json.dumps({"id": self._number, "method": method, "params": params}).encode()
        size = bytes([0x80 | len(data)]) if len(data) < 126 else struct.pack("!BH", 0x80 | 126, len(data))
        self._socket.sendall(b"\x81" + size + b"\0\0\0\0" + data)  # masked with zeros
        while True:
            reply = json.loads(self._read())
            if reply.get("method") == "Runtime.exceptionThrown":
                self.errors.append(reply["params"]["exceptionDetails"])
            if reply.get("id") == self._number:
                assert "error" not in reply, reply
                return reply["result"]

    def _read(self):
        whole = b""
        while True:
            first, size = self._file.read(2)
            if size == 126:
                [size] = struct.unpack("!H", self._file.read(2))
            elif size == 127:
                [size] = struct.unpack("!Q", self._file.read(8))
            whole += self._file.read(size)
            if first & 0x80:
                return whole

    def size(self, width, height=780):
        self.ask("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)

    def js(self, code):
        reply = self.ask("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in reply, reply
        return reply["result"].get("value")

    def text(self, css):
        return self.js(f"(document.querySelector({json.dumps(css)}) || {{}}).innerText")

    def until(self, code):
        deadline = time.monotonic() + 10
        while not self.js(f"!!({code})"):
            assert time.monotonic() < deadline, f"{code}\n{self.js('document.body.innerText')}"
            time.sleep(0.03)

    def click(self, css, times=1):
        """Click with the mouse, whatever is there."""
        x, y = self.js(f"(() => {{ const r = document.querySelector({json.dumps(css)}).getBoundingClientRect();"
                       "return [r.x + r.width / 2, r.y + r.height / 2]; })()")
        for i in range(times):
            for kind in ("mousePressed", "mouseReleased"):
                self.ask("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=i + 1)

    def type(self, text):
        self.ask("Input.insertText", text=text)

    def close(self):
        self.ask("Page.close")
        self._file.close()
        self._socket.close()
