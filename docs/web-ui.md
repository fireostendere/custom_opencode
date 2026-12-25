# Web UI, авторизация и оформление

## Авторизация

Web-клиент больше не использует browser-native Basic Auth как основной пользовательский вход. Неавторизованный HTML-запрос перенаправляется на `/login.html`, а API/client endpoints возвращают обычный JSON `401` без `WWW-Authenticate` challenge.

Вход выполняется через `/auth/login`. После успешной проверки сервер выдаёт подписанную `HttpOnly` cookie `opencode_session`:

- пароль не сохраняется в `localStorage`;
- `SameSite=Strict` включён всегда;
- `Secure` определяется автоматически по `X-Forwarded-Proto`/`Forwarded` либо задаётся явно;
- изменение web password инвалидирует старые session cookies, потому что ключ подписи производен от текущего credential; cookie пользователя из `/server` так же привязана к его паролю;
- `Выйти` очищает cookie, auth-sensitive cache и отзывает текущий token на время жизни server process.

Переключатель `Запомнить вход` сохраняет только пользовательское предпочтение и имя пользователя в localStorage. Долгоживущая cookie по умолчанию действует 30 дней; обычная session cookie имеет серверный TTL 24 часа и не получает `Max-Age`.

Неудачные попытки входа имеют bounded server-side throttle. Это не заменяет firewall/Tailscale ACL, но не позволяет бесконечно параллельно перебирать web credential через один client identity.

Если сессия истекла во время работы, клиент запоминает полный текущий route, включая `#/session/...`, открывает login и после успешного входа возвращает пользователя в тот же диалог.

Legacy Basic Auth можно включить только для старых клиентов через `OPENCODE_AUTH_ALLOW_BASIC=1`. Для обычного web UI рекомендуемое значение — `0`.

Web login поддерживает несколько пользователей. Базовый env-user задаётся через `.env` (`OPENCODE_SERVER_PASSWORD`), дополнительные store-users добавляются через `/server` wizard в TUI или CLI (`custom-opencode-webserver user-add`). Сгенерированный пароль показывается один раз и не сохраняется; удалённый пользователь теряет все активные сессии немедленно.

## Локальный bypass

Default — `OPENCODE_WEB_ALLOW_LOCAL=0`: даже прямой loopback требует login cookie.

Если `OPENCODE_WEB_ALLOW_LOCAL=1` включён вручную, passwordless bypass действует только для **прямого** localhost-запроса, где одновременно:

- TCP peer loopback;
- `Host` указывает на loopback/localhost;
- отсутствуют `Forwarded`, `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`.

Это принципиально важно для topology `телефон → Tailscale/Caddy/nginx → 127.0.0.1:4098`: локальный reverse proxy сам подключается с loopback, но его удалённый пользователь **не** получает localhost bypass и обязан пройти обычный login.

Браузер тоже подключается к localhost, в том числе от имени чужих страниц. Поэтому bypass **не** действует для запросов, которые браузер помечает как пришедшие с другого сайта или другого localhost-порта (`Sec-Fetch-Site: cross-site`/`same-site`, либо `Origin`, не совпадающий с `Host`). Работают: локальные инструменты без browser-заголовков (curl, скрипты, TUI/plugins — Node `fetch` шлёт только `sec-fetch-mode`) и собственная same-origin страница web UI.

Bypass никогда не подтверждает действия, которые меняют права агента, credentials или уничтожают работу — для них нужна настоящая login-сессия (cookie), даже на localhost:

- ответы на permission-запросы (`/api/session/:id/permission/:id/reply`, legacy `/permissions/:id`, `/client-remote-action.json`) и budget-approval формы;
- `/client-project-settings.json` (permission rules), `/client-git-revert.json`, `/client-task-sandbox.json`, `/client-worktree-merge.json`;
- `/client-provider-config.json` и изменяющие запросы к `/api/config`, `/api/mcp` (и к ним же под `/api/experimental/`), `/api/provider`, `/api/auth`, `/api/credential`, `/api/integration`, `/api/session/:id/command`.

Такие запросы по bypass получают `401` с пояснением; web UI открывает страницу входа (она не перенаправляет обратно, пока есть только bypass без cookie), после входа пользователь возвращается в тот же диалог. `/auth/session` возвращает `localBypass` и `human` (есть ли настоящая login-сессия).

Для любого LAN/tailnet/reverse-proxy deployment оставляйте `OPENCODE_WEB_ALLOW_LOCAL=0`.

