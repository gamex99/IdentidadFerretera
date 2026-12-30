import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(os.environ.get("FERRETERIA_BASE_DIR", "/opt/ferreteria"))
ENV_PATH = BASE_DIR / ".env"
if ENV_PATH.exists():
    load_dotenv(dotenv_path=str(ENV_PATH))

APP_DIR = BASE_DIR / "app"
DATA_DIR = BASE_DIR / "data"
BACKUPS_DIR = BASE_DIR / "backups"
UPLOADS_DIR = BASE_DIR / "uploads"
COMPRAS_UPLOADS_DIR = UPLOADS_DIR / "compras"
CERTS_DIR = BASE_DIR / "certs"
TA_DIR = BASE_DIR / "ta"
PDFS_DIR = BASE_DIR / "pdfs"

DB_PATH = Path(os.environ.get("FERRETERIA_DB_PATH", str(DATA_DIR / "ferreteria.db")))

_DEFAULT_SECRET = "dev-change-me-in-env-ferreteria-secret"
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
_IS_TESTING = os.environ.get("FERRETERIA_TESTING", "0").strip() == "1"
if not SECRET_KEY:
    if _IS_TESTING:
        SECRET_KEY = _DEFAULT_SECRET
    else:
        raise RuntimeError(
            "SECRET_KEY ausente en .env. Generá una clave aleatoria de al menos 32 caracteres antes de iniciar."
        )
elif not _IS_TESTING and (
    len(SECRET_KEY) < 32
    or SECRET_KEY == _DEFAULT_SECRET
    or "REEMPLAZAR" in SECRET_KEY.upper()
    or "CHANGE-ME" in SECRET_KEY.upper()
):
    raise RuntimeError(
        "SECRET_KEY insegura en .env (mínimo 32 caracteres aleatorios, distinta del valor de ejemplo)."
    )

TRUSTED_PROXIES = {
    p.strip()
    for p in os.environ.get("TRUSTED_PROXIES", "127.0.0.1,::1").split(",")
    if p.strip()
}
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", "ferreteria_session")
SESSION_MAX_AGE = int(os.environ.get("SESSION_MAX_AGE", "43200"))  # 12 hours max absolute
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() == "true"

PROD = os.environ.get("PROD", "False").lower() == "true"
ARCA_PROD = False  # Hard-locked to False until explicit production activation
ARCA_CUIT = os.environ.get("ARCA_CUIT", "").strip()
ARCA_MODO = os.environ.get("ARCA_MODO", "interno").strip().lower()
ARCA_CERT_PATH = os.environ.get("ARCA_CERT_PATH", str(CERTS_DIR / "arca_homo.crt")).strip()
ARCA_KEY_PATH = os.environ.get("ARCA_KEY_PATH", str(CERTS_DIR / "arca_homo.key")).strip()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

ADMIN_DEFAULT_USER = os.environ.get("ADMIN_DEFAULT_USER", "admin")
ADMIN_DEFAULT_PASS = os.environ.get("ADMIN_DEFAULT_PASS", "")

# Optional external Vision OCR API (0 MB RAM local; local tesseract/pypdf fallback if empty)
OCR_API_KEY = os.environ.get("OCR_API_KEY", "").strip()
OCR_PROVIDER = os.environ.get("OCR_PROVIDER", "local").strip().lower()  # local | openrouter | openai | gemini
OCR_MODEL = os.environ.get("OCR_MODEL", "").strip()

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB for logos/product images
MAX_OCR_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB for supplier invoices (photo/PDF)
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
ALLOWED_OCR_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".pdf"}
ALLOWED_OCR_MIMES = {"image/png", "image/jpeg", "image/webp", "application/pdf"}
ALLOWED_IMPORT_EXTS = {".csv", ".xlsx"}
