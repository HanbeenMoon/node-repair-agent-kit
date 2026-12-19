"""Loopback-only clients. Credential values never enter error text."""
import base64
import ipaddress
import json
import re
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .permissions import READS, assert_read_only


TEST_CHAINS = {"regtest", "signet", "testnet4"}
WRITE_GUARD = "메인넷에서는 읽기 전용 진단만 가능합니다. 쓰기에는 regtest, signet 또는 testnet4가 필요합니다."


class RPCError(RuntimeError):
    def __init__(self, operation, status=None):
        self.status = status
        super().__init__(f"노드 호출 실패 ({operation}, {status or '연결 오류'})")


def endpoint(url, scheme):
    parsed = urlsplit(url)
    if (parsed.scheme != scheme or parsed.hostname not in {"127.0.0.1", "::1"}
            or not parsed.port or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("로컬 노드 주소가 필요합니다.")
    return url


@dataclass(frozen=True)
class Lnd:
    url: str
    cert: Path
    read_mac: Path
    admin_mac: Path | None = None
    grpc: str | None = None
    lncli: str = "lncli"

    def _client(self, mac):
        return httpx.Client(
            base_url=endpoint(self.url, "https"), trust_env=False,
            verify=ssl.create_default_context(cafile=str(self.cert)),
            headers={"Grpc-Metadata-macaroon": mac.hex()}, timeout=5,
        )

    def _request(self, method, path, mac, *, body=None, operation):
        try:
            with self._client(mac) as client:
                response = client.request(method, path, json=body)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as exc:
            raise RPCError(operation, exc.response.status_code) from None
        except (httpx.RequestError, ValueError):
            raise RPCError(operation) from None

    def read(self, name, *, helper=False):
        mac = self.read_mac.read_bytes()
        assert_read_only(mac, helper=helper)
        return self._request("GET", READS[name], mac, operation=name)

    def network(self):
        chains = self.read("GetInfo").get("chains", [])
        if len(chains) != 1 or chains[0].get("chain") != "bitcoin":
            raise ValueError("비트코인 네트워크를 확인할 수 없습니다.")
        return chains[0]["network"]

    def require_test_network(self):
        network = self.network()
        if network not in TEST_CHAINS:
            raise ValueError(WRITE_GUARD)
        return network

    def require_regtest(self):
        if self.network() != "regtest":
            raise ValueError("지급 시험은 로컬 regtest에서만 지원합니다.")

    def owner(self, method, path, body=None):
        allowed = {
            ("POST", "/v1/peers"), ("GET", "/v1/channels/backup"),
            ("POST", "/v2/invoices/hodl"), ("POST", "/v2/invoices/settle"),
            ("POST", "/v2/invoices/cancel"),
        }
        if ((method, path) not in allowed
                and not (method == "GET" and re.fullmatch(r"/v1/invoice/[a-f0-9]{64}", path))
                and not (method == "DELETE" and re.fullmatch(r"/v1/macaroon/[1-9][0-9]{0,18}", path))):
            raise ValueError("허용되지 않은 노드 작업입니다.")
        if path.startswith(("/v2/invoices/", "/v1/invoice/")):
            self.require_regtest()
        else:
            self.require_test_network()
        if self.admin_mac is None:
            raise ValueError("주인 권한 파일을 지정하세요.")
        return self._request(method, path, self.admin_mac.read_bytes(),
                             body=body, operation="LND 주인 작업")

    def bake(self, root_id, seconds, output, names):
        network = self.require_test_network()
        if self.admin_mac is None or not self.grpc:
            raise ValueError("주인 권한과 LND gRPC 주소가 필요합니다.")
        endpoint("https://" + self.grpc, "https")
        command = [self.lncli, f"--rpcserver={self.grpc}", f"--network={network}",
                   f"--tlscertpath={self.cert}", f"--macaroonpath={self.admin_mac}",
                   "bakemacaroon", f"--root_key_id={root_id}", f"--timeout={seconds}",
                   "--ip_address=127.0.0.1", f"--save_to={output}"]
        command.extend("uri:/lnrpc.Lightning/" + name for name in names)
        result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=10, check=False)
        if result.returncode:
            raise RPCError("bakemacaroon")
        output.chmod(0o600)

    def revoke(self, root_id):
        self.owner("DELETE", f"/v1/macaroon/{root_id}")

    # Paid case without shared credentials. Payer calls use this node's own
    # executor macaroon (admin_mac); receiver calls use the helper's own invoice
    # macaroon. Both are regtest-only and never accept a free-form path.
    def _scoped_mac(self):
        if self.admin_mac is None:
            raise ValueError("이 노드의 결제 권한 파일을 지정하세요.")
        return self.admin_mac.read_bytes()

    def decode_invoice(self, payment_request):
        _payment_request(payment_request)
        self.require_regtest()
        return self._request("GET", f"/v1/payreq/{payment_request}", self._scoped_mac(),
                             operation="DecodePayReq")

    def send_payment(self, payment_request, *, timeout_seconds, read_seconds):
        """Start one SendPaymentV2 from this node and yield its updates.

        Fee limit is always 0 sat and the payment is never split."""
        _payment_request(payment_request)
        if (type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 600
                or not 1 <= read_seconds <= 3_600):
            raise ValueError("결제 시간 제한이 범위를 벗어났습니다.")
        self.require_regtest()
        return self._stream("POST", "/v2/router/send", self._scoped_mac(), {
            "payment_request": payment_request, "timeout_seconds": timeout_seconds,
            "fee_limit_sat": "0", "max_parts": 1, "no_inflight_updates": False,
        }, read_seconds, "SendPaymentV2")

    def track_payment(self, payment_hash):
        """Current state of this node's own payment for the hash (first TrackPaymentV2 update)."""
        if not isinstance(payment_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", payment_hash):
            raise ValueError("결제 해시 형식이 아닙니다.")
        self.require_regtest()
        key = base64.urlsafe_b64encode(bytes.fromhex(payment_hash)).decode()
        for update in self._stream("GET", f"/v2/router/track/{key}", self._scoped_mac(),
                                   None, 5, "TrackPaymentV2"):
            return update
        raise RPCError("TrackPaymentV2")

    def receiver(self, method, path, body=None):
        """The helper's own node: hold-invoice calls only."""
        allowed = {("POST", "/v2/invoices/hodl"), ("POST", "/v2/invoices/settle"),
                   ("POST", "/v2/invoices/cancel")}
        if ((method, path) not in allowed
                and not (method == "GET" and re.fullmatch(r"/v1/invoice/[a-f0-9]{64}", path))):
            raise ValueError("허용되지 않은 노드 작업입니다.")
        self.require_regtest()
        return self._request(method, path, self._scoped_mac(), body=body,
                             operation="LND 수취 작업")

    def _stream(self, method, path, mac, body, read_seconds, operation):
        try:
            with self._client(mac) as client:
                with client.stream(method, path, json=body,
                                   timeout=httpx.Timeout(5, read=read_seconds)) as response:
                    response.raise_for_status()
                    for line in response.iter_lines():
                        if not line:
                            continue
                        data = json.loads(line)
                        if not isinstance(data, dict) or "error" in data:
                            error = data.get("error") if isinstance(data, dict) else None
                            raise RPCError(operation, (error or {}).get("http_code"))
                        yield data.get("result") or {}
        except httpx.HTTPStatusError as exc:
            raise RPCError(operation, exc.response.status_code) from None
        except (httpx.RequestError, httpx.StreamError, ValueError):
            raise RPCError(operation) from None


@dataclass(frozen=True)
class Core:
    url: str
    credential: Path
    owner_credential: Path | None = None

    def _call(self, credential, method, params):
        username, password = credential.read_text().strip().split(":", 1)
        try:
            with httpx.Client(trust_env=False, timeout=5) as client:
                response = client.post(endpoint(self.url, "http"), auth=(username, password),
                                       json={"jsonrpc": "2.0", "id": "nrk", "method": method,
                                             "params": list(params)})
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise RPCError(method, exc.response.status_code) from None
        except (httpx.RequestError, ValueError):
            raise RPCError(method) from None
        if data.get("error"):
            raise RPCError(method, data["error"]["code"])
        return data["result"]

    def read(self, method):
        if method not in {"getblockchaininfo", "getnetworkinfo"}:
            raise ValueError("허용되지 않은 조회입니다.")
        return self._call(self.credential, method, ())

    def enable_network(self):
        if self.read("getblockchaininfo")["chain"] not in TEST_CHAINS:
            raise ValueError(WRITE_GUARD)
        if not self.owner_credential:
            raise ValueError("실행기 권한 파일을 확인하세요.")
        return self._call(self.owner_credential, "setnetworkactive", (True,))


def config(path, *, owner=False):
    data = json.loads(Path(path).read_text())
    ln = data["lnd"]
    core = data["core"]
    lnd = Lnd(ln["url"], Path(ln["cert"]), Path(ln["read_mac"]),
              Path(ln["admin_mac"]) if owner else None, ln.get("grpc"),
              ln.get("lncli", "lncli"))
    bitcoin = Core(core["url"], Path(core["credential"]),
                   Path(core["owner_credential"]) if owner else None)
    return data, lnd, bitcoin


def _payment_request(value):
    if not isinstance(value, str) or not re.fullmatch(r"ln[a-z0-9]{10,2000}", value):
        raise ValueError("라이트닝 인보이스 형식이 아닙니다.")


def peer_address(value):
    match = re.fullmatch(r"(0[23][0-9a-f]{64})@(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+):([0-9]{1,5})", value)
    if not match or not 1 <= int(match[3]) <= 65535:
        raise ValueError("등록된 상대 주소가 필요합니다.")
    if match[2].startswith("["):
        ipaddress.IPv6Address(match[2][1:-1])
    return match[1], value.split("@", 1)[1]
