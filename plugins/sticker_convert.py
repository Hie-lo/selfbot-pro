"""
پلاگین تبدیل استیکر به عکس/گیف
کامند: .استیکر (ریپلای روی استیکر)
"""

import asyncio
import os
import subprocess
from telethon import events
from plugins.base import BasePlugin
from core.error_messages import humanize_error
from core.media import fast_download_media, fast_send_file
from config import DOWNLOADS_DIR


def _convert_webp_to_png(src_path: str, dst_path: str) -> None:
    """تبدیل همگام استیکر ثابت به PNG داخل ترد جداگانه با بستن خودکار فایل."""
    from PIL import Image

    with Image.open(src_path) as img:
        img.convert("RGBA").save(dst_path, "PNG")


def _run_ffmpeg_sync(args: list[str], timeout: int = 30) -> bool:
    """اجرای subprocess همگام ffmpeg داخل ترد جداگانه بدون بلاک شدن event loop."""
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


async def _run_ffmpeg(args: list[str], timeout: int = 30) -> bool:
    return await asyncio.to_thread(_run_ffmpeg_sync, args, timeout)


class StickerConvertPlugin(BasePlugin):
    name = "sticker_convert"
    description = "تبدیل استیکر"
    always_on = True

    async def start(self):

        async def convert_cmd(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "sticker_convert"):
                return
            if not event.is_reply:
                await event.delete()
                await self.client.send_message(
                    event.chat_id, "❌ این دستور را روی یک استیکر ریپلای کن تا تبدیل شود."
                )
                return

            reply = await event.get_reply_message()
            if not reply or not reply.sticker:
                await event.delete()
                await self.client.send_message(
                    event.chat_id, "❌ این پیام استیکر نیست؛ روی یک استیکر ریپلای کن."
                )
                return

            await event.delete()

            folder = os.path.join(DOWNLOADS_DIR, "stickers")
            os.makedirs(folder, exist_ok=True)
            temp_files: list[str] = []

            try:
                fp = await fast_download_media(self.client, reply, folder)
                if not fp:
                    await self.client.send_message(
                        event.chat_id, "❌ دانلود فایل استیکر انجام نشد؛ لطفاً دوباره امتحان کن."
                    )
                    return
                temp_files.append(fp)

                stem, ext = os.path.splitext(fp)
                ext = ext.lower()

                if ext == ".webp":
                    png_path = f"{stem}.png"
                    temp_files.append(png_path)
                    await asyncio.to_thread(_convert_webp_to_png, fp, png_path)
                    await fast_send_file(
                        self.client,
                        event.chat_id,
                        png_path,
                        caption="🖼 تبدیل شد",
                        force_document=False,
                        reply_to=reply.id,
                    )

                elif ext == ".webm":
                    gif_path = f"{stem}.gif"
                    temp_files.append(gif_path)
                    ok = await _run_ffmpeg([
                        "ffmpeg", "-y",
                        "-i", fp,
                        "-vf", "fps=15,scale=256:-1:flags=lanczos",
                        "-loop", "0",
                        gif_path,
                    ])
                    if ok and os.path.exists(gif_path) and os.path.getsize(gif_path) > 0:
                        await fast_send_file(
                            self.client,
                            event.chat_id,
                            gif_path,
                            caption="🎬 تبدیل شد",
                            force_document=False,
                            supports_streaming=True,
                            reply_to=reply.id,
                        )
                    else:
                        mp4_path = f"{stem}.mp4"
                        temp_files.append(mp4_path)
                        ok_mp4 = await _run_ffmpeg([
                            "ffmpeg", "-y",
                            "-i", fp,
                            "-c:v", "libx264",
                            "-pix_fmt", "yuv420p",
                            "-an",
                            mp4_path,
                        ])
                        if ok_mp4 and os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0:
                            await fast_send_file(
                                self.client,
                                event.chat_id,
                                mp4_path,
                                caption="🎬 تبدیل شد",
                                force_document=False,
                                supports_streaming=True,
                                reply_to=reply.id,
                            )
                        else:
                            await fast_send_file(
                                self.client,
                                event.chat_id,
                                fp,
                                caption="📎 فایل استیکر (ffmpeg نصب نیست)",
                                force_document=True,
                                reply_to=reply.id,
                            )

                elif ext == ".tgs":
                    await fast_send_file(
                        self.client,
                        event.chat_id,
                        fp,
                        caption="📦 استیکر متحرک TGS",
                        force_document=True,
                        reply_to=reply.id,
                    )

                else:
                    await fast_send_file(
                        self.client,
                        event.chat_id,
                        fp,
                        caption="📎 فایل استیکر",
                        force_document=True,
                        reply_to=reply.id,
                    )

                self.logger.info("Sticker converted")

            except ImportError:
                self.logger.error("Sticker convert failed: Pillow not installed")
                await self.client.send_message(
                    event.chat_id,
                    "❌ تبدیل استیکر موقتاً روی سرور در دسترس نیست؛ لطفاً کمی بعد دوباره امتحان کن.",
                )
            except Exception as e:
                self.logger.error(f"Convert error: {e}")
                await self.client.send_message(
                    event.chat_id, f"❌ {humanize_error(e, action='تبدیل استیکر')}"
                )
            finally:
                for p in temp_files:
                    if p and os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass

        self._add_handler(
            convert_cmd,
            events.NewMessage(pattern=r"^\.استیکر$", outgoing=True),
        )

        self.logger.info("loaded")
