# Разработка, сборка и выпуск Cloud Agent

## Репозитории и роли

| Репозиторий | Назначение |
|---|---|
| `dbnz1978-netizen/chatgpt-cloud-agent` | Очередь заданий ChatGPT, входы, результаты и артефакты |
| `dbnz1978-netizen/cloud-agent-app` | Исходники приложения, тесты, сборка Python/EXE, updater и GitHub Releases |

Параметр `cloud_agent.repository` в приложении остаётся указывать на `chatgpt-cloud-agent`.

## Пакеты стабильного релиза

Каждый тег `vX.Y.Z` создаёт:

1. `CloudAgent_Python_Source_vX.Y.Z.zip` — исходники для запуска через `run_source.bat`.
2. `CloudAgent_Windows_x64_vX.Y.Z.zip` — portable one-folder каталог с `CloudAgent.exe`, `_internal/`, ресурсами и независимым helper.
3. `CloudAgentUpdater.exe` — отдельный one-file updater.
4. `SHA256SUMS.txt` — SHA-256 каждого пакета.

Пользовательские настройки, токены runtime repo, hosting key, логи, статистика, jobs, виртуальная среда и скачанный sandbox runtime не включаются.

## Обычный цикл выпуска

1. Обновить версию в `VERSION` и `project.json`, добавить release notes.
2. Сделать commit в `main`; Windows CI выполняет все тесты и пробную сборку обоих EXE.
3. Создать тег `vX.Y.Z`, совпадающий с `VERSION`.
4. Windows Draft Release workflow проверяет тег, тесты и секреты, собирает Python/EXE/updater и контрольные суммы, создаёт Draft Release.
5. Владелец проверяет Draft Release и вручную нажимает **Publish release**.
6. Release-published workflow получает asset IDs и SHA-256, подписывает канонический JSON Ed25519 и записывает `updater/update_manifest.json` в `main`.
7. Клиенты, уже работающие на update-aware версии, увидят обновление при следующей автоматической или ручной проверке.

## Обязательные Secrets

- `CLOUD_AGENT_UPDATE_READONLY_TOKEN` — Fine-grained PAT только для `cloud-agent-app`, Contents: Read-only.
- `CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64` — закрепляемый в клиенте Ed25519 public key.
- `CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM` — закрытый PEM, используемый только серверным GitHub Actions для подписи.

Полные пользовательские инструкции находятся в `docs/UPDATE_SETUP_RU.md`. Закрытый PEM нельзя коммитить или отправлять в чат.

## Первое внедрение

Старая установленная сборка 1.2.0 не содержит updater. Подготовленная версия исходников `1.3.0` включает UI и helper; первый release владелец установит вручную. Автоматическое обновление заработает для последующих выпусков.

## Тестовая сборка из Windows CI

После успешного запуска Windows CI workflow также публикует временный GitHub Actions Artifact:
- `CloudAgent_Windows_x64_CI.zip` — portable-папка с основным EXE и независимым updater;
- `SHA256SUMS.txt` — SHA-256 архива.

Артефакт хранится 14 дней и предназначен только для предварительной проверки приложения владельцем. Это не GitHub Release, не стабильный дистрибутив и не активирует проверку обновлений: пока не добавлены три Actions Secrets, update-клиент останется без отдельного токена и закреплённого публичного ключа.

Скачать ZIP можно на странице соответствующего запуска в разделе **Artifacts**. Перед тестом проверь SHA-256 по файлу `SHA256SUMS.txt`.

## Проверки перед публикацией

- Windows CI завершён с успехом; все tests passed.
- `CloudAgent.exe`, `_internal/` и `updates/CloudAgentUpdater.exe` присутствуют.
- Portable package не содержит пользовательские config/secrets/logs/stats/jobs или sandbox runtime.
- Source ZIP сформирован из tracked files; PEM и локальные секреты исключены.
- SHA256SUMS содержит три публикуемых артефакта.
- Draft Release просмотрен владельцем до нажатия Publish.
- После публикации проверены run signed-manifest workflow, содержимое манифеста и Ed25519 подпись тестовым парсером.

## Ограничения rollback

Updater делает копию заменяемых файлов, сохраняет user data и при ошибке запуска восстанавливает исходные файлы. Он не выполняет массовое удаление файлов, отсутствующих в новом пакете. Python update запускает обновление runtime-зависимостей в существующем .venv; если pip не сможет их установить, замена файлов отменяется.
