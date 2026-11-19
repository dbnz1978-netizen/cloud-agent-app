# Исправление ошибки GitHub Contents API

## Симптом

В журнале появлялась ошибка `GitHub resource not found: inbox/.gitkeep`.

## Причина

Cloud Agent формировал адрес Contents API без обязательного сегмента `/contents/`. Запросы чтения, скачивания, записи и удаления файлов отправлялись по неверному адресу `/repos/<owner>/<repo>/<path>` вместо `/repos/<owner>/<repo>/contents/<path>`.

Git Data API (`git/blobs`, `git/trees`, `git/commits`, `git/refs`) использует отдельный маршрут `/repos/<owner>/<repo>/git/...`; к нему `/contents/` добавлять нельзя.

## Исправление

В `app/cloud_agent/github_client.py` разведены маршруты Repository API, Contents API и Git Data API. Скачивание бинарных файлов также переведено на корректный Contents URL.

Добавлены регрессионные тесты для чтения/создания `.gitkeep`, маршрута Contents API и бинарного скачивания.

## Действия владельца

1. Распаковать обновлённые исходники поверх старого проекта.
2. Сохранить `config.json` и `sandbox/sbx_config.json` локально, не отправляя их никому.
3. Не удалять установленные `sandbox/python`, `sandbox/libs` и `sandbox/browser`.
4. Запустить `run_source.bat`.

При успешном подключении агент должен инициализировать/проверить каталоги и перейти к регулярной проверке `inbox/`.
