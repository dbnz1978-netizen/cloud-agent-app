# Протокол Cloud Agent v3

## Пользовательские локальные агенты — chat-cloud-job/v4

Пользовательский агент запускается только по прямому запросу пользователя. Для выбора агента читай **все** файлы `agents/instances/<installation_id>.json` в выбранном приватном репозитории и ветке. Каждый файл принадлежит одной установке Cloud Agent. Прежний общий `agents/catalog.json` устарел и не должен использоваться для выбора или запуска агентов.

Корневой объект файла установки должен иметь:
- `schema: "cloud-agent-agent-instance/v1"`;
- `catalog_version: 1`, `managed_by: "Cloud Agent"`;
- `installation_id` — 32 строчные шестнадцатеричные цифры, совпадающие с именем файла;
- `installation_label`, `updated_at`;
- `agents[]` — текущие профили этой установки;
- `tombstones[]` — идентификаторы удалённых в этой установке профилей и дата удаления.

Считай каталог актуальным только когда `updated_at` не старше 7 дней. Приложение отправляет heartbeat не реже одного раза в сутки, пока оно подключено. Старый каталог означает, что компьютер мог отключиться или приложение давно не синхронизировалось; такой агент не запускай. Для каждого профиля учитывай `enabled=true`, `local_module_available=true`, `module_ready=true`, `module_status="ready_static"` и `secret_references_present=true`. Если ID присутствует в `tombstones` того же файла, отметка удаления имеет приоритет над любой одноимённой записью в `agents`.

Один и тот же `agent_id` может находиться на разных компьютерах. Это независимые копии с разными ключами и локальными файлами. Не объединяй их: различай профили по паре `installation_id + agent_id` и показывай пользователю `installation_label`. Запуск должен быть направлен именно на ту установку, которую пользователь выбрал.

Для явного запуска используй schema: `"chat-cloud-job/v4"` и поле operation: "agent". В задание передаются `agent_id`, `installation_id`, `stream_id`, уникальный `job_id`, `timeout_seconds`, `input_files` (при необходимости) и JSON-объект `parameters`. Пример:

```json
{
  "schema": "chat-cloud-job/v4",
  "job_id": "deepseek-20261125-001",
  "stream_id": "main",
  "agent_id": "deepseek",
  "installation_id": "0123456789abcdef0123456789abcdef",
  "operation": "agent",
  "timeout_seconds": 1800,
  "parameters": {
    "model": "deepseek-chat",
    "prompt": "Проверь этот фрагмент кода и предложи исправление."
  }
}
```

Другие установки Cloud Agent оставляют задание с чужим `installation_id` в очереди и не перемещают его в `running/`. Задание без корректного `installation_id` не считается адресованным конкретному агенту и будет отклонено. Поэтому всегда копируй ID из выбранного актуального файла каталога.

**Запрещено** добавлять в v4 `python_code`, исполняемый код, токены, пароли, API-ключи, cookies или реальные значения секретов. Локальное приложение самостоятельно загружает `agents/<agent_id>/agent.py` из локальной папки приложения. Этот файл не публикуется в GitHub. ChatGPT передаёт только параметры, а не исполняемый Python-код.

Каждый локальный модуль обязан предоставлять функцию `run(context: dict)`. Контекст содержит:
- `context["agent_id"]`, `context["job_id"]`;
- `context["parameters"]` — JSON-параметры, переданные ChatGPT;
- `context["secrets"]` — только секреты, назначенные этому агенту, по именам из каталога;
- `context["input_dir"]`, `context["output_dir"]` — локальные папки входов и результатов;
- `context["stream"]` — несекретные метаданные выбранного рабочего потока.

Настоящие секреты хранятся в зашифрованном локальном хранилище приложения и никогда не записываются в каталог, очередь, отчёт или файл исходного задания. Перед публикацией отчёта приложение маскирует известные секретные значения; файлы с секретами маскируются либо не отправляются. Не печатай секреты, не помещай их в имена файлов и не сохраняй в артефактах.

