# Отладочные модели

Для сравнения на test и контрольного прогона dev используется [общая конфигурация](repository-experiments.md). Два дополнительных профиля предназначены только для разработки на подготовленном манифесте SWE-smith со `split=dev`. Путь к такому локальному файлу задаётся переменной `DEV_MANIFEST`. Файлы задач и журналы в Git не входят.

## Без оплат

При отсутствии локальных задач начните с `make smoke SOLVER=mas_debate`. Эта проверка использует готовый сценарий. Если задачи подготовлены, проверьте доступность образов и тесты.

```bash
make repo-dev ARGS="--manifest ${DEV_MANIFEST} --check-only"
```

[Профиль Ollama](../configs/repo/local_pilot.yaml) рассчитан на уже установленную локальную модель с поддержкой инструментов. Контейнер должен видеть сервер по адресу `http://host.docker.internal:11434`. Для этого режима нужны локальная модель и рабочий dev-манифест. Облачные модели Ollama отклоняются.

```bash
make repo-dev REPO_CONFIG=configs/repo/local_pilot.yaml ARGS="--manifest ${DEV_MANIFEST} --local-model qwen3:8b --run-tag local-pilot --solvers mas_blackboard"
```

## Отдельный платный пилот

[Профиль DeepSeek](../configs/repo/deepseek_small.yaml) ограничивает эпизод 100 000 токенов, 30 вызовами и 600 секундами. Он требует адрес OpenRouter `https://openrouter.ai/api/v1` и задаёт один маршрут `sail-research/fp4` с ценовыми ограничениями. Его доступность зависит от провайдера.

Команда `make deepseek-dev` выбирает этот профиль. Укажите манифест, новый тег и явный потолок в долларах. Пример платного запуска после согласования бюджета задаёт один метод.

```bash
make deepseek-dev ARGS="--manifest ${DEV_MANIFEST} --live --max-usd ${DEV_BUDGET_USD} --run-tag small-dev --solvers workflow"
```

Результаты dev сохраняются в `results/repository_dev/`. Для финала используйте только `make final` с [experiment.yaml](../configs/repo/experiment.yaml).
