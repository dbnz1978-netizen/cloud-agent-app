# Восстановление runtime Cloud Agent

Все компоненты локальной песочницы устанавливаются в `sandbox/` рядом с приложением.

## Автоматическая установка
Запусти Cloud Agent с доступом к Интернету и правом записи в папку приложения. Установщик загружает Python Embeddable x64, pip, Selenium/Requests, Chrome for Testing Stable x64 и ChromeDriver той же версии.

## Проверка Chrome и ChromeDriver
Для проверки совместимости сравнивай полный четырёхчастный номер версии продукта Chrome и ChromeDriver. Дополнительный git revision в скобках у ChromeDriver не является частью версии продукта.

## Ручное восстановление
1. Закрой Cloud Agent.
2. Удали только неполные каталоги `sandbox/browser/chrome` и `sandbox/browser/chromedriver.exe`. Не удаляй `sandbox/sbx_config.json` с ключом хостинга.
3. Запусти Cloud Agent снова с подключённым Интернетом.
4. Если автоматическая загрузка заблокирована, используй официальную страницу Chrome for Testing: https://googlechromelabs.github.io/chrome-for-testing/ . Архивы Chrome и ChromeDriver должны быть одной версии.

## Журналы
При ошибке сохрани `cloud_agent.log`, `cloud_agent_crash.log` и `run_source_console.log`. Перед передачей убедись, что в них нет токенов, ключей и иных секретов.