Код агента — локальный доверенный модуль. ChatGPT не может просматривать локальный код или получать секреты, но может прочитать публичное описание и инструкции из каталога. После выполнения v4 используй обычную процедуру ожидания результата: `running/<job_id>.json`, `results/<job_id>.json`, `completed/<job_id>.json`, проверка файлов `artifacts/<job_id>/`. Запуск v4 выполняется той же локальной песочницей и подчиняется её общим настройкам, правам Windows, сетевой доступности и установленным библиотекам.


## JSON-задания (предпочтительный формат)

Начиная с Cloud Agent 1.6.4, для типовых задач используй `schema: "chat-cloud-job/v3"` и `operation: "task"`. Передавай только JSON-описание зарегистрированных операций; не генерируй Python-код для обычных файловых и архивных действий.

Одно задание может содержать либо один объект `task`, либо упорядоченный массив `tasks` (до 32 операций). Каждая операция имеет `name` и необязательный объект `parameters`; поле `id` — необязательный идентификатор шага. Обработчик выполняет шаги по порядку и останавливается на первой ошибке, сохраняя результаты предыдущих шагов в отчёте.

Пример:
```json
{
  "schema": "chat-cloud-job/v3",
  "job_id": "example-20261121-001",
  "operation": "task",
  "timeout_seconds": 1800,
  "tasks": [
    {"id": "find", "name": "filesystem.find",
     "parameters": {"path": "C:/Users/Example/Desktop", "pattern": "проба*.zip", "recursive": false}},
    {"id": "inspect", "name": "archive.inspect",
     "parameters": {"path": "C:/Users/Example/Desktop/проба.zip", "verify": true}}
  ]
}
```

Зарегистрированные операции:
- `system.capabilities`;
- `filesystem.list`, `filesystem.find`, `filesystem.stat`, `filesystem.hash`, `filesystem.read_text`;
- `filesystem.copy_to_output`, `filesystem.write_text`;
- `archive.inspect`, `archive.extract`, `archive.create`.

Для переданных `input_files` указывай относительное имя внутри `CLOUD_AGENT_INPUT_DIR`; абсолютные локальные пути разрешены в режиме `full_access` и остаются под правами текущего пользователя Windows. Результаты направляй в `CLOUD_AGENT_OUTPUT_DIR`; новые файлы не перезаписывают существующие. Удаление, произвольный SQL, shell-команды, произвольные импорты и выполнение кода из параметров не входят в JSON-диспетчер.

В этом релизе JSON-файловые операции требуют `sandbox.execution_mode = "full_access"`; в AppContainer нет доступа к произвольным путям Windows. Не переключай режим автоматически и не обходи пользовательскую настройку. Для нестандартных задач сохраняется v1/v2 с `operation: "python"` и `python_code`.


## Маршрутизация JSON v3 и Python v2

| Операция | Маршрут по умолчанию |
|---|---|
| Простые локальные файлы: list/find/stat/hash/read_text/write_text/copy_to_output | JSON v3 |
| Стандартные ZIP: inspect/extract/create | JSON v3 |
| Нестандартная обработка и преобразование файлов | Python v2 |
| Чтение MySQL | Python v2 + `import sbx` + `sbx.files_v2.db_query()` |
| CRUD MySQL | Python v2 + `sbx.files_v2.db_execute()` после backup/transaction preflight |
| Экспорт и резервные копии таблиц | Python v2 + подтверждённые методы `sbx.files_v2` |
| Серверные файлы сайта | Python v2 + Site Files API v2 |
| Административная панель | Selenium |
| Внешние HTTP API | Requests/установленный документированный HTTP-клиент |

JSON v3 не имеет MySQL-обработчиков и не выполняет произвольный SQL/Python. Не отправляй SQL в `tasks` и не придумывай `database.query`, `db_query` или другие незарегистрированные операции. Отсутствие DB-операции в JSON v3 — ограничение его реестра, а не отсутствие MySQL-доступа. Для MySQL используй подтверждённый Python SDK маршрут ниже.

