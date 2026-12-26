# Публикация Weather Edge на GitHub Pages без VPS

GitHub Pages — бесплатный статический хостинг для **публичных** репозиториев. Он не запускает Python/FastAPI
как постоянный сервер, но GitHub Actions может по расписанию обновлять данные и пересобирать статический сайт.
Для текущего дашборда, журнала и публичного трек-рекорда этого достаточно.

## Как это устроено

В репозитории уже есть `.github/workflows/pages.yml`. Он запускается:

- при push в ветку `main`;
- по расписанию GitHub Actions: `15 */3 * * *` (каждые 3 часа по UTC; запуск может задержаться);
- вручную через **Actions → Publish Weather Edge to GitHub Pages → Run workflow**.

Workflow делает:

1. `python -m weather_edge refresh` — снимает свежие paper-снапшоты;
2. `python -m weather_edge housekeeping` — проверяет резолвы и пересчитывает Brier;
3. `python -m weather_edge compact` — оставляет только нужные для score/доски снапшоты;
4. `python -m weather_edge export-static --output site` — рендерит статические HTML/CSS/JSON;
5. коммитит компактную базу `data/pages.sqlite3` обратно в `main`, чтобы история и резолвы сохранялись;
6. публикует `site/` на GitHub Pages через официальные actions.

FastAPI-процесс на сервере не нужен: посетитель получает статические файлы.

## Что понадобится

- аккаунт GitHub;
- git (обычно уже установлен) или GitHub Desktop / GitHub CLI;
- репозиторий **публичный** — бесплатный GitHub Pages рассчитан на public repos; для private может
  потребоваться платный план GitHub;
- в репозитории должны быть разрешены Actions и запись с `GITHUB_TOKEN`.

## Шаг 1. Проверь, что попадёт в публичный репозиторий

`.gitignore` уже исключает:

- `.env` и локальную базу `data/weather_edge.sqlite3`;
- `ideas_catalog.md` (личный ресерч-каталог; если хочешь его опубликовать — `git add -f ideas_catalog.md`);
- сгенерированный `site/`, временные файлы тестов, `__pycache__`.

В публичный репозиторий попадут исходники, README, `data/calibration.json`, `data/pages.sqlite3`
(paper-журнал и исторические вероятности) и папка `docs/`. **Не коммить туда ключи, `.env`, приватные
заметки или чужие персональные данные.**

В этой рабочей папке git-репозиторий уже инициализирован, а первый коммит `Initial Weather Edge MVP`
создан. Проверить состояние можно так:

```powershell
cd C:\Users\iskan\Desktop\crypto_bot
git log --oneline -1
git status --short
```

Если ты переносишь проект в другую папку или копируешь без `.git`, создай репозиторий и коммит заново:

```powershell
cd C:\Users\iskan\Desktop\crypto_bot
git init -b main
git add .
git status --short
# проверь список файлов перед коммитом
git config user.name "Your Name"
git config user.email "you@example.com"
git commit -m "Initial Weather Edge MVP"
```

## Шаг 2. Создай публичный репозиторий на GitHub

Открой <https://github.com/new>, создай пустой репозиторий, например `weather-edge`:

- **Public**;
- **не** добавляй README, .gitignore и license (они уже есть локально).

Подключи его и отправь код:

```powershell
git remote add origin https://github.com/<твой-username>/weather-edge.git
git push -u origin main
```

Если git попросит авторизацию и не принимает пароль: используй GitHub CLI (`gh auth login`) или
GitHub Desktop. Вариант с GitHub CLI:

```powershell
gh auth login
gh repo create weather-edge --public --source=. --remote=origin --push
```

GitHub Desktop: **Add local repository** → выбрать эту папку → **Publish repository** → снять галочку
«Keep code private».

## Шаг 3. Включи GitHub Pages и права Actions

1. В репозитории: **Settings → Pages → Build and deployment → Source → GitHub Actions**.
   Это нужно выбрать вручную: `GITHUB_TOKEN` workflow не может включить Pages сам, и шаг
   `Configure GitHub Pages` падает, пока источник не выбран. В репозитории
   `MIskander-A/weather-edge` Pages уже включён, сайт работает.
2. **Settings → Actions → General → Workflow permissions** → **Read and write permissions**.
   Это нужно, чтобы workflow мог коммитить `data/pages.sqlite3` обратно в `main`.
