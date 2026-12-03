# Видео-бот: вставка ролика в середину

## Запуск
1. Установить ffmpeg (`sudo apt install ffmpeg` / `brew install ffmpeg`)
2. `pip install -r requirements.txt`
3. Положить `insert.mp4` рядом с `bot.py` (уже лежит)
4. Запустить:
   - Linux/macOS: `BOT_TOKEN="твой_токен" python bot.py`
   - Windows (PowerShell): `$env:BOT_TOKEN="твой_токен"; python bot.py`

Лимиты Telegram Bot API: скачать до 20 МБ, отправить до 50 МБ.
