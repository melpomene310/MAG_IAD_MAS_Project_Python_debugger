# Воспроизведение эксперимента

Демонстрации запускаются без ключей по [README](../README.md). Для анализа сохранённого эксперимента достаточно открыть `comparison.csv`, а для поэпизодного просмотра — выбрать в [Trace Explorer](../trace-viewer/index.html) каталог с `trace.jsonl`. Строка `tasks.jsonl` содержит данные одного эпизода и оба вердикта.

## Пять задач разработки

Для повторного запуска нужны локальные источники SWE-smith, указанные в `manifest.json`, и соответствующие образы Docker. Пути к файлам задаются относительно манифеста. В рабочем окружении манифест находится в `.cache/repo-dev-pilot-final.json`. Проверка без API выполняется так

```bash
make repo-dev ARGS="--manifest .cache/repo-dev-pilot-final.json --check-only"
```

Следующая команда платная. Нужен ключ OpenRouter в переменной `OPENAI_API_KEY` локального файла `.env`. Укажите отдельный тег и согласованный бюджет в `DEV_BUDGET_USD`.

```bash
make repo-dev ARGS="--manifest .cache/repo-dev-pilot-final.json --live --max-usd ${DEV_BUDGET_USD} --run-tag dev-six --solvers workflow single_agent mas_blackboard mas_blackboard_no_evidence mas_debate mas_debate_self_review"
```

Оба режима Debate запускайте вместе, чтобы исходные решения были общими. В `results/repository_dev/dev-six/` сохраняются журнал, трассы, исходные состояния, конфигурации, манифест и таблицы. Запуск останавливается, если верхняя оценка следующей группы превышает остаток бюджета.

## Отдельный набор SWE-rebench

Исходный код должен быть в чистом Git-репозитории. Для проверки наличия образов и контрольных оценок без обращения к модели выполните

```bash
make final ARGS="--check-only --fetch-missing --pull-images"
```

Для всех 15 задач ожидаются `empty=False`, `reference=True`, `public=ok` и `validated=True`. Для нового платного эксперимента укажите согласованный потолок в `FINAL_BUDGET_USD` и новый тег.

```bash
make final RUN_TAG=study ARGS="--live --max-usd ${FINAL_BUDGET_USD} --solvers workflow single_agent mas_blackboard mas_blackboard_no_evidence mas_debate mas_debate_self_review"
```

При наличии сохранённого запуска test команда `make repo-report ARGS="--out results/recount results/final/study"` пересчитывает таблицы без API. Она проверяет совместимость протоколов и полноту эпизодов. Команда не объединяет dev и test.
