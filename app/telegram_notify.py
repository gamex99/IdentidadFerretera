import json
import urllib.parse
import urllib.request
from typing import Tuple
from app.config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID


def send_telegram(message: str, token: str = "", chat_id: str = "") -> Tuple[bool, str]:
    tok = (token or TELEGRAM_BOT_TOKEN or "").strip()
    cid = (chat_id or TELEGRAM_CHAT_ID or "").strip()
    if not tok or not cid:
        return False, "TELEGRAM_BOT_TOKEN o chat_id no configurados"
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": cid, "text": message[:4000]}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            parsed = json.loads(body) if body else {}
            if parsed.get("ok"):
                return True, "OK"
            return False, body[:200]
    except Exception as exc:
        return False, str(exc)