## Защита от CSRF и чужих страниц

Один общий фильтр проверяет каждый запрос до любых обработчиков:

- запрос, который браузер пометил как пришедший с другого сайта/порта (`Sec-Fetch-Site` не `same-origin`/`none`, или `Origin` не совпадает с `Host`), получает `403`. Исключение — переход (`Sec-Fetch-Mode: navigate`, GET/HEAD) на страницу приложения: ссылка извне открывает login, но не достаёт до `/api/*`, `/client-*`, `/auth/*`, `/internal/*`;
- тело изменяющего запроса должно быть `Content-Type: application/json`, иначе `415` (cross-site формы и `text/plain` не проходят);
- `Transfer-Encoding` отклоняется (`400`), а соединение закрывается всякий раз, когда тело запроса не было прочитано полностью (защита от request smuggling за reverse proxy).

За reverse proxy публичный `Origin` сверяется с `X-Forwarded-Host`/`Forwarded: host=` от proxy на том же хосте. Если proxy переписывает `Host` без этих заголовков (nginx по умолчанию), перечислите публичные origins в `OPENCODE_WEB_ALLOWED_ORIGINS`.

`/internal/runtime/*` на публичном порту обслуживаются только прямым loopback-запросам без forwarding/browser-заголовков (владелец этих маршрутов — private policy listener на `127.0.0.1:4099`); остальным — `404`. Неверный `X-OpenCode-Runtime` на обоих портах отвечает `403` с глобальной задержкой (не более ~4 попыток в секунду), корректный token не ждёт.

## Статика, кэш и заголовки

Сервер отдаёт из `app/` только ассеты из allowlist (`.html .js .css .png .svg .ico .webmanifest`); dotfiles, `__pycache__`, `*.py`, `README.md` и любые другие типы — `404`. Файлы держатся в памяти и сверяются с диском (mtime/size) не чаще раза в 2 секунды; ответы несут strong `ETag` (`If-None-Match` → `304`), gzip для текстовых типов (`Content-Encoding: gzip`, `Vary: Accept-Encoding`) и по-прежнему `Cache-Control: no-cache`, поэтому обновления применяются сразу.

Все статические ответы получают `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `X-Frame-Options: DENY`; HTML — `Content-Security-Policy` (`script-src 'self'` плюс sha256 inline-bootstrap страницы входа, без inline-обработчиков и `javascript:`). `'unsafe-eval'` оставлен только для browser-автоматизации e2e (Playwright `wait_for_function`); само приложение строки не исполняет.

## Admin password

Web server не стартует, если `OPENCODE_SERVER_PASSWORD` пуст или равен `CHANGE_ME`. Пустой пароль никогда не принимается при входе. Пароли в любой раскладке (в том числе кириллица) сравниваются как UTF-8 bytes, а каждая ошибка проверки учитывается login throttle.

## Настройки оформления

`Аккаунт → Настройки` открывает локальные настройки интерфейса:

- тема: `Системная`, `Светлая`, `Тёмная`;
- шесть готовых accent colors;
- произвольный accent через native color picker;
- сброс к `system + #10a37f`.

Настройки хранятся только в браузере под ключом `opencode:web:appearance-v1`. Это не project/server state и не содержит секретов.

`Системная` тема отслеживает `prefers-color-scheme` и меняется без reload. Небольшой synchronous `appearance-bootstrap.js` в `<head>` применяет сохранённую тему до загрузки основного CSS, чтобы избежать заметной вспышки неправильной темы и не нарушать правило main app без inline JavaScript.

Login page использует те же сохранённые theme/accent preferences до первого paint. Login bootstrap остаётся self-contained, чтобы страница входа не зависела от auth-protected application modules.

## Микроанимации

UI использует короткие transition/animation только для действий, где движение помогает понять состояние:

- открытие dialog;
- появление permission/question/status surface;
- toast;
- sidebar drawer;
- progress bars;
- press/focus feedback кнопок и controls.

При `prefers-reduced-motion: reduce` длительные transitions/animations отключаются практически полностью.

## Mobile drawer

На ширине до 760 px sidebar ведёт себя как drawer:

- открывается кнопкой меню;
- закрывается свайпом справа налево;
- закрывается Android/browser Back до ухода со страницы;
- закрывается тапом по затемнённой области или любым кликом вне drawer;
- выбор session корректно потребляет synthetic history entry, поэтому лишний Back после навигации не нужен.

