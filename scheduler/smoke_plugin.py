"""Smoke test the built plugin with an isolated CLIProxyAPI and mock Codex upstream."""
import base64
import hashlib
import http.server
import json
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
BINARY = pathlib.Path(sys.argv[1]).resolve()
MODEL = "gpt-5.6-luna"


def request(url, token, data=None):
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


class Upstream(http.server.BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *_):
        pass

    def complete(self, payload):
        self.calls.append((self.headers.get("Authorization"), payload.get("service_tier")))
        event = {"type": "response.completed", "response": {
            "id": "resp_fixture", "object": "response", "model": MODEL,
            "status": "completed", "output": [], "usage": {"input_tokens": 1, "output_tokens": 0}}}
        return json.dumps(event).encode()

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        result = b"data: " + self.complete(payload) + b"\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)

    def do_GET(self):
        key = self.headers["Sec-WebSocket-Key"]
        accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(accept).decode())
        self.end_headers()
        while True:
            header = self.rfile.read(2)
            if not header or header[0] == 0x88:
                return
            assert header[0] == 0x81 and header[1] & 0x80, header
            size = header[1] & 0x7f
            if size == 126:
                size = struct.unpack("!H", self.rfile.read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self.rfile.read(8))[0]
            mask = self.rfile.read(4)
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(self.rfile.read(size)))
            result = self.complete(json.loads(payload))
            self.wfile.write(b"\x81\x7e" + struct.pack("!H", len(result)) + result)


def main():
    with tempfile.TemporaryDirectory() as temp, http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        root = pathlib.Path(temp)
        plugins = root / "plugins"
        plugins.mkdir()
        shutil.copy2(HERE / "poolpilot-tier.dylib", plugins)
        policy = root / "tier-policy.json"
        policy.write_text("{}")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        upstream_url = f"http://127.0.0.1:{upstream.server_port}"
        config = root / "config.yaml"
        sections = {
            "config-version": 8,
            "server": {"host": "127.0.0.1", "port": port},
            "management": {"allow-remote": False, "secret-key": "fixture-management"},
            "access": {"api-keys": ["fixture-client"]},
            "oauth": {"auth-dir": str(root / "auths")},
            "routing": {"strategy": "round-robin", "retry": {"request-retry": 0}},
            "api-keys": {"codex": [
                {"name": "fixture-regular", "priority": 1, "base-url": upstream_url,
                 "models": [{"name": MODEL}], "keys": [{"api-key": "fixture-regular", "websockets": True}]},
                {"name": "fixture-ultrafast", "priority": -100, "base-url": upstream_url,
                 "models": [{"name": MODEL}], "keys": [{"api-key": "fixture-ultrafast", "websockets": True}]},
            ]},
        }
        config.write_text("\n".join(f"{key}: {json.dumps(value)}" for key, value in sections.items())
                          + f"\nplugins:\n  enabled: true\n  dir: {plugins}\n  configs:\n"
                          + f"    poolpilot-tier:\n      enabled: true\n      policy_path: {policy}\n")
        log = root / "proxy.log"
        with log.open("wb") as output:
            proc = subprocess.Popen([BINARY, "--config", config, "--local-model"],
                                    cwd=root, stdout=output, stderr=subprocess.STDOUT)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(60):
                try:
                    status, state = request(base + "/v8/management/plugins", "fixture-management")
                    if status == 200:
                        break
                except urllib.error.URLError:
                    pass
                if proc.poll() is not None:
                    raise RuntimeError("proxy exited")
                time.sleep(0.1)
            else:
                raise RuntimeError("management unavailable")
            assert "poolpilot-tier" in json.dumps(state), state
            # The fixture uses config API keys. The production policy instead reads the
            # exact OAuth credential ID from the credentials management endpoint.
            parts = ["codex:apikey", "fixture-ultrafast", upstream_url, "", "", ""]
            digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]
            policy.write_text(json.dumps({"ultrafast_auth_id": "codex:apikey:" + digest}))
            for tier, token in (("default", "fixture-regular"), ("ultrafast", "fixture-ultrafast")):
                status, reply = request(base + "/v1/responses", "fixture-client", {
                    "model": MODEL, "input": "fixture", "service_tier": tier})
                assert status == 200, (tier, status, reply)
                assert Upstream.calls[-1][0] == "Bearer " + token, (tier, Upstream.calls)
                if tier == "ultrafast":
                    assert Upstream.calls[-1][1] == tier, Upstream.calls
            # Graceful fallback: with the entitled credential absent, Ultrafast is served as Fast elsewhere.
            policy.write_text(json.dumps({"ultrafast_auth_id": "codex:apikey:absent"}))
            status, reply = request(base + "/v1/responses", "fixture-client", {
                "model": MODEL, "input": "fixture", "service_tier": "ultrafast"})
            assert status == 200, (status, reply)
            assert Upstream.calls[-1][1] == "priority", Upstream.calls
            print("With the entitled credential absent, Ultrafast fell back to Fast on another credential.")
            policy.write_text(json.dumps({"ultrafast_auth_id": "codex:apikey:" + digest, "ultrafast_fallback": False}))
            if shutil.which("node"):
                count = len(Upstream.calls)
                subprocess.run(["node", HERE / "smoke-websocket.js", f"ws://127.0.0.1:{port}/v1/responses", MODEL],
                               check=True, timeout=8)
                assert '"type":"error","status":409' in log.read_text()
                assert Upstream.calls[count:] == [("Bearer fixture-regular", None)], Upstream.calls
                print("A pinned Responses WebSocket rejected a mid-chat speed change before it reached the upstream.")
            policy.write_text("{}")
            count = len(Upstream.calls)
            status, response = request(base + "/v1/responses", "fixture-client", {
                "model": MODEL, "input": "fixture", "service_tier": "ultrafast"})
            assert status == 409 and len(Upstream.calls) == count, (status, response, Upstream.calls)
            print("CLIProxyAPI loaded the native plugin, preserved ordinary priority, routed Ultrafast unchanged, and rejected an absent entitlement.")
        except Exception:
            print("\n".join(log.read_text().splitlines()[-25:]))
            raise
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            upstream.shutdown()


if __name__ == "__main__":
    main()
