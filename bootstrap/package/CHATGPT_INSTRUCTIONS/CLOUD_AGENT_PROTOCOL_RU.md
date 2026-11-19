# Протокол Cloud Agent v2

Репозиторий: `dbnz1978-netizen/chatgpt-cloud-agent`, ветка `main`. Локальный агент опрашивает `inbox/` примерно каждые 15 секунд.

## Каталоги
- `inbox/` — новые JSON задания
- `running/` — маркеры выполняемых заданий
- `completed/` — финальные маркеры
- `results/` — JSON отчёты
- `uploads/<job_id>/` — входные вложения
- `artifacts/<job_id>/` — выходные файлы

## Пример задания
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
  "python_code": "from pathlib import Path\nimport os\nsource = Path(os.environ['CLOUD_AGENT_INPUT_DIR']) / 'source.zip'\nout = Path(os.environ['CLOUD_AGENT_OUTPUT_DIR'])\n(out / 'summary.txt').write_text(f'{source.stat().st_size} bytes', encoding='utf-8')"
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
- только `operation: "python"`
- v1 без файлов принимается для обратной совместимости

## Безопасность
Python-код исполняется с правами текущего пользователя Windows (`full_access`). Private GitHub repo не является OS sandbox. Проверяй источник и код задания. Отдельно согласовывай необратимые операции.