При технической ошибке/неподдерживаемой операции установи причину и выбери другой документированный инструмент. Не запускай один и тот же неподдерживаемый запрос многократно. Альтернативный маршрут должен иметь собственные действующие полномочия и не обходить отказ самого ресурса.
Для текущего диалога инструкции и рабочая очередь находятся в приватном GitHub-репозитории и ветке, указанных в скопированных пользователем параметрах выбранного потока. Инструкции расположены в `bootstrap/package/CHATGPT_INSTRUCTIONS/`. Перед задачей проверяй `manifest.json`: `source_repository` и `source_branch` должны совпадать с параметрами потока; проверь размеры и SHA-256 документов, затем читай их из того же репозитория и ветки.

Репозиторий: используй точное значение `owner/repository` из параметров текущего потока. Ветка: используй указанную ветку. Не подставляй старое имя репозитория или ветку из примеров/прошлых диалогов. Интервал опроса `inbox/` настраивается в Cloud Agent.

## Каталоги
- `inbox/` — новые JSON задания
- `running/` — маркеры выполняемых заданий
- `completed/` — финальные маркеры
- `results/` — JSON отчёты
- `uploads/<job_id>/` — входные вложения
- `artifacts/<job_id>/` — выходные файлы

## Границы записи в runtime-репозиторий

Рабочий репозиторий выбранного потока одновременно содержит транспортную очередь и зеркало проверенных инструкций ChatGPT. Приложение публикует только точный каталог `bootstrap/package/CHATGPT_INSTRUCTIONS/` отдельным безопасным механизмом.

- ChatGPT создаёт только входы текущего задания в `uploads/<job_id>/` и JSON задания `inbox/<job_id>.json`.
- Локальный Cloud Agent управляет `running/`, `results/`, `artifacts/` и `completed/`.
- ChatGPT читает статусы, результаты и инструкции. Он не создаёт, не редактирует и не удаляет файлы в `bootstrap/package/CHATGPT_INSTRUCTIONS/`, `docs/`, `prompts/`, корне репозитория или `.cloudagent/manifest.json`.
- Не запускай синхронизацию всего `bootstrap/package/` в рабочий репозиторий из ChatGPT и не заменяй ею специальный механизм публикации инструкций. Общая синхронизация пакета остаётся запрещённой для защищённой runtime-очереди.
- Пользовательские документы, технические задания, архивы сайтов и резервные копии храни вне рабочей очереди, в специально выбранном месте.

## Обязательное ожидание результата

Публикация JSON в `inbox/` не является завершением задания. ChatGPT обязан сохранять исходный `job_id` и проверять `running/<job_id>.json`, `results/<job_id>.json` и `completed/<job_id>.json` до terminal-статуса.

Если результат ещё не опубликован, ChatGPT продолжает проверки в пределах доступного текущего выполнения и не создаёт дубликат. Если лимит текущего ответа вынуждает остановиться, нужно назвать `job_id` и последний подтверждённый статус; при продолжении сначала проверяется прежнее задание. Terminal-успех подтверждается только итоговым отчётом и фактическими выходными файлами.

## Пример legacy Python-задания (v2)
Файл: `inbox/<job_id>.json`.

```json
{
  "schema": "chat-cloud-job/v2",
  "job_id": "example-20261119-001",
  "operation": "python",
  "filename": "task.py",
  "timeout_seconds": 1800,
  "input_files": [
    {
      "path": "uploads/example-20261119-001/source.zip",
      "name": "source.zip",
      "sha256": "optional-lowercase-sha256"
    }
  ],
  "python_code": "from pathlib import Path\\nimport os\\nsource = Path(os.environ['CLOUD_AGENT_INPUT_DIR']) / 'source.zip'\\nout = Path(os.environ['CLOUD_AGENT_OUTPUT_DIR'])\\n(out / 'summary.txt').write_text(f'{source.stat().st_size} bytes', encoding='utf-8')"
}
```

## Обработка
1. Входы загружаются **до** JSON задания.
2. Путь каждого входа должен быть внутри `uploads/<job_id>/`; `name` — basename без каталогов. Агент проверяет размер и, если передан, SHA-256.
3. После получения JSON агент перемещает его из `inbox/` в `running/`, загружает входные файлы в локальную папку и устанавливает переменные окружения.
4. Python-код запускается штатной локальной песочницей. Файлы, сохранённые в `CLOUD_AGENT_OUTPUT_DIR`, и стандартные артефакты sandbox worker собираются вместе.
5. Выходные файлы записываются в `artifacts/<job_id>/` одним Git tree commit.
6. Агент публикует `results/<job_id>.json`, затем `completed/<job_id>.json`, после чего удаляет временный `running/` marker.

