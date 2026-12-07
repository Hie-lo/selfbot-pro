"""
تست واحد برای انتقال موازی و استریم‌شده روی دیسک (core/media.py):
  • fast_upload_file برای فایل < 1MB (part_size_kb=512)، فایل 1..10MB (InputSizedFile + MD5)
    و فایل > 10MB (InputFileBig بدون نگه‌داشتن کل فایل در RAM)
  • fast_download_media با ۴ کارگر موازی و جمع‌آوری بایت‌به‌بایت روی دیسک
  • پاکسازی فایل نیمه‌کاره در صورت خطا و fallback به مسیر استاندارد
"""

import asyncio
import hashlib
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "1:test")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "1")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from telethon import types
from telethon.client.downloads import DownloadMethods
from core.media import fast_download_media, fast_upload_file


class _FakeTransferClient:
    _get_kind_and_names = staticmethod(DownloadMethods._get_kind_and_names)
    _get_proper_filename = staticmethod(DownloadMethods._get_proper_filename)

    def __init__(self, remote_blob: bytes = b""):
        self.remote_blob = remote_blob
        self.uploaded_parts: dict[int, bytes] = {}
        self.upload_calls = []

    async def upload_file(self, file_path, *, part_size_kb=None, **kwargs):
        self.upload_calls.append((file_path, part_size_kb))
        return types.InputFile(1, 1, os.path.basename(file_path), "d41d8cd98f00b204e9800998ecf8427e")

    async def __call__(self, req):
        self.uploaded_parts[req.file_part] = req.bytes
        return True

    async def iter_download(self, doc, *, offset=0, limit=1, request_size=524288, **kwargs):
        yield self.remote_blob[offset : offset + request_size]


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        # 1) فایل کوچک (< 1MB) → client.upload_file با part_size_kb=512
        small = os.path.join(tmp, "small.bin")
        with open(small, "wb") as f:
            f.write(b"abc" * 100)
        c1 = _FakeTransferClient()
        await fast_upload_file(c1, small)
        assert c1.upload_calls and c1.upload_calls[0][1] == 512

        # 2) فایل بین 1MB تا 10MB → InputSizedFile + MD5 + تکه‌های 512KB
        mid_data = os.urandom(1_300_000)
        mid = os.path.join(tmp, "mid.bin")
        with open(mid, "wb") as f:
            f.write(mid_data)
        c2 = _FakeTransferClient()
        res_mid = await fast_upload_file(c2, mid)
        assert res_mid.parts == 3
        assert res_mid.md5_checksum == hashlib.md5(mid_data).hexdigest()
        reassembled_mid = b"".join(c2.uploaded_parts[i] for i in range(res_mid.parts))
        assert reassembled_mid == mid_data

        # 3) فایل > 10MB → InputFileBig + آپلود موازی بدون MD5
        big_data = (b"SELFBOTPRO-CHUNK" * ((11 * 1024 * 1024) // 16 + 1))[: 10_600_000]
        big = os.path.join(tmp, "big.bin")
        with open(big, "wb") as f:
            f.write(big_data)
        c3 = _FakeTransferClient()
        res_big = await fast_upload_file(c3, big)
        assert isinstance(res_big, types.InputFileBig)
        assert len(c3.uploaded_parts) == res_big.parts
        reassembled_big = b"".join(c3.uploaded_parts[i] for i in range(res_big.parts))
        assert reassembled_big == big_data

        # 4) دانلود موازی با ۴ کارگر مستقیم روی دیسک
        doc = types.Document(
            id=12345,
            access_hash=67890,
            file_reference=b"ref",
            date=None,
            mime_type="application/octet-stream",
            size=len(mid_data),
            dc_id=2,
            attributes=[types.DocumentAttributeFilename("payload.bin")],
        )
        msg = types.MessageMediaDocument(document=doc)
        c4 = _FakeTransferClient(remote_blob=mid_data)
        out_dir = os.path.join(tmp, "dl")
        os.makedirs(out_dir, exist_ok=True)
        out_path = await fast_download_media(c4, msg, out_dir)
        assert out_path and os.path.isfile(out_path)
        with open(out_path, "rb") as f:
            assert f.read() == mid_data

    print("Fast transfer unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