3. При первом push открой вкладку **Actions**. Если деплой не начался автоматически, открой
   «Publish Weather Edge to GitHub Pages» → **Run workflow** (ветка `main`).

После успешного деплоя адрес сайта будет примерно таким:

```
https://<твой-username>.github.io/weather-edge/
https://<твой-username>.github.io/weather-edge/track-record.html
https://<твой-username>.github.io/weather-edge/journal.html
```

Если репозиторий называется `<username>.github.io`, сайт будет в корне
`https://<username>.github.io/`. Точный URL стадии `Deploy to GitHub Pages` отображается в логе workflow.

## Как обновляется сайт

- При каждом запуске workflow заново снимает прогнозы, проверяет резолвы, пересобирает `site/` и деплоит.
- По умолчанию cron — **каждые 3 часа**; GitHub Actions cron работает по UTC и может задержать запуск,
  поэтому это не real-time. Для более частых обновлений измени файл `.github/workflows/pages.yml`:
  например, `15 * * * *` для раза в час или `15 */2 * * *` для раза в два часа.
- Ручной запуск: **Actions → Publish Weather Edge to GitHub Pages → Run workflow**. Это удобно после
  первого резолва или когда нужно показать свежий срез немедленно.
- `data/pages.sqlite3` в репозитории — компактная версия журнала. `compact` оставляет:
  - у открытых событий — самый ранний, самый поздний и последний pre-midnight снапшот;
  - у разрешённых — только выбранный для score снапшот.
  Поэтому Brier не меняется, а размер базы ограничен. Локальная `data/weather_edge.sqlite3` не трогается.
- GitHub Actions на публичных репозиториях бесплатны, но cron и сами раннеры — best-effort: при задержке
  посетитель видит последний успешно задеплоенный срез. Для платного real-time продукта позже нужен
  backend/websocket-алерты и биллинг — Pages для этого не подходит.

## Локальная проверка перед push

Сайт можно собрать и посмотреть без GitHub:

```powershell
# Site generation uses the normal local journal by default.
python -m weather_edge export-static --output site
python -m http.server 8766 --directory site
```

Открой <http://127.0.0.1:8766/>. Проверь, что работают `track-record.html`, `journal.html` и график
(он появится после первого резолва). После проверки закрой сервер: `Ctrl+C`.

Чтобы проверить именно Pages-состояние, можно задать отдельную базу (как в workflow):

```powershell
$env:WEATHER_EDGE_DB = "C:\Users\iskan\Desktop\crypto_bot\data\pages.sqlite3"
python -m weather_edge refresh
python -m weather_edge housekeeping
python -m weather_edge compact
python -m weather_edge export-static --output site
```

## Частые проблемы

| Симптом | Что проверить |
|---|---|
| 404 на `https://<user>.github.io/<repo>/` | Pages Source = **GitHub Actions**; workflow `deploy` зелёный; репозиторий публичный; прошло 1–2 минуты после деплоя |
| Workflow не появился | `.github/workflows/pages.yml` есть в `main`; Actions включены; ветка называется `main` |
| Ошибка на шаге `Commit compact journal state` (403/push denied) | Settings → Actions → General → Workflow permissions → **Read and write**; branch protection не блокирует `GITHUB_TOKEN` |
| `configure-pages` падает | Включи Pages вручную: Settings → Pages → Source → GitHub Actions; затем re-run workflow |
| Данные старые | cron может опаздывать; запусти workflow вручную; проверь, что `refresh` не падает с ошибкой сети |
| `git push` требует пароль | Используй `gh auth login`, GitHub Desktop или personal access token; не вставляй токены/пароли в чат |
| Хочу чаще обновления | Измени cron в workflow; помни, что каждый запуск делает коммит в `main`, а Pages остаётся статикой |

## Что дальше, если захочешь платный продукт

GitHub Pages не умеет авторизацию, приём платежей и приватные подписки. Для этого понадобится
serverless/managed backend (например, Cloudflare Workers/Pages Functions, Supabase, Vercel) или обычный
хостинг; текущий FastAPI-код можно будет переиспользовать. Но **сейчас** можно бесплатно показать
публичный дашборд, журнал и трек-рекорд, собирая первые заявки и обратную связь.
