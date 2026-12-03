"""AES-256-GCM（鍵は合言葉から PBKDF2-SHA256 で生成）で JSON を暗号化・復号する。
ブラウザ側（docs/index.html）の WebCrypto と同じ形式。"""
import base64
import json
import os
import sys

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITER = 200_000


def _key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER)
    return kdf.derive(passphrase.encode())


def encrypt(obj, passphrase: str) -> str:
    salt, iv = os.urandom(16), os.urandom(12)
    ct = AESGCM(_key(passphrase, salt)).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)})


def decrypt(text: str, passphrase: str):
    d = json.loads(text)
    u = base64.b64decode
    pt = AESGCM(_key(passphrase, u(d["salt"]))).decrypt(u(d["iv"]), u(d["ct"]), None)
    return json.loads(pt)


if __name__ == "__main__":
    # 使い方: python cryptbox.py enc|dec 入力 出力   （合言葉は環境変数 PASSPHRASE）
    mode, src, dst = sys.argv[1:4]
    pw = os.environ["PASSPHRASE"]
    data = open(src, encoding="utf-8").read()
    out = encrypt(json.loads(data), pw) if mode == "enc" else json.dumps(decrypt(data, pw), ensure_ascii=False, indent=1)
    open(dst, "w", encoding="utf-8").write(out)
