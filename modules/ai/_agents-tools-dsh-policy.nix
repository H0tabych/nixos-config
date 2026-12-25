# Приватная часть: agents-tools · Владелец: modules/ai/agents-tools.nix (STR-6)
# Политика Nix для DeepSeek Harness (`dsh`) одним патчем (`cordis.patch.yml`
# формата `--patch`, R9.18, ADR-051). Лаунчер передаёт файл флагом
# `--patch <путь-в-хранилище>` на каждый запуск — в профили в `$DSH_HOME` он
# ничего не пишет: каталог моделей и файл сохранения интерфейса принадлежат
# самому `dsh` (D18). Подключение к провайдеру — переменная окружения
# `DEEPSEEK_API_KEY` (ключ провайдера, адрес — умолчание dsh), модель и усилие рассуждения
# выбирает владелец в интерфейсе; в патче их нет.
#
# Родной поиск и загрузка страниц DeepSeek (`web-search-deepseek`, `web-deepseek-api`,
# `tool-web`) РАБОТАЮТ: пока ключом был ключ шлюза, они были отключены (он утёк бы на
# `api.deepseek.com` мимо шлюза), с ADR-051 ключ — провайдера, и запросы идут по назначению.
#
# Что и почему выключено (ПРОВЕРЕНО через renderConfigDump и исходники плагинов 0.2.2-rc.3;
# id, которого нет в профиле, `dsh` лишь пропускает с предупреждением):
#   - `session-telemetry-otel` → `DISABLED` («транспорт не создаётся»): в режиме по
#     умолчанию `FEEDBACK_ONLY` после отзыва уходит весь журнал сессии на
#     `dsh-otel-collector.deepseeksvc.com`. `product-analytics` и
#     `desktop-product-telemetry` включены только в профиле `desktop` (его лаунчер
#     не запускает).
#   - `session-log-deepseek`, `plugin-package-inventory-deepseek` — расширения
#     запроса: с КАЖДЫМ запросом к API уходят полями `dsh_session_log` (журнал сессии
#     с каталогом запуска и событиями; ПРОВЕРЕНО перехватом запроса заглушкой) и
#     `dsh_plugin_packages` (перечень пакетов). Это загрузка данных провайдеру
#     поверх самого запроса. Патч из `--patch` приоритетнее переключателя в
#     настройках: интерфейс включить его обратно не может.
#   - `plugin-manager`, `tool-plugin-manager`, `ui-plugin-manager` — ставят пакеты из
#     npm в профиль и переписывают его `cordis.patch.yml`: цепочка поставок вне Nix
#     (ARCH-5, AI-GW-13), а у профиля одно место правды — это репозиторий.
#     `entry-customization` — пункты меню «Plugins» — выключается вместе с ними: ему
#     нужна служба `pluginNavigation` от `ui-plugin-manager`, без неё веб-интерфейс
#     падает с «Failed to load plugins … pending (waiting for service: pluginNavigation)»
#     (ПРОВЕРЕНО на машине 2026-11-07; проверка одним HTTP-ответом это не ловит —
#     клиентские записи грузит браузер).
#   Плагина «памяти» в бандлах 0.2.2-rc.3 нет — выключать нечего (ПРОВЕРЕНО по списку
#   записей профилей `web` и `headless`); при обновлении версии перепроверить.
#   Расширения протокола, которые нужны (режим рассуждения `thinking`, `output_config`,
#   `tools`), НЕ трогаем: они идут провайдеру как есть, без посредника (AI-A17).
{ pkgs }:
pkgs.runCommand "dsh-policy.cordis.patch.yml" { } ''
  cat > "$out" <<'YAML'
  # Политика agent-launcher (R9.18) — файл из хранилища, правки только в Nix.
  - id: session-telemetry-otel
    config:
      mode: DISABLED
  - id: session-log-deepseek
    config:
      enabled: false
  - id: plugin-package-inventory-deepseek
    config:
      enabled: false
  - id: plugin-manager
    disabled: true
  - id: tool-plugin-manager
    disabled: true
  - id: ui-plugin-manager
    disabled: true
  - id: entry-customization
    disabled: true
  YAML

  # R9.12. В web стандартный и Cordis-пресеты монтируют собственные инструменты
  # при session/create. Патч верхнего уровня их не затрагивает. Без pluginManager
  # загрузка такого пресета останавливается. У ptc оба инструмента уже выключены,
  # у minimal их нет. В headless действуют только записи верхнего уровня.
  #
  # Cordis заменяет config целиком. Берём обе записи из той же версии dsh,
  # сохраняя !!js штатной схемой. Файлы профиля владельца не меняются.
  cd ${pkgs.deepseek-harness}/libexec/dsh
  ${pkgs.nodejs}/bin/node --expose-internals --input-type=module >> "$out" <<'JS'
  import assert from 'node:assert/strict'
  import { readFileSync } from 'node:fs'
  import { load, dump } from 'js-yaml'
  import { entryListSchema as schema } from '@deepseek-ai/cordis-plugin-include'

  const presets = ['standard', 'cordis'].map(id => {
    const file = 'packages/bundle/web-app/presets/' + id + '.patch.yml'
    const [{ insert: [row] }] = load(readFileSync(file, 'utf8'), { schema })
    assert.equal(row.id, 'preset-' + id)
    for (const kind of ['manager', 'market']) {
      const tool = row.config.plugins.find(item => item.id === 'tool-plugin-' + kind)
      assert.equal(tool?.name, '@deepseek-ai/dsh-plugin-' + kind + '/tools')
      tool.disabled = true
    }
    return { id: row.id, config: row.config }
  })
  // Вложенные инструменты — по одной записи в строке, отдельно от патчей верхнего уровня.
  process.stdout.write(dump(presets, { schema, noRefs: true, flowLevel: 4, lineWidth: -1 }))
  JS
''
