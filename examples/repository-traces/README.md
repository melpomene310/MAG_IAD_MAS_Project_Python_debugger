# Примеры для визуализации

В каталогах Workflow, Single Agent, Blackboard, Debate и обеих абляций лежат трассы,
результаты и финальные патчи Docker-прогонов с фейковой моделью. Тесты учебного проекта
выполнялись внутри контейнеров. В `project-before/` находится исходный проект, а
`project-after/` показывает применение итогового патча Workflow.

Откройте [Trace Explorer](../../trace-viewer/index.html) и через **Choose a folder**
выберите этот каталог. Команда `make repo-trace-examples` повторяет все шесть прогонов
и экспортирует новые файлы в `results/repository_trace_examples/`.