## Переменные среды
- `CLOUD_AGENT_JOB_ID` — ID задания
- `CLOUD_AGENT_INPUT_DIR` — локальная папка входов
- `CLOUD_AGENT_OUTPUT_DIR` — локальная папка результатов

Используй `pathlib.Path`; создавай подкаталоги внутри output dir. Не полагайся на текущую рабочую директорию процесса.

## Результат
`results/<job_id>.json` включает:
- `schema: "chat-cloud-result/v2"`
- `status: "completed" | "failed"`
- сведения об входных файлах
- `output_files[]`: `name`, `path`, `size`, `sha256`
- `report`: stdout/stderr, exit status и диагностика sandbox
- `output_warnings[]`: файлы, которые не удалось вернуть

`completed/<job_id>.json` содержит статус, ссылку `result_path` и число выходных файлов.

## Лимиты
- JSON задания: не более 900 КБ
- один входной/выходной файл: не более 50 МиБ
- суммарные входы/выходы в одном направлении: не более 100 МиБ
- максимум 250 файлов в одном направлении
- `timeout_seconds`: 10–86400; default 1800
- для legacy v1/v2: только `operation: "python"`; v3 использует `operation: "task"`
- v1 без файлов принимается для обратной совместимости

## Поэтапные операции резервного копирования

Для явно запрошенной владельцем большой резервной копии допускается отдельная последовательность заданий, если это не запрещено активными правилами выбранной очереди. Каждый job_id обязан независимо соблюдать все лимиты одного задания; разделение на задания не позволяет превышать лимиты, обходить авторизацию или использовать неподдерживаемые операции. Рабочая цель — один ZIP-том до 40 МиБ на задание, общий вывод до 80 МиБ, до 200 файлов. При более строгих действующих ограничениях соблюдай их.

Дожидайся terminal-результата и проверяй SHA-256 каждого тома до отправки следующего. Храни общий манифест частей и не создавай дубликаты после сбоя. Для больших исходных файлов используй деление на диапазоны только при фактической поддержке обработчиком. Приватный runtime-репозиторий очереди не является постоянным хранилищем резервных копий; для архива используй отдельное согласованное хранилище.

## Безопасность
Python-код исполняется с правами текущего пользователя Windows (`full_access`). Private GitHub repo не является OS sandbox. Проверяй источник и код задания. Отдельно согласовывай необратимые операции.


## Site Files API v2 (дополнение)
Новый клиентский SDK вызывается как `sbx.files_v2`; прежний `sbx.files` сохранён. До расширенной операции получай `capabilities()`. Используй `list_all()` или `walk_all()` вместо предположения, что первая страница содержит весь каталог. Большие файлы передавай через `read_to_file()` / `write_file()`, используй resume ID после сетевого обрыва и проверяй SHA-256. ZIP и MySQL вызывай только при наличии соответствующих возможностей в capabilities.

### Удаление файлов и подтверждение результата

Перед удалением проверь все ссылки на файл и сохрани проверенную резервную копию. Успешный ответ удаления (`ok=true`, `outcome=success`, `fs.operation=delete`) означает, что сервер выполнил операцию и вернул идентификатор резервной копии.

После удаления проверяй отсутствие через полный список родительского каталога (`sbx.files_v2.list_all(parent_dir)`) и точное совпадение имени. Не вызывай `hash()` для уже удалённого файла: хеширование предназначено для существующего обычного файла, поэтому отсутствие не является ошибкой удаления. При неоднозначном сетевом результате сначала перечитай состояние и проверь резервную копию; не повторяй удаление вслепую.

