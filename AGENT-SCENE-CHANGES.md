# 3D-сцена агентов — что добавлено

Новые файлы:
- static/vendor/three.module.min.js (Three.js r170, локально, CSP не меняли), RoundedBoxGeometry.js, three-LICENSE.txt
- static/agent-scene/ — index.js (инициализация, state machine, мост событий), kit.js, palette.js (цвета из CSS :root),
  agents-config.js, characters.js, actor.js, paths.js (граф waypoints), props.js (мебель),
  scenes/office.js (Deep), scenes/apartment.js (Quick), behaviors/idle.js, behaviors/pipeline.js,
  behaviors/quick-work.js, morph.js, overlay.js (облачка, hover-карточка, статус шага)
- static/agent-scene.css

Изменённые файлы:
- templates/layout.html — подключены agent-scene.css и <script type="module" src="/static/agent-scene/index.js?v=1">, подняты ?v= у app.js, i18n.js, audit-extras.js
- static/app.js — sceneEvent(...) одной строкой в handleEvent, runAudit, runDemo
- static/audit-extras.js — событие mode (renderModeChoices + переключатель) и upload (addFiles)
- static/i18n.js — ключи scene* на ru/kk/en

События window "agentscene": mode, upload, start, document_ready, agents, agent_done, validating, result, done, error.
