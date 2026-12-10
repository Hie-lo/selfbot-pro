"""
تست واحد برای انتقال موازی و پاکسازی Recents (core/media.py):
  • fast_upload_file (<1MB / 1..10MB MD5 / >10MB Big) و fast_download_media (4 کارگر)
  • cleanup_recents برای استیکر (SaveRecentStickerRequest با attached=False)،
    گیف (DocumentAttributeAnimated) و ویدیوی متحرک (DocumentAttributeVideo)
  • مقاومت cleanup_recents و unsave_by_reference در برابر خطاهای خام تلگرام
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
from telethon.errors import MediaInvalidError
from telethon.tl.functions.messages import SaveGifRequest, SaveRecentStickerRequest
from core.media import (
    cleanup_recents,
    fast_download_media,
    fast_upload_file,
    sanitize_media,
    send_media_clean,
    unsave_by_reference,
)


class _FakeTransferClient:
    _get_kind_and_names = staticmethod(DownloadMethods._get_kind_and_names)
    _get_proper_filename = staticmethod(DownloadMethods._get_proper_filename)

    def __init__(self, remote_blob: bytes = b"", raise_on_unsave: bool = False,
                 raise_media_invalid: bool = False):
        self.remote_blob = remote_blob
        self.uploaded_parts: dict[int, bytes] = {}
        self.upload_calls = []
        self.requests = []
        self.sent_messages = []
        self.sent_files = []
        self.raise_on_unsave = raise_on_unsave
        self.raise_media_invalid = raise_media_invalid

    async def send_message(self, dest, text, **kwargs):
        self.sent_messages.append((dest, text))
        return True

    async def send_file(self, dest, media, **kwargs):
        if self.raise_media_invalid:
            raise MediaInvalidError(None)
        self.sent_files.append((dest, media))
        return True

    async def upload_file(self, file_path, *, part_size_kb=None, **kwargs):
        self.upload_calls.append((file_path, part_size_kb))
        return types.InputFile(1, 1, os.path.basename(file_path), "d41d8cd98f00b204e9800998ecf8427e")

    async def __call__(self, req):
        if isinstance(req, (SaveGifRequest, SaveRecentStickerRequest)):
            self.requests.append(req)
            if self.raise_on_unsave:
                raise RuntimeError("Telegram rejected unsave")
            return True
        self.uploaded_parts[req.file_part] = req.bytes
        return True

    async def iter_download(self, doc, *, offset=0, limit=1, request_size=524288, **kwargs):
        yield self.remote_blob[offset : offset + request_size]


def _make_doc_media(doc_id: int, attrs: list):
    return types.MessageMediaDocument(
        document=types.Document(
            id=doc_id,
            access_hash=doc_id * 10,
            file_reference=b"ref",
            date=None,
            mime_type="application/octet-stream",
            size=1024,
            dc_id=2,
            attributes=attrs,
        )
    )


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        small = os.path.join(tmp, "small.bin")
        with open(small, "wb") as f:
            f.write(b"abc" * 100)
        c1 = _FakeTransferClient()
        await fast_upload_file(c1, small)
        assert c1.upload_calls and c1.upload_calls[0][1] == 512

        mid_data = os.urandom(1_300_000)
        mid = os.path.join(tmp, "mid.bin")
        with open(mid, "wb") as f:
            f.write(mid_data)
        c2 = _FakeTransferClient()
        res_mid = await fast_upload_file(c2, mid)
        assert res_mid.parts == 3
        assert res_mid.md5_checksum == hashlib.md5(mid_data).hexdigest()
        assert b"".join(c2.uploaded_parts[i] for i in range(res_mid.parts)) == mid_data

        big_data = (b"SELFBOTPRO-CHUNK" * ((11 * 1024 * 1024) // 16 + 1))[: 10_600_000]
        big = os.path.join(tmp, "big.bin")
        with open(big, "wb") as f:
            f.write(big_data)
        c3 = _FakeTransferClient()
        res_big = await fast_upload_file(c3, big)
        assert isinstance(res_big, types.InputFileBig)
        assert b"".join(c3.uploaded_parts[i] for i in range(res_big.parts)) == big_data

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

    # 5) Recents cleanup برای استیکر، گیف و ویدیو (با attached=False و unsave=True)
    rc = _FakeTransferClient()
    sticker_media = _make_doc_media(101, [types.DocumentAttributeSticker("", types.InputStickerSetEmpty())])
    gif_media = _make_doc_media(102, [types.DocumentAttributeAnimated()])
    vid_media = _make_doc_media(103, [types.DocumentAttributeVideo(1.0, 320, 240, nosound=True)])

    assert await cleanup_recents(rc, sticker_media) is True
    assert isinstance(rc.requests[-1], SaveRecentStickerRequest)
    assert rc.requests[-1].unsave is True and rc.requests[-1].attached is False

    assert await cleanup_recents(rc, gif_media) is True
    assert isinstance(rc.requests[-1], SaveGifRequest) and rc.requests[-1].unsave is True

    assert await cleanup_recents(rc, vid_media) is True
    assert isinstance(rc.requests[-1], SaveGifRequest) and rc.requests[-1].unsave is True

    # 6) در صورت خطای Raw API نباید کرش کند
    rc_err = _FakeTransferClient(raise_on_unsave=True)
    assert await cleanup_recents(rc_err, sticker_media, gif_media) is False
    assert await unsave_by_reference(rc_err, 99, 88, b"ref", "استیکر") is False

    # 7) فیلتر مدیای غیرقابل‌ارسال + fallback متنی روی MediaInvalidError
    for bad in (
        types.MessageMediaWebPage(types.WebPageEmpty(1)),
        types.MessageMediaGame(types.Game(1, 2, "g", "t", "d", types.PhotoEmpty(1))),
        types.MessageMediaInvoice("t", "d", types.Invoice("USD", []), 1, False),
        types.MessageMediaUnsupported(),
        types.MessageMediaEmpty(),
    ):
        assert sanitize_media(bad) is None
        wc = _FakeTransferClient()
        await send_media_clean(wc, 42, bad, caption="https://example.com")
        assert len(wc.sent_files) == 0 and wc.sent_messages == [(42, "https://example.com")]

    from plugins.anti_delete import _extract_light_media
    assert _extract_light_media(types.MessageMediaWebPage(types.WebPageEmpty(1))) == (None, "", None)

    mc = _FakeTransferClient(raise_media_invalid=True)
    await send_media_clean(mc, 42, sticker_media, caption="fallback body")
    assert mc.sent_messages == [(42, "fallback body")]

    print("Fast transfer & recents cleanup unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
