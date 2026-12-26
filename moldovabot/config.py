import os

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
CMC_API_KEY = os.getenv("CMC_API_KEY", "")
XAI_API_KEY = os.getenv("XAI_API_KEY", "")
MORNING_CHAT_ID = int(os.getenv("MORNING_CHAT_ID", "0"))

# Файл базы SQLite. На Railway сам кладётся в подключённый Volume.
_VOLUME = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "")
DB_PATH = os.getenv("DB_PATH") or os.path.join(_VOLUME, "moldovabot.db")
# Railway без Volume: файлы контейнера стираются при каждом деплое
DB_IS_EPHEMERAL = bool(os.getenv("RAILWAY_ENVIRONMENT_NAME")) and not _VOLUME
