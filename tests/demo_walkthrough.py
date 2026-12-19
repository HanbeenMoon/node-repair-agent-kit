"""uv run python tests/demo_walkthrough.py [PORT] — no credentials or services required."""
import json
import select
import signal
import subprocess
import time
from urllib.parse import urlsplit

import httpx

from nrk.demo.lab import ports


def walk(base, login):
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as owner, \
            httpx.Client(base_url=base, trust_env=False, timeout=60) as phone:
        assert owner.get(login).status_code == 303

        assert owner.get("/").status_code == 200
        assert phone.get("/api/state").status_code == 403
        with owner.stream("GET", "/api/events") as events:
            pushed = (json.loads(line.removeprefix("data: ")) for line in events.iter_lines()
                      if line.startswith("data: "))
            first, second = next(pushed), next(pushed)  # no request in between
            assert second["live"]["read_at"] > first["live"]["read_at"]
            print(f"sse refresh     {second['live']['read_at']-first['live']['read_at']:6.2f}s")
            assert first.keys() == owner.get("/api/state").json().keys()

        def post(path, client=owner, **body):
            start = time.monotonic()
            response = client.post("/api/"+path, json=body)
            print(f"{path.split('/')[-1]:15s} {time.monotonic()-start:6.2f}s", flush=True)
            assert response.status_code == 200, response.status_code
            return response.json()

        for run in (1, 2):
            print(f"Round {run}")
            if run == 2:
                post("lab/reset")
            assert post("lab/break", fault="core_network_off")["node"]["core"]["peers"] == 0
            post("case/diagnose", engine="rules")
            assert post("case/approve")["case"]["step"] == "resolved"
            post("lab/reset")
            assert post("store/pay", amount_sat=3000)["store"]["last_payment"]["status"] == "ok"
            post("lab/break", fault="peer_moved")
            assert post("store/pay", amount_sat=3000)["store"]["last_payment"]["status"] == "failed"
            post("case/diagnose", engine="rules")
            invite = post("case/request-help", amount_sat=1000, minutes=5)["case"]["helper"]
            path = urlsplit(invite["url"]).path.lstrip("/")+"/"
            assert phone.get("/"+path.rstrip("/")).status_code == 200
            card = phone.get("/api/"+path+"case").json()
            post(path+"join", phone, name="상대 운영자")
            for kind in ("send_coins", "close_channel", "read_invoices"):
                assert post(path+"steal", phone, kind=kind)["denied"]
            option = card["options"][0]
            post(path+"propose", phone, template=option["template"],
                 params=option["params"], reason=option["note"])
            result = post("case/approve")
            assert result["case"]["step"] == "paid", result["case"]["verification"]
            assert result["store"]["last_payment"]["status"] == "ok"
            assert result["live"]["reward"]["state"] == "SETTLED"
            assert result["live"]["access"]["state"] == "revoked"
            final = phone.get("/api/"+path+"case").json()["result"]
            assert final["step"] == "paid" and final["receipt"]["state"] == "SETTLED"
            assert phone.post("/api/"+path+"join", json={"name": "x"}).status_code == 403


if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else ports(1)[0]
    start = time.monotonic()
    with subprocess.Popen(["nrk-demo", "--port", str(port)], stdout=subprocess.PIPE,
                          text=True) as server:
        try:
            assert select.select([server.stdout], [], [], 90)[0], "startup timed out"
            line = server.stdout.readline()
            assert "/login/" in line
            login = urlsplit(line.split()[-1]).path
            print(f"startup {time.monotonic()-start:.2f}s")
            walk(f"http://127.0.0.1:{port}", login)
        finally:
            server.send_signal(signal.SIGINT)
            server.wait(timeout=45)
