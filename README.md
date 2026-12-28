# 🇲🇩 МолдовБот — Руководство по установке и хостингу

## 📦 Структура файлов

```
moldova_bot/
├── bot.py             ← Точка входа (запускает moldovabot.app.main)
├── moldovabot/        ← Пакет бота
│   ├── app.py         ← Сборка Application и регистрация хендлеров
│   ├── config.py      ← Переменные окружения
│   ├── data.py        ← Факты о Молдове
│   ├── timeutil.py    ← Часовой пояс Кишинёва
│   ├── middleware.py  ← Логирование использования
│   ├── storage.py     ← База SQLite
│   └── handlers/      ← Команды, сгруппированные по фиче
│       (basic, weather, currency, fuel, crypto, curs, news,
│        cinema, ask, digest, holiday, magarych,
│        alerts, social)
├── tests/             ← Тесты: python -m unittest
├── requirements.txt   ← Зависимости Python
├── .env.example       ← Шаблон переменных окружения
├── Procfile           ← Для деплоя на Railway/Render
└── README.md          ← Это руководство
```

---

## 🤖 Шаг 1: Создай бота в Telegram

1. Открой Telegram и напиши **@BotFather**
2. Отправь команду `/newbot`
3. Введи имя бота (например: `МолдовБот`)
4. Введи username бота (например: `moldova_my_bot` — должен заканчиваться на `bot`)
5. **BotFather пришлёт тебе токен** — сохрани его! Выглядит примерно так:
   ```
   1234567890:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

### Настрой команды бота (необязательно, но красиво)
Напиши BotFather `/setcommands` и отправь:
```
start - Запустить бота
help - Список команд
weather - Погода в Кишинёве
mdl - Официальный курс лея (НБМ)
curs - Где выгоднее обменять валюту 💱
time - Время в Кишинёве
magarych - Кто за что должен проставиться 🍾
alerts - Уведомления: погода, землетрясения, курс, топливо 🔔
id - ID чата
```

### Разреши боту читать сообщения в группах
Напиши BotFather `/setprivacy` → выбери своего бота → **Disable**
(Это позволит боту видеть все сообщения в группе, а не только команды)

---

## 💻 Шаг 2: Локальный запуск (тест на своём компьютере)

### Установка
```bash
# Клонируй или скопируй папку с файлами
cd moldova_bot

# Создай виртуальное окружение
python -m venv venv

# Активируй (Windows)
venv\Scripts\activate

# Активируй (Mac/Linux)
source venv/bin/activate

# Установи зависимости
pip install -r requirements.txt
```

### Запуск
```bash
# Вариант 1: файл .env (рекомендуется для локального запуска)
# Скопируй .env.example → .env и вставь токен
cp .env.example .env

python bot.py
```

Бот сам подхватит переменные из `.env` — вызов `load_dotenv()` уже встроен в
`moldovabot/config.py`, ничего добавлять в код не нужно.

```bash
# Вариант 2: через переменную окружения (без файла .env)
set BOT_TOKEN=1234567890:AAFxxx...   # Windows CMD
$env:BOT_TOKEN="1234567890:AAFxxx..." # Windows PowerShell
export BOT_TOKEN=1234567890:AAFxxx... # Mac/Linux

