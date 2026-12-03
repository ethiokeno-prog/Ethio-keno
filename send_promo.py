import json
import os
import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9035872179:AAFgRGORn5ghA5iI6OfmvgjtN2YCYUZ45-g")
GROUP_CHAT_ID = os.environ.get("GROUP_CHAT_ID", "-1005985245764")
BOT_URL = "https://t.me/ethio_keno_play_26_bot"
BANNER_PHOTO_URL = "https://your-direct-photo-url-here.jpg"  # የሚሰራ የፎቶ ሊንክ ያስገቡ


def send_group_banner_with_button():
    caption = (
        "🎲 <b>ETHIO-BINGO — አሁኑኑ ይጫወቱ እና ያሸንፉ!</b>\n\n"
        "✨ ካርቴላ ይምረጡ፣ ይጫወቱ እና ፈጣን ክፍያ ያግኙ።"
    )
    reply_markup = {
        "inline_keyboard": [
            [{"text": "🎮 ቢንጎ ክፈት (Play Bingo)", "url": BOT_URL}]
        ]
    }
    res = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
        json={
            "chat_id": GROUP_CHAT_ID,
            "photo": BANNER_PHOTO_URL,
            "caption": caption,
            "parse_mode": "HTML",
            "reply_markup": reply_markup,
        },
    )
    print(res.json())


if __name__ == "__main__":
    send_group_banner_with_button()