В DCH Site Handler 2.1.3 отсутствующий файловый объект обозначается HTTP 404 и `error_code=file_not_found`. В обновлённом SDK `sbx.files_v2.exists(path)` возвращает `False` только для этого кода, а `hash()`/`stat()` выбрасывают `sbx.SbxFileNotFoundError`. Остальные ошибки (запрет доступа, защищённый путь, неподходящий тип объекта, сбой чтения) должны оставаться ошибками и не маскироваться как отсутствие файла. На старой версии SDK, где отдельного исключения ещё нет, используй `list_all()` как основной способ подтверждения удаления.

Если сервер подтвердил удаление, а повторный список подтвердил отсутствие файла, отмечай удаление как успешное; ожидаемое отсутствие — это успешное постусловие, а не статус failed.

### Защищённая запись и восстановление файлов (Python SDK 1.6.5+)

JSON v3 и Python SDK имеют разные контракты записи. Операция JSON `filesystem.write_text` создаёт новый файл в `CLOUD_AGENT_OUTPUT_DIR` и не перезаписывает уже существующий. Для замены существующего локального файла используй только `sbx.write_local_file(path, content, encoding="utf-8")`: перед заменой SDK создаёт и проверяет локальную копию; запись выполняется через временный файл с проверкой размера/SHA-256 и атомарной заменой.

Локальные копии можно перечислить через `sbx.list_local_file_backups(limit=100)` и восстановить через `sbx.restore_local_file_backup(backup_path)`. Восстановление проверяет копию и сохраняет текущее содержимое как undo-копию.

Для файлов сайта `sbx.files_v2.write_file(remote_path, local_source, overwrite=False)` создаёт новый файл. Чтобы заменить существующий файл, после подтверждения передай `overwrite=True`: SDK скачивает исходную серверную версию в локальный `backups/site_files/`, проверяет её размер/SHA-256 и передаёт ожидаемый исходный SHA-256 обработчику. Это предотвращает замену файла, который изменился после создания копии. Если резервирование или проверка не прошли, запись должна завершиться ошибкой.

Список копий сайта: `sbx.files_v2.site_file_backups(limit=100)`. Восстановление: `sbx.files_v2.restore_site_file_backup(backup_path)`; перед восстановлением текущая версия сайта также сохраняется как undo-копия. Эти копии лежат на компьютере Cloud Agent, а не на сервере. Корень обоих каталогов резервирования можно изменить переменной `CLOUD_AGENT_BACKUP_DIR`.

Не считай эти helper-методы JSON v3-операциями и не утверждай, что все Python-записи автоматически резервируются. После серверной загрузки дополнительно проверь содержимое через `read_to_file()` или `hash()`.

### Проверенный SDK-маршрут MySQL (Python v2)

Для MySQL запускай задание как `chat-cloud-job/v2` с `operation: "python"`. Каждый Python-скрипт явно импортирует `sbx`: `import sbx`. Объект `sbx` не создаётся автоматически.

Обнаруженные методы `sbx.files_v2`:
- `capabilities()`, `db_ping()`, `db_schema()`, `db_query()`, `db_execute(statements, operation_id=None)`;
- `db_export_create()`, `db_export_to_file()`;
- `db_backup_list()`, `db_backup_restore()`, `db_backup_restore_group(backup_ids)`, `db_backup_delete()`;
- файловые и ZIP-операции.

Подтверждённые сигнатуры: `capabilities()`; `db_ping()`; `db_schema(limit=100, cursor=0)`; `db_query(sql, params=None, max_rows=100, offset=0, max_bytes=131072)`; `db_execute(statements, operation_id=None)`; `db_backup_restore_group(backup_ids)`. Перед каждой задачей сверяй фактические capabilities текущего PHP Handler.

