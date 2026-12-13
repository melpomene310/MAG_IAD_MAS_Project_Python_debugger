# Трассы DebugMAS для визуализации

Готовые примеры находятся в [examples/repository-traces](../examples/repository-traces/). Workflow и Single Agent реально запущены на учебной задаче в Docker с фейковой моделью. Blackboard, Debate и обе абляции представлены синтетическими сценариями, которые задают ожидаемый формат событий. Они не входят в экспериментальные результаты.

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

Каждая строка `trace.jsonl` содержит один JSON-объект. События репозиторного режима имеют поля `trace_version=1`, `run_id`, `dataset`, `task_id`, `solver`, `repeat_idx`, `agent`, `event` и `ts`. Поле `mode` отличает `experiment`, `docker_smoke`, `fixture_smoke` и `illustration`. Поле `step` может быть пустым или совпадать у нескольких событий. Для хронологии сохраняйте порядок строк JSONL.

Ключ эпизода состоит из `run_id + dataset + task_id + solver + repeat_idx`. Один файл может содержать несколько решателей и повторов. `checkpoint_id` связывает общую генерацию кандидатов Debate и ветку самопроверки. Существующий [Trace Explorer](../trace-viewer/README.md) понимает прежний формат ConDefects и может показать базовые события. Для полного представления нового режима нужны группировка по ключу эпизода, статус независимой оценки и отображение событий MAS.

| Событие | Полезные поля |
|---|---|
| `task_start` | `result.repo`, `result.problem_statement` |
| `role_call` | `agent`, `step`, `output_limit` |
| `llm_call` | `result.content`, `result.tool_calls`, `usage` |
| `tool_call` | `tool`, `result.status`, `result.output` |
| `patch_submitted` | `result.snapshot_id` |
| `checkpoint_saved`, `checkpoint_restored` | `result.checkpoint_id`, `result.generation_solver` при восстановлении |
| `task_end` | `result.status`, первый и выбранный идентификаторы патча, `usage` |
| `grade_result` | `result.stage`, `result.status`, `result.passed`, идентификатор патча при наличии |

Событие `task_end` показывает, как завершился решатель. Индикатор качества берите из `grade_result` с `stage=final`. Если этого события нет, показывайте статус «ожидается оценка». `infra_error` следует показывать отдельно от отрицательного вердикта `graded`. В версии с учебной задачей качество дополнительно записывается в `result.json` как `fixture_success`.

Для MAS используйте `role_assigned`, `blackboard_updated`, `budget_reserve`, `review_started`, `review_completed`, `candidate_revised` и `arbiter_selected`. Событие сохраняет автора в `agent`. В `result` указывайте следующую роль, идентификатор снимка, режим проверки и ссылку на состояние, когда эти поля применимы. Синтетические JSONL в примерах показывают переходы ролей, независимые ветви и сравнение cross/self.
