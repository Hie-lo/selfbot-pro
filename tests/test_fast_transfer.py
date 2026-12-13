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
                 raise_media_invalid: bool = False, raise_on_forward: bool = False):
        self.remote_blob = remote_blob
        self.uploaded_parts: dict[int, bytes] = {}
        self.upload_calls = []
        self.requests = []
        self.sent_messages = []
        self.sent_files = []
        self.forwarded_messages = []
        self.raise_on_unsave = raise_on_unsave
        self.raise_media_invalid = raise_media_invalid
        self.raise_on_forward = raise_on_forward

    async def send_message(self, dest, text, **kwargs):
        self.sent_messages.append((dest, text))
        return True

    async def send_file(self, dest, media, **kwargs):
        if self.raise_media_invalid:
            raise MediaInvalidError(None)
        self.sent_files.append((dest, media, kwargs.get("caption")))
        if isinstance(media, list):
            return [type("_M", (), {"id": i + 1, "media": None})() for i in range(len(media))]
        return True

    async def forward_messages(self, dest, messages=None, from_peer=None, **kwargs):
        if self.raise_on_forward:
            raise MediaInvalidError(None)
        self.forwarded_messages.append((dest, messages, from_peer))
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

    # 8) استخراج امن Photo/Document از MessageMediaWebPage
    from datetime import datetime, timezone
    wp_photo = types.Photo(
        id=9001, access_hash=1, file_reference=b"p", date=datetime.now(timezone.utc),
        sizes=[], dc_id=2,
    )
    wp_with_photo = types.MessageMediaWebPage(
        types.WebPage(id=1, url="https://example.com", display_url="example.com", hash=0, photo=wp_photo)
    )
    extracted_photo = sanitize_media(wp_with_photo)
    assert isinstance(extracted_photo, types.MessageMediaPhoto) and extracted_photo.photo.id == 9001

    wp_with_doc = types.MessageMediaWebPage(
        types.WebPage(id=2, url="https://example.com/a.mp4", display_url="example.com", hash=0, document=gif_media.document)
    )
    extracted_doc = sanitize_media(wp_with_doc)
    assert isinstance(extracted_doc, types.MessageMediaDocument) and extracted_doc.document.id == gif_media.document.id

    # 9) ارسال آلبوم (لیست مدیا) در یک تماس + دسته‌بندی بیش از 10 آیتم
    from core.media import fast_send_file
    ac = _FakeTransferClient()
    album_items = [sticker_media, gif_media]
    await send_media_clean(ac, 42, album_items, caption=["cap1", "cap2"])
    assert len(ac.sent_files) == 1
    assert ac.sent_files[0][0] == 42 and isinstance(ac.sent_files[0][1], list) and len(ac.sent_files[0][1]) == 2
    assert ac.sent_files[0][2] == ["cap1", "cap2"]

    ac12 = _FakeTransferClient()
    await fast_send_file(ac12, 42, [sticker_media] * 12, caption=[f"c{i}" for i in range(12)])
    assert len(ac12.sent_files) == 2
    assert len(ac12.sent_files[0][1]) == 10 and len(ac12.sent_files[1][1]) == 2
    assert ac12.sent_files[0][2] == [f"c{i}" for i in range(10)]
    assert ac12.sent_files[1][2] == ["c10", "c11"]

    # 10) Story / MediaInvalidError -> forward_messages fallback -> text fallback
    story_media = types.MessageMediaStory(peer=types.PeerUser(10), id=77)
    assert sanitize_media(story_media) is story_media
    fc = _FakeTransferClient(raise_media_invalid=True, raise_on_forward=False)
    fake_msg = type("Msg", (), {"id": 77, "media": story_media})()
    await send_media_clean(fc, 42, story_media, caption="story cap", source_msg=fake_msg, source_chat=10)
    assert len(fc.forwarded_messages) == 1 and fc.forwarded_messages[0] == (42, [fake_msg], 10)
    assert fc.sent_messages == []

    fc_fail = _FakeTransferClient(raise_media_invalid=True, raise_on_forward=True)
    await send_media_clean(fc_fail, 42, story_media, caption="story fallback text", source_msg=fake_msg, source_chat=10)
    assert fc_fail.sent_messages == [(42, "story fallback text")]

    # 11) ارسال آلبوم در AntiDeletePlugin._send_deleted_album
    from plugins.anti_delete import AntiDeletePlugin, _extract_light_media
    import plugins.anti_delete as ad_mod

    ad_client = _FakeTransferClient()
    ad = AntiDeletePlugin(ad_client, 1)
    ad.my_id = 999
    orig_resolve = ad_mod.resolve_storage_peer

    async def _fake_resolve(*_args, **_kwargs):
        return "me"

    ad_mod.resolve_storage_peer = _fake_resolve
    try:
        lm1, kind1, _ = _extract_light_media(sticker_media)
        lm2, kind2, _ = _extract_light_media(gif_media)
        items = [
            {
                "id": 101, "chat_id": 555, "sender_id": 555, "sender_name": "Test",
                "username": "testu", "phone": "", "is_private": True,
                "text": "slide 1", "has_media": True, "media": lm1,
                "media_kind": kind1, "orig_kind": "", "media_row": None,
                "grouped_id": 7777,
            },
            {
                "id": 102, "chat_id": 555, "sender_id": 555, "sender_name": "Test",
                "username": "testu", "phone": "", "is_private": True,
                "text": "", "has_media": True, "media": lm2,
                "media_kind": kind2, "orig_kind": "", "media_row": None,
                "grouped_id": 7777,
            },
        ]
        await ad._send_deleted_album(items)
        assert len(ad_client.sent_files) == 1 and isinstance(ad_client.sent_files[0][1], list)
        assert len(ad_client.sent_files[0][1]) == 2
    finally:
        ad_mod.resolve_storage_peer = orig_resolve

    # 12) اعتبارسنجی لینک‌های تلگرام با پارامتر کوئری (?single, ?thread=89) و تاپیک
    from core.security import validate_telegram_link, validate_telegram_chat_link, extract_invite_hash
    assert validate_telegram_link("https://t.me/pishiiii_nia/259?single") == ("pishiiii_nia", 259)
    assert validate_telegram_link("https://t.me/username/123?single") == ("username", 123)
    assert validate_telegram_link("https://t.me/c/12345/67?thread=89") == ("12345", 67)
    assert validate_telegram_link("https://t.me/c/12345/10/67?single") == ("12345", 67)
    assert validate_telegram_link("t.me/pishiiii_nia/259/?single#frag") == ("pishiiii_nia", 259)
    assert validate_telegram_link("https://t.me/c/12345") is None
    assert validate_telegram_link("https://t.me/joinchat/123456") is None
    assert validate_telegram_chat_link("https://t.me/pishiiii_nia/259?single") == "pishiiii_nia"
    assert validate_telegram_chat_link("https://t.me/c/12345/67?thread=89") == "12345"
    assert extract_invite_hash("https://t.me/+AbCdEfGhIj?single") == "AbCdEfGhIj"

    # 13) پاکسازی Recents همیشه فعال است حتی اگر mode='off' پاس داده شود + حذف از پنل و راهنما
    uncond_c = _FakeTransferClient()
    sent_sticker = types.Message(
        id=99,
        peer_id=types.PeerUser(42),
        date=datetime.now(timezone.utc),
        message="",
        media=sticker_media,
    )

    async def _send_sticker_ret(dest, media, **kwargs):
        uncond_c.sent_files.append((dest, media, kwargs.get("caption")))
        return sent_sticker

    uncond_c.send_file = _send_sticker_ret
    await send_media_clean(uncond_c, 42, sticker_media, mode="off")
    assert any(isinstance(req, SaveRecentStickerRequest) and req.unsave for req in uncond_c.requests)

    from bot import help_content as _H
    from bot.keyboards import storage_menu_kb
    assert "recents" not in _H.SECTIONS
    assert ".recents" not in _H.SECTIONS["commands"]["text"]
    assert "recents_clear" not in str(storage_menu_kb(allowed_features={"anti_delete", "anti_edit", "timed_saver", "save_from_link", "channel_monitor"}))

    print("Fast transfer & recents cleanup unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
