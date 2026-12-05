# Переносимая песочница: установка и восстановление runtime

Все компоненты хранятся в одной переносимой папке программы:

```text
CloudAgent/                         ← папка рядом с CloudAgent.exe
  CloudAgent.exe
  _internal/                        библиотеки PyInstaller
  config.json                       настройки
  cloud_agent.log                   журнал
  cloud_agent_control.json          состояние управления
  jobs/                             временные задания
  sandbox/
    handler.py, sbx.py, ...          небольшие helper-файлы
    sbx_config.json                 ключ хостингового обработчика
    .deepseekchat_service/          состояние службы песочницы
    python/                         встроенный Python 3.13.17 x64
    libs/                           pip, Selenium, Requests и зависимости
    browser/chrome/                 Chrome for Testing Stable x64
    browser/chromedriver.exe        соответствующий ChromeDriver
```

## Автоматическая установка

При первом запуске `CloudAgent.exe` скачивает Python, pip, Selenium/Requests, Chrome for Testing и ChromeDriver непосредственно в `CloudAgent\sandbox\`. Архивы и временные файлы установки также временно создаются внутри этой папки и удаляются после успешной установки.

Требуются Windows 10/11 x64, права записи в папку приложения и интернет-доступ к `python.org`, `bootstrap.pypa.io`, `pypi.org`, `googlechromelabs.github.io` и `storage.googleapis.com`.

## Ручное восстановление

Если автоматическая загрузка недоступна, скопируй в `CloudAgent\sandbox\` из полной старой песочницы папки `python`, `libs`, `browser`. Не копируй старые `.venv`, чаты, базу данных Chat, историю чатов и кэши. Встроенный Python должен иметь в файле `sandbox\python\python313._pth` следующие строки:

```text
python313.zip
.
..
..\libs
import site
```

Проверь наличие:
- `sandbox\python\python.exe`;
- `sandbox\libs\selenium\__init__.py`;
- `sandbox\browser\chrome\chrome.exe`;
- `sandbox\browser\chromedriver.exe`.

Версии Chrome и ChromeDriver должны совпадать.

## Перенос на другой компьютер

Закрой агент пунктом «Полностью завершить», затем скопируй всю папку `CloudAgent`, включая `CloudAgent.exe`, `_internal`, `sandbox`, `config.json`, `jobs` и журналы. При запуске с другого диска/компьютера корневой путь вычислится заново от местонахождения EXE, буква диска может поменяться.

GitHub Token защищён Windows DPAPI. На другом Windows-компьютере или под другой учётной записью Windows токен потребуется ввести повторно. Ключ хостинга хранится в `sandbox\sbx_config.json`; он переносится вместе с папкой. Секреты не передавай третьим лицам.

Не запускай переносимую папку из архива, не храни её в папке без прав записи и не извлекай USB во время обработки заданий.


## Восстановление Node.js и Git в локальной песочнице (v1.27.0+)

Node.js/npm и MinGit устанавливаются автоматически в `sandbox/node/` и `sandbox/git/`. Они не входят в ZIP-обновления Cloud Agent и не должны устанавливаться в Windows системно. При каждом запуске Cloud Agent проверяет версии и контрольные суммы установочных архивов; повреждённый архив не распаковывается. Если загрузка не удалась, проверь подключение к `nodejs.org` и `github.com`, закрой Cloud Agent и запусти его повторно. Для ручной диагностики проверь `sandbox/node/node.exe --version`, `sandbox/node/node.exe sandbox/node/node_modules/npm/bin/npm-cli.js --version` и `sandbox/git/cmd/git.exe --version`. Если локальная папка инструмента повреждена, переименуй только соответствующую папку `node` или `git` внутри `sandbox` после закрытия Cloud Agent; при следующем запуске компонент будет загружен заново. Не удаляй `python`, `libs`, `browser`, настройки, ключи или папку `data`.