## Web regression

Репозиторий содержит два уровня browser regression.

Короткие live-сценарии для уже запущенного пользовательского инстанса:

```bash
python3 tests/web-e2e.py
python3 tests/browser-smoke.py
python3 tests/live-web-smoke.py
```

Они используют URL/credential из `.env`; permission response в `web-e2e.py` перехватывается браузером и не отправляется реальному OpenCode.

Для CI используется изолированный deterministic fixture:

```bash
python3 tests/web-security-smoke.py
python3 tests/queue-badge-convergence.py
python3 tests/web-fixture-e2e.py
```

`web-fixture-e2e.py` запускает настоящий production `server_workflow.Handler` и настоящий JS/CSS UI против маленького in-process V2 fixture backend. Он не вызывает модель, не тратит токены и проверяет desktop/mobile login, session navigation, model picker, permission lifecycle, composer, appearance и mobile drawer.

`web-security-smoke.py` отдельно фиксирует regression на reverse-proxy localhost bypass, replay cookie после logout и login throttle.

## Лимиты и диалоги

Панель provider limits сворачивается через `Лимиты` и запоминает состояние в localStorage.

Mobile dialogs используют доступный `dvh` viewport вместо жёсткого малого `vh` cap. Scroll находится внутри modal, поэтому header/close/action controls остаются доступными и окно не обрезается без причины.

На телефоне диалог — это нижняя шторка, и она закрывается свайпом вниз (`app/web/modal-ui.js`): шторка едет за пальцем, после порога (25 % высоты или быстрый флик) уезжает вниз и закрывается через тот же `dialog.close()`, что и крестик, так что history-запись потребляется как обычно. Тянуть можно за любую точку шторки, пока содержимое под пальцем не прокручено; в прокрученном списке моделей жест остаётся прокруткой. Короткий свайп возвращает шторку на место. При `prefers-reduced-motion: reduce` анимаций нет.

На desktop ширина sidebar изменяется перетаскиванием вертикального разделителя, клавишами `←`/`→` или двойным кликом для сброса; значение сохраняется локально. Model/effort controls и project settings строятся из актуального `/api/model` каталога, а не из отдельного захардкоженного списка.

## Execution mode

Web UI и TUI работают с одними сессиями и одними видимыми агентами `build`/`plan` (`dnd-narrator` для DnD Edition). Переключателя режима в web нет, и web никогда не меняет агента или модель чата при просмотре: чат, переведённый в Plan из TUI, помечается чипом «План · только чтение — вернуть Build». Смена модели или агента в TUI сразу отображается в web. Legacy `build-direct`/`plan-direct` старых сессий мигрируют на `build`/`plan` с сохранением provider/model/variant.

Оркестрация по-прежнему выбирается моделью/profile в model picker. Явный профиль Task Center (например «Разработка») при каждой отправке переключает модель чата на модель профиля; пока он активен, рядом с выбором модели виден чип «Профиль: … — сбросить».

В поле текущего диалога `ArrowUp` и `ArrowDown` перебирают только пользовательские prompt’ы этой session. Текущий draft сохраняется и возвращается при переходе вниз; история других сессий и проектов не используется.

Native V2 plan documents доступны в web UI через authenticated read-only route `/client-plan.json?sessionID=...`. В Build закреплённый tool `plan_update` публикует session-scoped план до первой изменяющей операции и обновляет его по ходу работы. Один и тот же документ показывается в раскрываемой плашке `План` над чатом и во вкладке `Plan` боковой workspace-панели; планы разных диалогов не смешиваются. Скрытый chain-of-thought не выводится — только короткий чек-лист результатов. Панель `Инструменты и агенты` содержит текущий tool/модель/Skill/MCP-вызов, его input/output и участников оркестрации. На телефоне workspace-панель открывается кнопкой `Panel` в header. Fallback для legacy `todowrite` сохраняется в TUI.

## Multi-user web login

Web login поддерживает нескольких пользователей. Пользователи управляются через `/server` wizard в TUI или напрямую через CLI `custom-opencode-webserver user-add --username NAME [--password PASS]` / `user-remove --username NAME`. Env-пользователь (из `.env`) управляется через конфигурацию и не может быть удалён через wizard. Store-пользователи добавляются/удаляются динамически; при удалении все активные сессии пользователя немедленно инвалидируются. Сгенерированный пароль показывается один раз и не сохраняется в логи/toast.
