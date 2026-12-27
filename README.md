# Финансовые витрины МО: пять автономных агентов

Python 3.11+, запуск из корня распакованного архива. У каждого модуля отдельные Request, Result, функция run(data, llm=None) и CLI. Внешняя оркестрация и соединения с БД не требуются для локальных тестов.

## Быстрый старт

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m fin_agents.source_analysis_agent < examples/source_analysis_agent.json
python -m fin_agents.sql_developer_agent < examples/sql_developer_agent.json
```

В Windows активируйте окружение через .venv\Scripts\activate.bat в cmd. Примеры независимы. Первый покажет необходимость выбора сервера, второй использует уже подтверждённое сопоставление. Для PowerShell передавайте содержимое через Get-Content -Raw -Encoding UTF8 и конвейер в python -m.

## Модули

- [Requirements Agent: разбор ТЗ](docs/requirements_agent.md)
- [Source Analysis Agent: выбор ФВ](docs/source_analysis_agent.md)
- [SQL Developer Agent: подготовка SELECT](docs/sql_developer_agent.md)
- [Test Generator Agent: тезисы и SQL-проверки](docs/test_generator_agent.md)
- [Diagnostic Agent: локализация расхождений](docs/diagnostic_agent.md)

## YandexGPT

Для облачных вызовов задайте YANDEX_API_KEY и YANDEX_FOLDER_ID в окружении процесса через свой менеджер секретов. YANDEX_MODEL по умолчанию yandexgpt-5.1, задавайте имя модели без префикса gpt://. Адаптер core.py использует OpenAI-совместимый клиент и структурированный JSON. Документация: [Yandex AI Studio](https://aistudio.yandex.ru/en/docs/ai-studio/operations/generation/completions-structured).

Передавайте в модель только согласованные метаданные, обезличенные примеры и разрешённые фрагменты SQL. Модули не обезличивают содержимое автоматически. Не помещайте ключи и строки подключения в JSON. Модель можно подменить объектом с методом ask(task, data, schema), возвращающим экземпляр schema. Пример подмены в tests/test_agents.py.

## Использование из Python

```python
from pathlib import Path
from fin_agents import sql_developer_agent as developer

payload = Path("examples/sql_developer_agent.json").read_text(encoding="utf-8")
request = developer.Request.model_validate_json(payload)
result = developer.run(request)
print(result.model_dump_json(indent=2))
```

В CLI результат выводится в stdout. Ошибки выводятся в stderr с ненулевым кодом завершения. Наличие вопросов или непроверенных объектов является штатным результатом, а не исключением.

## Граница поставки

В этой версии нет LangChain, LangGraph, UI аккаунта, парсера XLSX, живого каталога кубов, сетевой проверки прав, исполнения SQL и сравнения наборов строк. Входы этих модулей представлены JSON-примерами. Агенты не создают и не изменяют объекты БД. В будущем оркестратор должен проверять вопросы и статусы до продолжения, хранить версии и счётчики, передавать только необходимые поля, а не весь контекст.

SQLGlot проверяет структуру и известные имена, но не заменяет изоляцию и разрешения сервера. Не выполняйте SQL автоматически. Понадобятся отдельная роль только для чтения, ограничения ресурсов, проверка разрешённых функций и контроль выбранного подключения. Реальные финданные в комплект не включены.

