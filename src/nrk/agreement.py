"""Canonical Ed25519 agreements and an encrypted journal for disposable regtest holds."""

import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CRITERION = "both-active-same-height-preserve-channels-and-balance-v1"


@dataclass(frozen=True)
class Agreement:
    owner_signature: bytes
    helper_signature: bytes

    @staticmethod
    def payload(terms, proposal, owner_key, helper_key):
        return json.dumps({
            "protocol": "nrk-agreement-v1", "criterion": CRITERION,
            "terms": asdict(terms), "proposal": proposal,
            "owner_key": owner_key.public_bytes_raw().hex(),
            "helper_key": helper_key.public_bytes_raw().hex(),
        }, sort_keys=True, separators=(",", ":")).encode()

    def verify(self, terms, proposal, owner_key, helper_key):
        if owner_key.public_bytes_raw() == helper_key.public_bytes_raw():
            raise ValueError("주인과 돕는 사람의 서명 키는 달라야 합니다.")
        payload = self.payload(terms, proposal, owner_key, helper_key)
        try:
            owner_key.verify(self.owner_signature, payload)
            helper_key.verify(self.helper_signature, payload)
        except (InvalidSignature, TypeError):
            raise ValueError("두 사람이 서명한 확인 조건과 일치하지 않습니다.") from None


class HoldJournal:
    """One exclusive record per case. Keep the AES key outside the journal."""

    def __init__(self, directory: Path, key: bytes):
        self.directory = directory
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.geteuid()):
            raise ValueError("지급 기록은 운영자 전용 폴더에 저장해야 합니다.")
        self.cipher = AESGCM(key)

    def path(self, case_id):
        if not re.fullmatch(r"[a-f0-9]{32}|[a-f0-9]{64}", case_id):
            raise ValueError("사건 번호를 확인하세요.")
        return self.directory / f"{case_id}.hold"

    def save(self, terms, receiver, preimage):
        path = self.path(terms.case_id)
        payload = json.dumps({
            "terms": asdict(terms), "receiver": receiver, "preimage": preimage.hex(),
        }, separators=(",", ":")).encode()
        nonce = secrets.token_bytes(12)
        record = nonce + self.cipher.encrypt(nonce, payload, path.name.encode())
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def pending(self, case_id):
        path = self.path(case_id)
        record = path.read_bytes()
        payload = json.loads(self.cipher.decrypt(record[:12], record[12:], path.name.encode()))
        return payload["receiver"], hashlib.sha256(bytes.fromhex(payload["preimage"])).digest()
