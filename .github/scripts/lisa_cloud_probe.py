import base64
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


STATE = Path(".github/lisa-cloud-probe-state.json")
TARGETS = (
    "https://cp.cloudflare.com/generate_204",
    "https://www.gstatic.com/generate_204",
)
NAMES = {"vless": "Reality", "hysteria2": "Hy2"}
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def read_json(url, *, timeout, data=None, headers=None):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        try:
            reply = HTTP.open(request, timeout=timeout)
        except urllib.error.HTTPError as response:
            reply = response
        with reply:
            value = json.loads(reply.read(65536))
            return reply.code, value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return 0, {}


def settings():
    entries = json.loads(base64.b64decode(os.environ["LISA_CLOUD_PROXIES"], validate=True))
    proxies = [{**entry, "name": NAMES[entry["type"]]} for entry in entries]
    if sorted(entry["name"] for entry in proxies) != ["Hy2", "Reality"]:
        raise ValueError("Two probe nodes required")
    topic = os.environ["LISA_CLOUD_NTFY_TOPIC"].strip()
    if not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", topic):
        raise ValueError("Invalid ntfy topic")
    return proxies, topic


def probe(controller, token, node, url):
    params = urllib.parse.urlencode({"url": url, "timeout": 7000, "expected": 204})
    code, data = read_json(f"{controller}/proxies/{node}/delay?{params}", timeout=9,
                           headers={"Authorization": f"Bearer {token}"})
    if code == 200 and type(data.get("delay")) is int and data["delay"] > 0:
        return "ok"
    if code in (503, 504) and data:
        return "failed"
    return "unknown"


def round_status(controller, token):
    summary = {}
    with ThreadPoolExecutor(max_workers=4) as workers:
        checks = {
            name: [workers.submit(probe, controller, token, name, url) for url in TARGETS]
            for name in NAMES.values()
        }
        for name, jobs in checks.items():
            results = [job.result() for job in jobs]
            if "ok" in results:
                summary[name] = "ok"
            elif all(result == "failed" for result in results):
                summary[name] = "failed"
            else:
                summary[name] = "unknown"
        if "ok" in summary.values():
            return "ok", summary
        if "unknown" in summary.values():
            return "unknown", summary
        controls = [workers.submit(probe, controller, token, "DIRECT", url) for url in TARGETS]
        summary["DIRECT"] = "ok" if all(job.result() == "ok" for job in controls) else "unknown"
    return ("down" if summary["DIRECT"] == "ok" else "unknown"), summary


def verify_connection(binary, proxies):
    with tempfile.TemporaryDirectory(prefix="lisa-cloud-probe-") as directory:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        address = f"127.0.0.1:{port}"
        controller = "http://" + address
        config = {
            "external-controller": address, "secret": token, "allow-lan": False,
            "ipv6": False, "tun": {"enable": False}, "log-level": "silent",
            "proxies": proxies, "rules": ["MATCH,DIRECT"],
        }
        config_path = Path(directory) / "mihomo.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with subprocess.Popen(
            [binary, "-d", directory, "-f", str(config_path)], cwd=directory,
            env={"HOME": directory, "PATH": "/usr/bin:/bin"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as core:
            try:
                for _ in range(20):
                    if core.poll() is not None:
                        return "unknown", {}
                    code, version = read_json(controller + "/version", timeout=1,
                                              headers={"Authorization": f"Bearer {token}"})
                    if code == 200 and version.get("version"):
                        break
                    time.sleep(0.25)
                else:
                    return "unknown", {}
                status, readings = round_status(controller, token)
                print("Cloud probe round 1:", json.dumps(readings), flush=True)
                if status == "down":
                    time.sleep(20)
                    status, readings = round_status(controller, token)
                    print("Cloud probe round 2:", json.dumps(readings), flush=True)
                return (status, readings) if core.poll() is None else ("unknown", {})
            finally:
                if core.poll() is None:
                    core.terminate()
                    try:
                        core.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        core.kill()


def previous_status():
    try:
        return json.loads(STATE.read_text(encoding="utf-8")).get("status", "unknown")
    except (OSError, ValueError, AttributeError):
        return "unknown"


def publish_ntfy(topic, title, message, priority, *, cache=True):
    payload = json.dumps({"topic": topic, "title": title, "message": message, "priority": priority},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if not cache:
        headers["Cache"] = "no"
    code, response = read_json("https://ntfy.sh/", timeout=12, data=payload, headers=headers)
    return code == 200 and response.get("event") == "message" and response.get("topic") == topic and bool(response.get("id"))


def send_alert(topic):
    now = datetime.now(ZoneInfo("America/New_York")).strftime("%m 月 %d 日 %H:%M")
    message = (
        f"美东 {now}，GitHub 云端连续两轮测试 Reality 和 Hy2 均未通过 HTTPS 检查，"
        "同一探针的直连对照通过。"
    )
    return publish_ntfy(topic, "Lisa VPS 云端连接告警", message, 4)


def main():
    os.umask(0o077)
    observe = os.environ.get("OBSERVE_ONLY") == "1"
    try:
        proxies, topic = settings()
        status, readings = verify_connection(sys.argv[1], proxies)
    except (IndexError, KeyError, TypeError, ValueError, OSError):
        status, readings = "unknown", {}
    print(f"Cloud probe result: {status}")
    if observe:
        both_ok = all(readings.get(name) == "ok" for name in NAMES.values())
        delivered = both_ok and publish_ntfy(
            "lisa-test-" + secrets.token_hex(16),
            "Lisa cloud probe test", "Isolated transport check.", 2, cache=False,
        )
        print(f"Isolated ntfy test accepted: {delivered}")
        return 0 if delivered else 1
    if status == "unknown" or status == previous_status():
        return 0
    if status == "down":
        if not send_alert(topic):
            print("ntfy delivery failed. Incident status was not advanced.")
            return 1
        print("ntfy accepted the cloud availability alert.")
    STATE.write_text(json.dumps({"status": status}) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
