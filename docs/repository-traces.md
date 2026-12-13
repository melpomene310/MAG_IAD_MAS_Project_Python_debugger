# Трассы DebugMAS для визуализации

Готовые примеры находятся в [examples/repository-traces](../examples/repository-traces/). Все шесть конфигураций запускались на учебной задаче в Docker с фейковой моделью и настоящими тестами проекта. Трассы фиксируют работу решателей на учебном примере.

## Что создаёт запуск

В новых прогонах поле `result.remaining` события `tool_call` содержит остаток ресурсов после вызова инструмента. Поле `feedback` отмечает предупреждение о повторениях. Событие `patch_recovered` перед `patch_submitted` отмечает восстановление несданного изменения при исчерпании лимита. Это одна сдача патча.

    results/
    ├── repo_smoke/<run_id>/
    │   ├── trace.jsonl        # ход работы над учебной задачей
    │   ├── result.json        # первый и финальный патчи, расход и статус
    │   └── final.patch        # итоговый diff, если есть кандидат
    └── final/<run_tag>/
        ├── trace.jsonl        # события всех конфигураций и повторов
        ├── journal.jsonl      # журнал для возобновления
        ├── tasks.jsonl        # строка на эпизод, включая оценки и патчи
        ├── manifest.json      # использованные задачи и версии
        ├── meta.json          # зафиксированные конфигурации и протокол
        ├── metrics.json       # метрики и парные сравнения
        ├── summary.csv        # сводная таблица по конфигурациям
        └── checkpoints/       # исходные состояния для пар Debate/A2

Запуск меняет копию исследуемого проекта в Docker. После эпизода контейнер удаляется, а итоговый diff сохраняется. В примерах рабочая копия `project-before` содержит дефект, а `project-after` получена применением итогового diff. Так можно показать, как меняется код, без подключения к Docker.

Для своих файлов используйте команды ниже. Передача `.env`, рабочего кэша, скрытых тестов и полного каталога результатов для визуализации не требуется.

    make repo-docker-smoke SOLVER=workflow
    make repo-docker-smoke SOLVER=single_agent

## Группировка событий

Каждая строка `trace.jsonl` содержит один JSON-объект. События репозиторного режима имеют поля `trace_version=1`, `run_id`, `dataset`, `task_id`, `solver`, `repeat_idx`, `agent`, `event` и `ts`. Поле `mode` отличает `experiment`, `local_dev`, `docker_smoke`, `fixture_smoke` и `illustration`. Поле `step` может быть пустым или совпадать у нескольких событий. Для хронологии сохраняйте порядок строк JSONL.

Ключ эпизода состоит из `run_id + dataset + task_id + solver + repeat_idx`. Один файл может содержать несколько решателей и повторов. `checkpoint_id` связывает общую генерацию кандидатов Debate и ветку самопроверки. [Trace Explorer](../trace-viewer/README.md) отдельно показывает эпизоды, назначения ролей и статус независимой оценки. Формат ConDefects также поддерживается.

| Событие | Полезные поля |
|---|---|
| `task_start` | `result.repo`, `result.problem_statement` |
| `role_call` | `agent`, `step`, `output_limit` |
| `llm_call` | `result.content`, `result.tool_calls`, `usage` |
| `tool_call` | `tool`, `result.status`, `result.output` |
| `role_assigned` | Роль, причина, лимит вызовов `max_calls`, гипотеза исследования |
| `role_report` | Статус отдельного вызова без инструментов для завершения отчёта. Если агент ответил сразу, события нет |
| `blackboard_updated` | `observations` с путями и выдержками `evidence`, `checks`, `review`, `patches` |
| `review_completed` | Кандидат, автор ревью, `snapshot_id`, статус, `revise`, аргумент и публичные проверки |
| `candidate_revised` | `changed` и идентификатор версии после рассмотрения замечания |
| `patch_submitted` | `result.snapshot_id` |
| `checkpoint_saved`, `checkpoint_restored` | `result.checkpoint_id`, `result.generation_solver` при восстановлении |
| `task_end` | `result.status`, первый и выбранный идентификаторы патча, `usage` |
| `grade_result` | `result.stage`, `result.status`, `result.passed`, идентификатор патча при наличии |

Событие `task_end` показывает, как завершился решатель. Индикатор качества берите из `grade_result` с `stage=final`. Если этого события нет, показывайте статус «ожидается оценка». `infra_error` следует показывать отдельно от отрицательного вердикта `graded`. В версии с учебной задачей качество дополнительно записывается в `result.json` как `fixture_success`.

В трассах V2 поле `agent` указывает автора события. Чтобы проверить передачу сведений в Blackboard, найдите первое назначение `developer` и последнее `blackboard_updated` перед ним. Если разработчик назначен сразу, этапа исследования не было. Для Debate сравните `snapshot_id` в `review_completed` и `candidate_revised` для одного кандидата. Разные идентификаторы означают, что замечание относится к предыдущей версии. Значение `revise: null` означает отсутствие вердикта. Событие `developer_context` показывает фактическую передачу записей исследователей. В A1 значение `research_received` равно нулю. Событие `candidate_restored` объясняет, почему при регрессии выбрана ранее проверенная версия.
