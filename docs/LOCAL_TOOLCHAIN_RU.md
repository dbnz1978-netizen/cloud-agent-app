# Локальные инструменты разработки Cloud Agent

Начиная с версии 1.27.0 локальная песочница автоматически подготавливает инструменты, необходимые для сборки и проверки приложений.

## Состав и размещение

- Node.js 26.14.0 LTS x64 — `sandbox/node/node.exe`.
- npm 11.21.3 — `sandbox/node/node_modules/npm/bin/npm-cli.js` и `sandbox/node/npm.cmd`.
- Git for Windows MinGit 2.56.1(2) x64 — `sandbox/git/cmd/git.exe`.
- npm user/global config, global prefix and cache — `sandbox/node/npmrc`, `sandbox/node/npm-global.npmrc`, `sandbox/npm-global/` и `sandbox/npm-cache/`.
- Git global config — `sandbox/git-home/.gitconfig`.

Эти файлы не входят в ZIP обновления Cloud Agent: каждый компьютер загружает их непосредственно с официальных источников на первом запуске версии 1.27.0 или новее. Node.js SHA-256 сверяется с официальным `SHASUMS256.txt`; архив MinGit сверяется с SHA-256 официального GitHub Release.

## Доступ из заданий

Для задания `chat-cloud-job/v2` в режиме `full_access` локальные каталоги Node.js и Git добавляются в `PATH` только создаваемого процесса Python-задания. PATH Windows и глобальные переменные среды пользователя не меняются. Переменные `CLOUD_AGENT_NODE_EXECUTABLE`, `CLOUD_AGENT_NPM_CLI` и `CLOUD_AGENT_GIT_EXECUTABLE` указывают на точные файлы инструментов.

AppContainer-режим не получает этот доступ. Не переключай режим изоляции ради установки инструментов; используйте `full_access` только для доверенных локальных задач разработки.

npm использует локальные пользовательский/глобальный конфиги, prefix глобальных пакетов и кеш в папке Cloud Agent. Git использует отдельный глобальный конфиг. Системные настройки Git и Node.js не меняются. Для запуска npm из Python под Windows можно использовать `cmd.exe /c npm.cmd --version` или напрямую `node.exe <путь к npm-cli.js> --version`.

## Проверка

Из Python-задания:

```python
import os
import subprocess

print(subprocess.run(["node", "--version"], check=True, capture_output=True, text=True).stdout.strip())
print(subprocess.run(["git", "--version"], check=True, capture_output=True, text=True).stdout.strip())
subprocess.run(["cmd.exe", "/c", "npm.cmd", "--version"], check=True)
```

Проверка скачанных файлов выполняется до распаковки. Если Node.js или Git временно недоступны, Cloud Agent всё равно запускается, записывает причину в `cloud_agent.log` и повторяет подготовку при следующем старте.

При замене версии инструмента новая папка сначала распаковывается во временное место; предыдущая папка сохраняется до успешной замены. Обновлятор Cloud Agent защищает `sandbox/node/`, `sandbox/git/`, `sandbox/npm-cache/` и `sandbox/git-home/` от перезаписи при установке обновления приложения.
