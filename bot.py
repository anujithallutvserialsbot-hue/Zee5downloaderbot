import os
import re
import time
import json
import base64
import asyncio
import logging
from base64 import b64encode
from urllib.parse import urlparse

import aiohttp
import unidecode
import titlecase
from Crypto.Cipher import AES
from Crypto.Util import Padding
from pywidevine.decrypt.wvdecrypt import WvDecrypt
import yt_dlp
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery

# Configure logging
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# Environment variables and bot configuration variables
API_ID = os.environ.get("API_ID")
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
SUNNXT_CLIENT_ID = os.environ.get("SUNNXT_CLIENT_ID", "YOUR_CLIENT_KEY")
SUNNXT_DEVICE_ID = os.environ.get("SUNNXT_DEVICE_ID", "YOUR_DEVICE_ID")

# Admin user IDs list
ADMINS = [
    int(x.strip())
    for x in os.environ.get("ADMINS", "").split(",")
    if x.strip().isdigit()
]

# Available video qualities in ascending order
AVAILABLE_QUALITIES = ["144", "180", "240", "360", "480", "720", "1080"]

API = "https://api.sunnxt.com"
PWA_API = "https://pwaapi.sunnxt.com"
WV_UUID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"

# Dictionary to store user data
USER_DATA = {}

# Set up event loop
try:
    loop = asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# Pyrogram client initialization
