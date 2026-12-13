# Контрольная проверка датасетов

Для первичной технической проверки использовали один Python-дефект из каждого источника.
Контроли запускали без LLM, с отдельным чистым Docker-контейнером для каждого патча.
Образы зафиксированы по digest, исходные файлы и рабочие манифесты находятся в
`data/repo-controls/` и `data/repo_harbor/`.

| Источник и задача | Версия источника | Пустой патч | Эталонный патч |
|---|---|---|---|
| SWE-smith · `pytest-dev__iniconfig.16793ead.combine_module__sy5zqtse` | `ea6d7173829c7ec8fa16c22055699ff2e9188091` | 0/21 целевых, 7/7 регрессий | 21/21 целевых, 7/7 регрессий |
| SWE-bench Pro V2 · `instance_internetarchive__openlibrary-0a90f9f0256e4f933523e9842799e39f95ae29ce-v76304ecdb3a5954fcf13feb710e8c40fcf24b73c` | `66f92766bba642462d4bbe5479e83f91f9211862` | 17/34 обязательных | 34/34 обязательных |
| SWE-rebench V2.1 · `3yourmind__django-migration-linter-258` | `0e0ee91c0e8b09472167ed6edc36dd22dd8e4c09` | 36/37 | 37/37 |

Образы:

- SWE-smith — `jyangballin/swesmith.x86_64.pytest-dev_1776_iniconfig.16793ead@sha256:d737c0b8e456fffbef75601a79b820c6f7bda4191c416afd173c7c233310a2cd`
- SWE-bench Pro V2 — `ghcr.io/scaleapi/swe-bench_pro-v2@sha256:f4c67a3d825b856859b2c37065919bfb2df0d8c19edaedb250db2986d9621638`
- SWE-rebench V2.1 — `docker.io/swerebenchv2/3yourmind-django-migration-linter@sha256:93a90974d3f8462b212b9083926b053290f0ced08022e95af305185b0d440eae`

Для повторения в рабочей копии с подготовленными манифестами:

```bash
make repo-dev ARGS="--manifest data/repo-controls/smith.json --check-only"
make final BACKEND=repository ARGS="--manifest data/repo-controls/final-candidates.json --check-only"
```

Контроль подтверждает запуск проверяющих механизмов и реакцию на известные патчи.
Результаты решателей и итоговый отбор задач требуют отдельных прогонов.

В обычной рабочей копии каждого из трёх кейсов диагностика подтвердила отсутствие
подключённых файлов оценщика и эталонного патча, ключа модели и Docker-сокета.
Из сетевых интерфейсов был доступен loopback. У репозитория в рабочей копии один
начальный коммит.

Для dev-пилота подготовлен `data/repo-controls/dev-pilot.json` с пятью задачами
SWE-smith из `pytest-dev/iniconfig`. Кандидаты проверены до запусков решателей.
Всем архитектурам доступна одна команда публичных тестов `python -m pytest -q`.
Этот набор позволяет проверить интеграцию и оценить расход при повторном
использовании образа одного репозитория.

[SWE-smith](https://huggingface.co/datasets/SWE-bench/SWE-smith)
· [SWE-bench Pro V2](https://github.com/scaleapi/SWE-bench_Pro-os/tree/66f92766bba642462d4bbe5479e83f91f9211862/v2)
· [SWE-rebench V2.1](https://huggingface.co/datasets/ibragim-bad/SWE-rebench-V2.1-harbor/tree/0e0ee91c0e8b09472167ed6edc36dd22dd8e4c09)