Порядок:
1. `import sbx`; `api = sbx.files_v2`.
2. `api.capabilities()`: для чтения требуется `database=true`, для записи — дополнительно `database_write=true` и `database_table_backups=true`. Для `db_backup_restore_group` требуется `database_group_restore=true`; для защищённого повтора — `database_idempotency=true`.
3. `api.db_ping()`, затем получи все страницы `api.db_schema(limit=100, cursor=0)` до `has_more=false`.
4. Перед записью изучи PK/UNIQUE/FK, типы, реальные данные, триггеры и каскадные зависимости. Составь порядок операций: родительские записи раньше дочерних.
5. Логически связанные изменения выполняй одним `api.db_execute([...])`: пакет содержит 1–100 отдельных INSERT/REPLACE/UPDATE/DELETE для одной целевой таблицы на оператор и работает как одна транзакция. Передавай значения через prepared params.
6. Для связывания родительских/дочерних записей используй `$ref` к `last_insert_id` или `affected_rows` более раннего оператора этого же пакета. Не угадывай ID и не дроби связанную запись на независимые вызовы. Читай `DB_SAFE_OPERATIONS_RU.md` перед любой записью.
7. Для нового логического пакета создай уникальный `operation_id` (16–128 допустимых ASCII-символов). Если capability `database_idempotency=true`, при сетевом обрыве повторяй точно тот же пакет с тем же operation_id; тот же ID с другим payload будет отклонён. Если capability false, не повторяй INSERT вслепую — сначала проверь состояние по уникальному бизнес-ключу.
8. Все backup-копии одного пакета получают общий `transaction_id`. Для восстановления связанных таблиц передавай полный набор backup_id одной группы в `api.db_backup_restore_group(backup_ids)`; операция создаёт undo-копии и проверяет входящие FK-зависимости.
9. После записи подтверди `transaction_committed=true`, backup ID/transaction_id и созданные ID. Перечитай строки через `db_query()` и проверь все связи, дубли и постусловия.

Не использовать прямое подключение MySQL/PDO, DDL, FTP, Shell, неподтверждённые endpoint или содержимое `config/db.php`. Не обходить отказ backup и ограничения таблиц.

#### Read-only диагностический шаблон

```python
import inspect
import json
import os
from pathlib import Path

import sbx

api = sbx.files_v2
report = {"sdk": "sbx.files_v2", "status": "started"}
try:
    caps = api.capabilities()
    report["capabilities"] = caps
    feature_map = caps.get("features", caps) if isinstance(caps, dict) else {}
    if not isinstance(feature_map, dict) or feature_map.get("database") is not True:
        raise RuntimeError("database capability not confirmed")

    report["db_ping"] = api.db_ping()
    report["db_schema_first_page"] = api.db_schema(limit=100, cursor=0)
    report["select_1"] = api.db_query("SELECT 1 AS test_value", max_rows=1)
    report["method_signatures"] = {}
    for name in ("db_ping", "db_schema", "db_query", "db_execute"):
        method = getattr(api, name, None)
        try:
            report["method_signatures"][name] = str(inspect.signature(method)) if method else "not available"
        except (TypeError, ValueError) as exc:
            report["method_signatures"][name] = f"signature unavailable: {exc}"
    report["status"] = "completed"
except Exception as exc:
    report["status"] = "failed"
    report["error"] = repr(exc)
finally:
    out = Path(os.environ["CLOUD_AGENT_OUTPUT_DIR"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "mysql_preflight.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
```

Если capabilities возвращает другую структуру, сначала изучи реальный ответ и адаптируй только чтение флагов. Не считай возможность подтверждённой по догадке; не выводи секретные поля.

Эксперименты:
- `c7194d2e8a634f5b91d70c3a6e2f48b1` — JSON v3: 11 операций, MySQL нет.
- `e2a91d4c6f7b48a09c3e5d1f8b2a6740` — NameError из-за отсутствующего `import sbx`.
- `f6b2d8c41a934e57b0c9d6e2a8f13570` — модуль `sbx` найден.
- `18d4b7a2c9e64f15b3a6d8f0c2e74961` — обнаружены `sbx.files_v2` и DB-методы; сигнатура `db_execute` не проверена.
- `a4c8f1e29b6d4370a5e8c2f719d34650` — capabilities, ping и read-only `SELECT 1` успешны; PHP handler 2.1.1, PHP 8.5.13, MySQL 8.4.8 и флаги database/database_write/database_table_backups=true. Проверка products id 7 / slug `segway-at10-le` вернула 0 строк в момент теста.
- INSERT/UPDATE/DELETE не выполнялись; наличие `db_execute` не доказывает end-to-end успешную запись.