app = Client(
    "sunnxt_downloader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def clean_title(x: str) -> str:
    for a, b in ((" : ", " - "), (": ", " - "), (":", " - "), ("&", "and"),
                 ("+", ""), (";", ""), ("[", ""), ("]", ""), ("'", ""),
                 ("/", "-"), ("*", "x"), ("<", ""), (">", ""), ("|", ""),
                 ("~", ""), ("#", ""), ("%", ""), ("{", ""), ("}", ""),
                 (",", ""), ("?", "")):
        x = x.replace(a, b)
    return titlecase.titlecase(x)


def parse_url(url: str):
    """
    /detail/<show>                -> (show, None)
    /detail/<show>/0              -> (show, None)
    /detail/<show>/<episode>      -> (show, episode)
    """
    m = re.search(r"/detail/(\d+)(?:/(\d+))?", url)
    if not m:
        raise ValueError("Not a valid Sun NXT url")
    show, ep = m.group(1), m.group(2)
    if ep and int(ep) > 0:
        return show, ep
    return show, None


def extract_pssh(mpd_text: str) -> str:
    """Widevine PSSH from the manifest (falls back to any cenc:pssh)."""
    mpd_text = re.sub(r"<!--.*?-->", "", mpd_text, flags=re.DOTALL)
    blocks = re.findall(r"<ContentProtection\b.*?(?:</ContentProtection>|/>)",
                        mpd_text, flags=re.DOTALL | re.IGNORECASE)
    fallback = ""
    for b in blocks:
        m = re.search(r"<cenc:pssh[^>]*>\s*([^<\s]+)\s*</cenc:pssh>", b)
        if not m:
            continue
        if WV_UUID in b.lower():
            return m.group(1)
        fallback = fallback or m.group(1)
    return fallback


# --------------------------------------------------------------------------- #
# main class
# --------------------------------------------------------------------------- #
class SunNXT:
    def __init__(self, url, client_id, device_id, codec="HD", proxy=None):
        """
        client_id : Sun NXT clientKey
        device_id : device id (last 8 chars used for the AES secret)
        codec     : "HD" or "H265(4K)"
        proxy     : optional proxy url
        """
        self.show_id, self.episode_id = parse_url(url)
        self.codec = codec
        self.proxy = proxy or None

        secret = b"A3s68aORSgHs$71P"
        self.aes_secret = secret[-4:] + device_id[-8:].encode() + secret[:4]

        self.headers = {
            "user-agent": "okhttp/2.5.0",
            "clientKey": client_id,
            "X-myplex-platform": "AndroidTV",
            "ContentLanguage": "telugu",
            "Accept-Language": "en",
        }

    # ---------------- low level ---------------- #
    def _decrypt(self, data):
        cipher = AES.new(self.aes_secret, AES.MODE_CBC, iv=bytes(16))
        raw = Padding.unpad(cipher.decrypt(base64.b64decode(data)), 16)
        return json.loads(raw.decode())

    async def _get_json(self, url, params=None, headers=None):
        async with aiohttp.ClientSession() as s:
            async with s.get(url, params=params, headers=headers, proxy=self.proxy) as r:
                return await r.json()

    # ---------------- title ---------------- #
    async def get_title(self, content_id):
        res = await self._get_json(
            f"{PWA_API}/content/v3/contentDetail/{content_id}",
            params={"level": "devicemax", "fields": "contents,generalInfo"},
        )
        if not res.get("results"):
            raise Exception(f"No content found with id {content_id}")

        info = res["results"][0]["generalInfo"]
        content = res["results"][0]["content"]
        ctype = info.get("type")
        title = info.get("title") or ""

        if ctype == "vod":
            title = title.split("-")[0].strip()
            m = re.match(r".*Season (\d+).*", title)
            season = int(m.group(1)) if m else 1
            new_title = re.sub(r"Season \d+", "", title).strip() if m else title
            serial = content.get("serialNo")
            if serial not in (None, ""):
                name = "{} S{:02d}E{:02d}".format(new_title, season, int(serial))
            else:
                name = "{} {}".format(
                    new_title, (info.get("displayTitle") or "").split(" - ")[0].strip()
                ).strip()
        elif ctype == "movie":
            name = "{} ({})".format(title, (content.get("releaseDate") or "").split("-")[0])
        else:
            name = title

        return clean_title(unidecode.unidecode(name))

    # ---------------- mpd ---------------- #
    def _pick_mpd(self, sets):
        if self.codec == "H265(4K)":
            profiles = ["4k_dolby", "4k_atmos", "dolby", "High", "Medium", "Low"]
        else:
            profiles = ["dolby", "High", "Medium", "Low"]

        for cdn, fmt in (("akamai", "dash"), ("awscloudfront", "dash-cenc"),
                         (None, "dash"), (None, "dash-cenc")):
            for kind in ("streaming", "offline_download", "download"):
                for p in profiles:
                    for v in sets:
                        if (v.get("type") == kind and v.get("profile") == p
                                and (cdn is None or v.get("cdnType") == cdn)
                                and v.get("format") == fmt and v.get("link")):
                            return v["link"]

        for v in sets:  # any dash
            if str(v.get("format", "")).startswith("dash") and v.get("link"):
                return v["link"]
        return None

    async def get_mpd(self, content_id):
        res = await self._get_json(f"{API}/content/v3/media/{content_id}/",
                                   headers=self.headers)
        data = self._decrypt(res["response"])
        if data.get("status") != "SUCCESS":
            raise Exception("Sun NXT refused this title: "
                            + str(data.get("message") or data.get("error") or data.get("status")))

        sets = ((data["results"][0].get("videos") or {}).get("values")) or []
        mpd = self._pick_mpd(sets)
        if not mpd:
            raise Exception("No DASH stream available (geo-blocked, subscription needed, "
                            "or this is a show id - pass an episode / use series mode)")
        return mpd

    # ---------------- keys ---------------- #
    async def _fetch_pssh(self, mpd_url):
        async with aiohttp.ClientSession() as s:
            async with s.get(mpd_url, headers={"User-Agent": "KAIOS/2.0"}, proxy=self.proxy) as r:
                text = await r.text()
        pssh = extract_pssh(text)
        if not pssh:
            raise Exception("PSSH not found in MPD")
        return pssh

    async def get_keys(self, content_id, mpd_url):
        pssh = await self._fetch_pssh(mpd_url)
        wv = WvDecrypt(pssh)
        challenge = wv.get_challenge()

        lic_url = f"{API}/licenseproxy/v3/modularLicense/?content_id={content_id}"
        async with aiohttp.ClientSession() as s:
            async with s.post(lic_url, data=challenge, headers=self.headers,
                              timeout=aiohttp.ClientTimeout(total=10),
                              proxy=self.proxy) as r:
                lic = await r.read()

        wv.update_license(b64encode(lic))
        return [f"{k.kid.hex()}:{k.key.hex()}" for k in wv.start_process() if k.type == "CONTENT"]

    # ---------------- single (movie / episode) ---------------- #
    async def get_stream(self, content_id=None):
        """-> {"title": str, "mpd": str, "keys": ["kid:key", ...]}"""
        cid = str(content_id or self.episode_id or self.show_id)
        title = await self.get_title(cid)
        mpd = await self.get_mpd(cid)
        keys = await self.get_keys(cid, mpd)
        return {"title": title, "mpd": mpd, "keys": keys}

    # ---------------- series ---------------- #
    async def get_series(self, show_id=None):
        """-> (series_title, [{'sno','number','contentId','name'}, ...])"""
        show_id = show_id or self.show_id
        res = await self._get_json(
            f"{PWA_API}/content/v3/vods/GID_{show_id}",
            params={"level": "devicemax", "fields": "contents,generalInfo"},
        )
        eps, series_title, season, year = [], "", 0, ""
        try:
            for e in res["results"]:
                c = e["content"]
                number = 1 if c.get("serialNo") in (None, "") else int(c["serialNo"])
                if season == 0:
                    season = c.get("seasonNo") or 1
                    year = (c.get("releaseDate") or "").split("-")[0]
                if not series_title:
                    series_title = (e.get("title") or "").rsplit("-", 1)[0].strip()
                eps.append({
                    "sno": season,
                    "number": number,
                    "contentId": e.get("_id"),
                    "name": f"{series_title} S{str(season).zfill(2)}E{str(number).zfill(2)}"
                            + (f" ({year})" if year else ""),
                })
        except Exception:
            raise Exception("Error fetching episode data")
        return series_title, eps

    async def get_series_streams(self, from_ep=None, to_ep=None):
        """
        Mpd/keys/title for every episode (or only from_ep..to_ep by episode number).
        -> [{"title","mpd","keys","number","id"}, ...]   (failed episodes get an "error" key)
        """
        _, eps = await self.get_series()
        out = []
        for ep in sorted(eps, key=lambda x: x["number"]):
            if from_ep is not None and ep["number"] < from_ep:
                continue
            if to_ep is not None and ep["number"] > to_ep:
                continue
            try:
                data = await self.get_stream(ep["contentId"])
                data.update(number=ep["number"], id=ep["contentId"])
            except Exception as e:
                data = {"title": ep["name"], "number": ep["number"],
                        "id": ep["contentId"], "error": str(e)}
            out.append(data)
        return out

    # ---------------- auto ---------------- #
    async def get(self, from_ep=None, to_ep=None):
        """
        Episode / movie link  -> single dict
        Show link             -> list of dicts (one per episode)
        """
        if self.episode_id:
            return await self.get_stream(self.episode_id)
        try:
            return await self.get_stream(self.show_id)          # movie
        except Exception:
            return await self.get_series_streams(from_ep, to_ep)  # show


# --------------------------------------------------------------------------- #
# download processing (yt-dlp)
# --------------------------------------------------------------------------- #
def get_progress_hook(client, message):
    last_update_time = 0

    def progress_hook(d):
        nonlocal last_update_time
        if d['status'] == 'downloading':
            current_time = time.time()
            if current_time - last_update_time > 3:
                percentage = d.get('_percent_str', '0%').strip()
                speed = d.get('_speed_str', 'N/A').strip()
                eta = d.get('_eta_str', 'N/A').strip()
                try:
                    asyncio.run_coroutine_threadsafe(
                        message.edit_text(
                            f"📥 Downloading...\n\n"
                            f"📊 Percentage: {percentage}\n"
                            f"🚀 Speed: {speed}\n"
                            f"⏱️ ETA: {eta}"
                        ),
                        client.loop
                    )
                except Exception:
                    pass
                last_update_time = current_time

    return progress_hook


def _run_ytdlp_download(target_url: str, base_filename: str, media_type: str, quality: str, client, status_msg) -> str:
    if media_type == "audio":
        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': f'downloads/{base_filename}.%(ext)s',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'progress_hooks': [get_progress_hook(client, status_msg)],
        }
    else:
        ydl_opts = {
            'format': f'bestvideo[height<={quality}]+bestaudio/best[height<={quality}]/best',
            'outtmpl': f'downloads/{base_filename}.%(ext)s',
            'progress_hooks': [get_progress_hook(client, status_msg)],
        }

    os.makedirs("downloads", exist_ok=True)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target_url, download=True)
        filename = ydl.prepare_filename(info)

        if media_type == "audio":
            filename = os.path.splitext(filename)[0] + ".mp3"

    return filename


