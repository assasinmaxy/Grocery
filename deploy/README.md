# Перенос и запуск на другом сервере

## Вариант 1 — systemd (VPS/Ubuntu/Debian)

```bash
# на сервере
sudo mkdir -p /opt/grocery /etc/grocery /var/lib/grocery
sudo apt-get install -y python3 python3-pip git
sudo git clone https://github.com/assasinmaxy/Grocery.git /opt/grocery
sudo pip3 install -r /opt/grocery/requirements.txt

# токен: положить в /etc/grocery/grocery.env, не в git
printf 'TELEGRAM_BOT_TOKEN=%s\nGROCERY_DB=/var/lib/grocery/grocery.sqlite\n' 'ТОКЕН' | sudo tee /etc/grocery/grocery.env
sudo chmod 600 /etc/grocery/grocery.env

sudo cp /opt/grocery/deploy/grocery-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now grocery-bot
sudo journalctl -u grocery-bot -f
```

## Вариант 2 — Docker

```bash
cd /opt/grocery
cp deploy/grocery.env.example .env   # вписать TELEGRAM_BOT_TOKEN
docker compose up -d --build
docker compose logs -f
```

## После запуска

1. Добавить бота в чат.
2. В группе у бота должен быть **выключен privacy mode** (`/setprivacy` → Disable)
   или он должен быть администратором, иначе он не увидит обычные сообщения.
3. Отправить в чат `/start` или `/pomoshch`, затем `/sobiray` (или слово «Собирай»).
4. Профиль чата бот сам пришлёт файлом `profile.yaml`; его можно менять командами `/nastroyki`, `/magaziny`, `/adres`, `/balans` и т.д.
