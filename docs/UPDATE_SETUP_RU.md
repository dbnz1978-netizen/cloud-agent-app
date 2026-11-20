# Включение системы обновлений Cloud Agent

## Текущий статус

Код обновления Python и portable EXE находится в исходниках. Приложение автоматически проверяет подписанный манифест и устанавливает пакет только после явного подтверждения пользователя.

Для работы нужны две независимые настройки:
- отдельный Fine-grained GitHub Token для чтения приватного репозитория — вводится непосредственно во вкладке «Обновление»;
- пара Ed25519 для подписи манифестов — закрытый ключ хранится только в GitHub Actions Secrets, публичный ключ закрепляется в клиенте при release-сборке.

Токен очереди заданий chatgpt-cloud-agent для обновлений не используется.

## 1. Создать read-only token GitHub

1. Открой GitHub → аватар → **Settings**.
2. Перейди в **Developer settings → Personal access tokens → Fine-grained tokens**.
3. Нажми **Generate new token**.
4. Resource owner: dbnz1978-netizen.
5. Repository access: **Only select repositories** → выбери только cloud-agent-app.
6. Repository permissions:
   - **Contents: Read-only**.
   - **Metadata: Read-only** назначается автоматически.
   - Не выдавай Contents: write, Actions, Administration или доступ к chatgpt-cloud-agent.
7. Укажи срок действия, создай токен и скопируй его.

Затем запусти Cloud Agent, открой раздел **«Обновление»**, вставь токен в поле **«Доступ к приватному репозиторию»** и нажми **«Проверить доступ»**. После успешной проверки нажми **«Сохранить токен»**. Программа хранит его локально в config.json только в зашифрованном виде с помощью Windows DPAPI. Исходный токен не записывается в открытом виде, не включается в Python/EXE и не отправляется в GitHub.

Токен можно заменить или удалить в той же вкладке. На другом компьютере его нужно ввести повторно.

## 2. Создать ключ подписи Ed25519

Скачай исходники приватного репозитория cloud-agent-app (Code → Download ZIP) или открой его локальный clone. В PowerShell перейди в корневую папку, в которой находится каталог scripts.

    py -3.13 -m pip install "cryptography>=44,<47"
    $keyDir = Join-Path $env:USERPROFILE "Documents\CloudAgentKeys"
    New-Item -ItemType Directory -Force -Path $keyDir | Out-Null
    py -3.13 scripts/generate_update_keys.py --private-out (Join-Path $keyDir "update_signing_private.pem")

Скрипт создаст закрытый PEM-файл и напечатает публичный ключ в Base64.

- Закрытый PEM не коммить и не добавляй в исходники, Release, Issue или обычное вложение. Не отправляй его в ChatGPT.
- Полный текст PEM нужно добавить в GitHub Actions Secret CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM.
- Публичную Base64-строку нужно добавить в CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64.
- Если закрытый ключ уже существует, генератор откажется его перезаписывать. Сохрани резервную копию в безопасном месте.

## 3. Добавить два Actions Secrets

Открой [cloud-agent-app → Settings → Secrets and variables → Actions](https://github.com/dbnz1978-netizen/cloud-agent-app/settings/secrets/actions).

Создай только два секрета:

| Secret name | Что вставить |
|---|---|
| CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64 | Публичную Base64-строку из шага 2 |
| CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM | Полное содержимое update_signing_private.pem, включая строки BEGIN/END |

Read-only token в Actions Secrets добавлять не нужно: он вводится пользователем в приложении и защищается локально. Во время release-сборки публичный ключ сверяется с закрытым ключом; закрытый PEM используется только для подписи и не встраивается в приложение.

Если ранее был создан Actions Secret CLOUD_AGENT_UPDATE_READONLY_TOKEN, он больше не используется и его можно удалить.

## 4. Первый релиз с обновлятором

Старая установленная сборка 1.2.0 не содержит нового интерфейса обновлений. Подготовленная исходная версия в репозитории — 1.3.0; переход на неё будет однократной ручной установкой из GitHub Release. Тег и Release пока не создаются.

Дальше процесс такой:

1. Тег v1.3.0 запускает Windows CI, тесты, сборку Python и EXE и отдельного CloudAgentUpdater.exe.
2. Создаётся **Draft Release** для проверки.
3. После ручного нажатия **Publish release** отдельный workflow создаёт и подписывает Ed25519-манифест.
4. Установленная версия 1.3.0 сможет автоматически видеть следующие обновления, но ничего не установит без команды владельца.

До настройки двух Actions Secrets и проверки первого Draft Release не создавай тег релиза и не публикуй обновление.

## 5. Ротация

- Продлевай или меняй Fine-grained PAT до истечения срока. При компрометации отзови его и введи новый в приложении.
- Закрытый ключ подписи храни отдельно от исходников. При его компрометации потребуется закрепить новый публичный ключ в следующей доверенной версии приложения.