# --------------------------------------------------------------------------- #
# telegram bot handlers
# --------------------------------------------------------------------------- #
@app.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    await message.reply_text(
        "👋 Hello! Welcome to Sun NXT Downloader Bot.\n\n"
        "Send any Sun NXT link and select your required format!"
    )


@app.on_message(filters.text & filters.private & ~filters.command("start"))
async def get_link(client, message):
    url = message.text.strip()
    user_id = message.from_user.id
    parsed = urlparse(url)

    if parsed.scheme in ("http", "https") and "sunnxt.com" in parsed.netloc.lower():
        USER_DATA[user_id] = {"url": url}
        quality_buttons = [
            InlineKeyboardButton(f"📹 {q}p Video", callback_data=f"dl|video|{q}")
            for q in AVAILABLE_QUALITIES
        ]
        quality_rows = [quality_buttons[i:i + 2] for i in range(0, len(quality_buttons), 2)]
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎵 Extract MP3 Audio (Recommended)", callback_data="dl|audio|mp3")
                ],
                *quality_rows,
            ]
        )
        await message.reply_text(
            "📥 Sun NXT link detected!\nPlease select your required format:",
            reply_markup=keyboard
        )
    else:
        await message.reply_text("❌ Please send a valid Sun NXT link.")


@app.on_callback_query(filters.regex("^dl\\|"))
async def download_media(client, callback_query: CallbackQuery):
    data_parts = callback_query.data.split("|")
    media_type = data_parts[1]
    quality = data_parts[2]

    user_id = callback_query.from_user.id
    saved = USER_DATA.get(user_id)
    url = saved.get("url") if saved else None

    if not url:
        await callback_query.message.edit_text("❌ Link expired. Please send the link again.")
        return

    status_msg = await callback_query.message.edit_text("🔍 Extracting stream info...")

    try:
        sxt = SunNXT(
            url=url,
            client_id=SUNNXT_CLIENT_ID,
            device_id=SUNNXT_DEVICE_ID,
        )
        stream_data = await sxt.get()

        if isinstance(stream_data, list):
            first_valid = next((item for item in stream_data if not item.get("error")), None)
            if not first_valid:
                raise Exception("Could not extract any valid episode stream.")
            stream_info = first_valid
        else:
            stream_info = stream_data

        raw_title = stream_info.get("title") or "SunNXT_Download"
        safe_base = re.sub(r'[\\/*?:"<>|]+', "", raw_title).strip() or "SunNXT_Download"
        mpd_url = stream_info.get("mpd") or url

        await status_msg.edit_text(
            f"📥 Downloading **{safe_base}**..." if media_type == "video" else f"🎵 Extracting MP3 for **{safe_base}**..."
        )

        filename = await asyncio.to_thread(
            _run_ytdlp_download,
            mpd_url,
            safe_base,
            media_type,
            quality,
            client,
            status_msg,
        )

        display_name = os.path.basename(filename)
        await status_msg.edit_text("📤 Uploading to Telegram...")

        if media_type == "audio":
            await client.send_audio(
                chat_id=callback_query.message.chat.id,
                audio=filename,
                caption=f"🎵 {display_name}"
            )
        else:
            await client.send_video(
                chat_id=callback_query.message.chat.id,
                video=filename,
                caption=f"📹 {display_name}"
            )

        await status_msg.delete()

        if os.path.exists(filename):
            os.remove(filename)

    except Exception as e:
        await status_msg.edit_text(f"❌ Download failed: {str(e)}")


if __name__ == "__main__":
    print("Bot is running...")
    app.run()
