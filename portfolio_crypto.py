# -*- coding: utf-8 -*-
"""
보유 내역(감시 규칙) 암호화 / 복호화

공개 저장소에 보유 내역을 올리되 아무도 읽지 못하게 한다.
  - 암호화: 저장소의 공개키 portfolio_pub.pem 으로 한다. 공개키만 있으면 누구나(Claude 포함) 내용을 '바꿀' 수 있지만 '읽을' 수는 없다.
  - 복호화: 개인키는 GitHub Secrets의 PORTFOLIO_KEY 에만 있다. Actions 실행 중에만 풀린다.
방식: 무작위 AES-256-GCM 키로 내용을 암호화하고, 그 키를 RSA-OAEP(SHA-256)로 감싼다.

사용법
  python portfolio_crypto.py encrypt portfolio.json      → portfolio.enc 생성 (저장소에 커밋)
  PORTFOLIO_KEY=... python portfolio_crypto.py decrypt   → 화면에 출력 (PC에서 확인용)
"""
import base64
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
PUB = BASE / "portfolio_pub.pem"
ENC = BASE / "portfolio.enc"


def encrypt(plain: bytes, pub_pem: bytes) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
    pub = serialization.load_pem_public_key(pub_pem)
    wrapped = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    ct = AESGCM(key).encrypt(nonce, plain, None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "k": b(wrapped), "n": b(nonce), "c": b(ct)})


def decrypt(blob: str, priv_pem: str) -> bytes:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = json.loads(blob)
    u = base64.b64decode
    priv = serialization.load_pem_private_key(priv_pem.strip().encode(), password=None)
    key = priv.decrypt(u(d["k"]), padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return AESGCM(key).decrypt(u(d["n"]), u(d["c"]), None)


def load_encrypted():
    """PORTFOLIO_KEY와 portfolio.enc가 모두 있으면 복호화한 JSON 문자열, 아니면 None."""
    priv = os.environ.get("PORTFOLIO_KEY", "")
    if not priv.strip() or not ENC.exists():
        return None
    return decrypt(ENC.read_text(encoding="utf-8"), priv).decode("utf-8")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "encrypt":
        src = Path(sys.argv[2]).read_bytes()
        json.loads(src)  # 형식 확인
        ENC.write_text(encrypt(src, PUB.read_bytes()), encoding="utf-8")
        print(f"암호화 완료: {ENC.name}")
    elif len(sys.argv) >= 2 and sys.argv[1] == "decrypt":
        print(load_encrypted() or "PORTFOLIO_KEY 또는 portfolio.enc가 없습니다.")
    else:
        print(__doc__)