python bot.py
```

⚠️ Если переменная окружения задана и в `.env`, и в самой оболочке —
`load_dotenv()` по умолчанию **не перезаписывает** уже существующие
переменные окружения, так что оболочка побеждает.

### Добавление бота в группу
1. Открой группу в Telegram
2. Нажми на название группы → **Добавить участников**
3. Найди своего бота по username
4. Добавь его и **дай права администратора**
   (минимум: чтение сообщений и отправка сообщений)

---

## ☁️ Шаг 3: Бесплатный хостинг

### 🚂 Вариант 1: Railway.app (РЕКОМЕНДУЮ — проще всего)

**Бесплатно: $5 кредитов в месяц** — хватит для небольшого бота.

1. Зарегистрируйся на [railway.app](https://railway.app) (через GitHub)
2. Нажми **New Project** → **Deploy from GitHub repo**
3. Загрузи файлы бота в GitHub репозиторий (публичный или приватный)
4. Railway автоматически обнаружит `Procfile`
5. Перейди в **Variables** и добавь:
   ```
   BOT_TOKEN = 1234567890:AAFxxx...
   ```
6. Деплой запустится автоматически! ✅
7. **Подключи Volume, иначе магарычи и настройки уведомлений сотрутся при следующем деплое:**
   правый клик по пустому месту на схеме проекта → создай Volume → выбери сервис бота →
   укажи Mount path: `/data`.
   Путь к базе бот определит сам.

```bash
# Если нет GitHub, установи Railway CLI:
npm install -g @railway/cli
railway login
railway init
railway up
```

---

### 🎨 Вариант 2: Render.com

**Бесплатно: Background Worker** (бот не нуждается в HTTP-сервере).

1. Зарегистрируйся на [render.com](https://render.com)
2. **New** → **Background Worker**
3. Подключи GitHub репозиторий с файлами бота
4. Настройки:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
5. В разделе **Environment Variables** добавь:
   ```
   BOT_TOKEN = 1234567890:AAFxxx...
   ```
6. Нажми **Create Background Worker** ✅

⚠️ На бесплатном тарифе Render сервис засыпает через 15 минут без активности.
Для бота это **не проблема** — бот использует long polling, он сам держит соединение.

---

### 🐍 Вариант 3: PythonAnywhere.com

**Бесплатно:** Один "always-on" процесс на бесплатном тарифе.

1. Зарегистрируйся на [pythonanywhere.com](https://pythonanywhere.com)
2. Перейди в **Files** и загрузи `bot.py` и `requirements.txt`
3. Открой **Bash консоль**:
   ```bash
   pip install --user python-telegram-bot aiohttp
   ```
4. Перейди в **Tasks** → **Always-on tasks**
   (На бесплатном тарифе это ограничено — нужно периодически перезапускать)
   
   **Лучше:** Используй **Scheduled tasks** каждые 24 часа:
   ```bash
   cd /home/твой_логин && python bot.py
   ```

---

### 🐋 Вариант 4: Oracle Cloud Free Tier (самый мощный бесплатно)

Oracle даёт **навсегда бесплатно** 2 виртуальные машины ARM.

1. Зарегистрируйся на [cloud.oracle.com](https://cloud.oracle.com)
2. Создай VM Instance (Ubuntu 22.04, ARM)
3. Подключись по SSH и установи бот:
   ```bash
   sudo apt update && sudo apt install python3-pip -y
   pip3 install python-telegram-bot aiohttp
   
   # Создай файл бота
   nano bot.py  # вставь код
   
   # Запусти в фоне через systemd или screen
   screen -S moldovabot
   export BOT_TOKEN="твой_токен"
   python3 bot.py
   # Ctrl+A, D — выйти из screen, бот продолжит работать
   ```

---

## 🔄 Автоматический перезапуск (для своего сервера)

Создай файл `/etc/systemd/system/moldovabot.service`:
```ini
[Unit]
Description=Moldova Telegram Bot
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/moldova_bot
Environment=BOT_TOKEN=1234567890:AAFxxx...
ExecStart=/usr/bin/python3 bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable moldovabot
sudo systemctl start moldovabot
sudo systemctl status moldovabot
```

---

## 🎮 Команды бота

| Команда | Описание |
|---------|----------|
| `/start` | Приветствие |
| `/help` | Список всех команд |
| `/weather` | Погода в Кишинёве (реальная) |
| `/mdl` | Официальный курс лея к USD, EUR, RUB, RON, UAH |
| `/curs` | Где выгоднее сдать и купить USD и EUR (curs.md). Кнопки: «Подробнее» — топ мест и все пункты с тем же курсом, «Обновить» |
| `/curs 100 usd` | То же для суммы; валюты: USD, EUR, GBP, RON, UAH, RUB, CHF |
| `/curs all` | Сводка: лучший курс каждой валюты |
| `/curs balti` | Другой город, по-русски или по-румынски; можно вместе: `/curs 100 usd бельцы`, `/curs all orhei` |
| `/time` | Время в Кишинёве |
| `/id` | ID чата и пользователя |
| `/alerts` | Уведомления для чата: непогода, землетрясения, плохой воздух, гололёд и мороз, скачок курса, цены на топливо |
| `/magarych` | Кто сколько должен, с кнопками для закрытия |
| `/magarych @vasya телевизор` | Записать должника (или ответом на его сообщение: `/magarych телевизор`) |
| `/magarych top` | Рейтинг и история |
| `/magarych del 3` | Удалить ошибочную запись (автор или админ) |

### Автоматические реакции (без команды)
Бот автоматически реагирует в группе, когда кто-то пишет:
- `вино` / `wine` → цитата про молдавское вино 🍷
- `мамалыга` → рассказ о национальном блюде 🍽️
- `кишинёв` / `chisinau` → факт о столице 🏛️
- `молдова` / `молдавия` → случайный факт 🇲🇩

---

## ❓ Частые проблемы

**Бот не отвечает в группе?**
→ Убедись, что Privacy Mode выключен у BotFather (`/setprivacy` → Disable)
→ Убедись, что бот — администратор группы

**Ошибка `Conflict: terminated by other getUpdates request`?**
→ Запущено два экземпляра бота одновременно. Останови один из них.

**Ошибка `Unauthorized`?**
→ Неверный токен. Проверь BOT_TOKEN.

**Погода/курс не загружаются?**
→ Временная проблема с внешними API. Попробуй позже.
