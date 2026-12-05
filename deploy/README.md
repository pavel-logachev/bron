# Стенд «Брони»

Публичный адрес – `https://bron.hack.logachev.net`, проверка – `/health`. На VPS `pavel-production-vps` (SSH как `deploy`) используются Compose-проект `hack-bron`, сервис `bron` и сеть `logachev-site_default`. Порт на хост не публикуется. TLS обслуживает общий Caddy; DNS уже указывает на VPS.

## Первый запуск

1. Убедитесь, что на VPS доступны Docker Compose, `flock`, Python 3 и Caddy в указанной сети. На рабочем компьютере нужны Git, Bash, `tar`, SSH, `curl` и внешний хакатонный `kit`. Скрипт использует `kit/tools/deploy/caddy_route.sh` для добавления только маршрута `hack-bron`, с резервной копией, проверкой и перезагрузкой Caddy.
2. Один раз подготовьте каталог и файл на сервере (`deploy` и пользователь в контейнере имеют UID 1000):

   ```sh
   ssh -o BatchMode=yes pavel-production-vps
   umask 077
   mkdir -p /home/deploy/hack/bron/data
   cd /home/deploy/hack/bron
   (set -C; : > .env)  # не затирает существующий файл
   chmod 600 .env
   ```

   Заполните `.env` через защищенный канал, не выводя его в терминал или журнал. Нужны `BRON_ENV=prod`, `BRON_DATABASE_PATH=/app/data/bron.db`, `BRON_PUBLIC_URL=https://bron.hack.logachev.net`, `BRON_YOOKASSA_MCP_TOKEN` из тестового магазина, `BRON_YANDEX_API_KEY` и `BRON_YANDEX_FOLDER_ID`. Остальные параметры – в [`.env.example`](../.env.example). Для нового `.env` сгенерируйте `BRON_SECRET_KEY` прямо на сервере один раз (не при повторном деплое):

   ```sh
   python3 -c 'import base64, secrets; print("BRON_SECRET_KEY=" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())' >> .env
   ```

3. Из корня рабочего дерева на компьютере:

   ```sh
   bash deploy/deploy.sh
   # Если kit лежит не в ../../kit:
   BRON_DEPLOY_KIT=/path/to/kit bash deploy/deploy.sh
   ```

   Скрипт получает актуальный `origin/main`, передает `git archive` выбранного коммита, собирает образ и ждет готовности сервиса. Затем проверяет `/health` из сети Caddy и по HTTPS с проверкой сертификата. Печатает полный SHA, HTTP-код и JSON с версией. Для первой выкладки до слияния или для отката можно указать полный локально доступный SHA: `bash deploy/deploy.sh <SHA>`.

## Данные и диагностика

- На каждом старте `python -m bron.seed` создает таблицы и добавляет студию `yulia`, если ее еще нет. Затем `exec` запускает один воркер Uvicorn; не увеличивайте число воркеров, поскольку фоновые задачи работают внутри процесса.
- Код лежит в `/home/deploy/hack/bron/releases/<SHA>`, активный SHA записывается в `REVISION`. SQLite находится в `/home/deploy/hack/bron/data/bron.db`, отдельно от кода. Скрипт не заменяет `.env` и не удаляет базу. Для отката сначала проверьте совместимость существующей SQLite с предыдущим кодом.
- Ручная проверка: `curl -fsS https://bron.hack.logachev.net/health`. Она проверяет HTTP/TLS, но не платежи и не вызовы модели.
- Для ручного повторного сида внутри запущенного `hack-bron-bron-1`: `docker exec hack-bron-bron-1 python -m bron.seed`. Никаких реальных платежей сид не создает.
- Диагностика сборки и копия Caddyfile перед первой маршрутизацией – в `/home/deploy/hack/bron/ops/`. Не публикуйте `.env`, содержимое SQLite или полный `docker inspect`: в них могут быть секреты и клиентские данные.
