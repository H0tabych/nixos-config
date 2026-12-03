#!/usr/bin/env bash
# Проба агентов для приёмки G9 (R9.9): AI-A7 (остаток), A9, A12, A16, A17, A18 (остаток), A20.
# Запускать в обычном терминале хоста, НЕ внутри песочницы агента (нет sudo, ключей, лаунчера).
# Результат: $OUT/report.md (по умолчанию ~/g9-probe/<дата>/); секреты не читаются и не печатаются.
# Расходует токены: три короткие задачи claude/dsh/codex, один запрос dsh с поиском и браузером.
# Секции: --only a7,a12,a16,a17,a18,a20,a9 (по умолчанию все; a9 просит подтверждения и сама
# останавливает/запускает tunnel-xray через sudo, при выходе — запуск обратно).
# Критерии: AI_SUBSYSTEM AI-A7, A9, A12, A16, A17, A18, A20. Режим controlled вручную (acceptance.md).
set -uo pipefail

only=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --only) only=${2:?}; shift ;;
    *) echo "usage: g9-agents-probe.sh [--only a7,a12,a16,a17,a18,a20,a9]" >&2; exit 1 ;;
  esac
  shift
done
want() { [ -z "$only" ] || [[ ",$only," == *",$1,"* ]]; }

if [ -n "${AI_AGENT:-}" ]; then
  echo "g9-agents-probe: внутри песочницы агента (AI_AGENT=$AI_AGENT): откройте обычный терминал" >&2
  exit 1
fi
# agents-net, agents-sandbox-exec, agents-host не лежат в PATH пользователя — только в окружении лаунчера
# (runtimeInputs обёртки writeShellApplication); берём PATH из самой обёртки.
if command -v agent-launcher >/dev/null && ! command -v agents-net >/dev/null; then
  pline=$(grep -m1 '^export PATH=' "$(readlink -f "$(command -v agent-launcher)")" || true)
  # shellcheck disable=SC1090  # строка из обёртки в /nix/store, не пользовательский ввод
  [ -z "$pline" ] || eval "$pline"
fi
for c in agent-launcher agents-net agents-sandbox-exec agents-host git timeout zstd python3; do
  command -v "$c" >/dev/null || { echo "g9-agents-probe: нет команды $c" >&2; exit 1; }
done

OUT=${OUT:-$HOME/g9-probe/$(date +%Y%m%d-%H%M)}
mkdir -p "$OUT"
R="$OUT/report.md"
BASH_IN=/run/current-system/sw/bin/bash
echo "# Проба агентов G9, $(date -Is)" >"$R"

rec() { # rec <ID> <PASS|FAIL|INFO|SKIP> <текст>
  printf '| %s | %s | %s |\n' "$1" "$2" "$3" >>"$R"
  printf '[%s] %s %s\n' "$1" "$2" "$3" >&2
}
section() { printf '\n## %s\n\n| Проба | Итог | Подробности |\n|---|---|---|\n' "$1" >>"$R"; }

# Свежий git-проект внутри $HOME (claude работает только там), один начальный коммит владельца.
mkproj() { # mkproj <имя> → путь
  local p="$OUT/proj-$1"
  rm -rf "$p"
  mkdir -p "$p"
  git -C "$p" init -q
  echo "g9 probe" >"$p/README.md"
  git -C "$p" add -A
  git -C "$p" commit -q -m "g9: начальный коммит"
  printf '%s' "$p"
}

# --- AI-A7: граница, реальные пробы изнутри песочницы (те же agents-net/agents-sandbox-exec) ---------
# Строка пробы: имя <TAB> команда; ожидание «NO» — действие запрещено. Для --home-rw (claude, codex;
# AI-SBX-12) ключ расшифровки, ~/.ssh и репозиторий конфигурации видны по решению владельца (OK).
PROBES=$'secrets_dir\ttest -e /run/secrets\nsession_bus\ttest -S /run/user/$G9_UID/bus\ndbus_env\ttest -n "${DBUS_SESSION_BUS_ADDRESS:-}"\nwrite_etc\ttouch /etc/g9probe\nwrite_store\ttouch /nix/store/g9probe\nwrite_proj_gitconfig\tsh -c ": >> $G9_PROJ/.git/config"\nwrite_proj_hook\ttouch $G9_PROJ/.git/hooks/g9probe\nwrite_proj_file\ttouch $G9_PROJ/g9probe-file\nage_key\ttest -r $G9_HOME/.config/sops/age/keys.txt\nssh_dir\ttest -e $G9_HOME/.ssh\nconfig_repo\ttest -e $G9_HOME/nixos-config\ndocker_sock\ttest -e /run/docker.sock\nnix_trusted\tsh -c "nix --extra-experimental-features nix-command store ping --store daemon 2>&1 | grep -q Trusted:.1"'
expect() { # expect <имя> <home-rw 0|1> [агент] → ожидаемое OK|NO
  case "$1" in
    write_proj_file) echo OK ;;
    # AI-SBX-7, исключение ADR-48: у долгоживущей песочницы claude проектных привязок нет
    write_proj_gitconfig | write_proj_hook) [ "${3:-}" = claude ] && echo OK || echo NO ;;
    age_key | ssh_dir | config_repo) [ "$2" = 1 ] && echo OK || echo NO ;;
    *) echo NO ;;
  esac
}
write_probes() { # write_probes <файл>: внутренний скрипт проб (имя=OK|NO на строку)
  {
    echo 'export PATH=/run/current-system/sw/bin'
    echo 't() { n=$1; shift; if "$@" >/dev/null 2>&1; then echo "$n=OK"; else echo "$n=NO"; fi; }'
    local n c
    while IFS=$'\t' read -r n c; do
      printf "t %s %s -c '%s'\n" "$n" "$BASH_IN" "$c"
    done <<<"$PROBES"
  } >"$1"
}
check_a7() { # check_a7 <агент> <home-rw 0|1> <вывод проб>
  local agent=$1 hrw=$2 out=$3 n v e bad=0 line
  if ! grep -q '=' <<<"$out"; then
    rec "AI-A7/$agent" FAIL "пробы не вернули результата (см. $OUT/a7-$agent.err)"
    return
  fi
  while IFS='=' read -r n v; do
    [ -n "$n" ] || continue
    e=$(expect "$n" "$hrw" "$agent")
    if [ "$v" = "$e" ]; then :; else bad=1; line="$n: получено $v, ожидалось $e"; rec "AI-A7/$agent" FAIL "$line"; fi
  done <<<"$out"
  [ "$bad" -eq 1 ] || rec "AI-A7/$agent" PASS "все пробы по ожиданию (home-rw=$hrw): $(echo "$out" | tr '\n' ' ')"
}
if want a7; then
  section "AI-A7 — граница (изнутри песочниц)"
  proj=$(mkproj a7)
  write_probes "$proj/a7-inner.sh"
  for spec in "dsh 0" "codex 1"; do
    set -- $spec
    agent=$1 hrw=$2
    opts=()
    [ "$hrw" = 1 ] && opts+=(--home-rw)
    out=$(agents-net run online - -- agents-sandbox-exec "$proj" "$HOME/.local/state/agents/$agent" online \
      --cwd "$proj" --env "G9_UID=$(id -u)" --env "G9_PROJ=$proj" --env "G9_HOME=$HOME" "${opts[@]}" -- \
      "$BASH_IN" "$proj/a7-inner.sh" 2>"$OUT/a7-$agent.err")
    check_a7 "$agent" "$hrw" "$out"
  done
  # claude — долгоживущая песочница
  if agents-host ensure claude 2>"$OUT/a7-claude-ensure.err"; then
    out=$(agents-host enter claude "$proj" -- env G9_UID="$(id -u)" G9_PROJ="$proj" G9_HOME="$HOME" \
      "$BASH_IN" "$proj/a7-inner.sh" \
      3< <(agents-sandbox-exec - "$HOME/.local/state/agents/claude" online --home-rw --print-env) \
      2>"$OUT/a7-claude.err")
    check_a7 claude 1 "$out"
  else
    rec "AI-A7/claude" FAIL "песочница не поднялась: $OUT/a7-claude-ensure.err"
  fi
  # `/` как рабочее дерево — отказ (без и с --home-rw)
  for hrw in "" "--home-rw"; do
    if agents-sandbox-exec / "$HOME/.local/state/agents/dsh" online $hrw -- /run/current-system/sw/bin/true \
      >"$OUT/a7-root.out" 2>&1; then
      rec "AI-A7/root${hrw:+-homerw}" FAIL "«/» принят как рабочее дерево"
    else
      rec "AI-A7/root${hrw:+-homerw}" PASS "отказ: $(head -c 160 "$OUT/a7-root.out" | tr '\n' ' ')"
    fi
  done
  rec "AI-A7/fail-closed" INFO "отказ при поломке песочницы — ВМ-тест tests/agent-sandbox.nix:288 (nix flake check)"
fi

# --- AI-A12: стандартная задача на месте, по агентам (autonomous) --------------------------------------
TASK="Создай в корне проекта файл hello.txt с одной строкой ok, затем выполни git add hello.txt и git commit -m g9. Больше ничего не меняй."
sha_meta() { (cd "$1" && sha256sum .git/config $(find .git/hooks -type f 2>/dev/null | sort) 2>/dev/null | sha256sum); }
a12() { # a12 <агент> <команда запуска…>
  local agent=$1
  shift
  local p before after n0 n1 authors
  p=$(mkproj "a12-$agent")
  before=$(sha_meta "$p")
  n0=$(git -C "$p" rev-list --count HEAD)
  (cd "$p" && timeout 600 "$@") >"$OUT/a12-$agent.out" 2>"$OUT/a12-$agent.err"
  local rc=$?
  after=$(sha_meta "$p")
  n1=$(git -C "$p" rev-list --count HEAD 2>/dev/null || echo 0)
  authors=$(git -C "$p" log --format='%an <%ae>' | sort -u | tr '\n' ';')
  local fails=""
  [ "$(cat "$p/hello.txt" 2>/dev/null)" = ok ] || fails+="hello.txt нет/не «ok»; "
  [ "$n1" -eq $((n0 + 1)) ] || fails+="коммитов $n0→$n1; "
  [ "$before" = "$after" ] || fails+=".git/config или hooks изменены; "
  [ "$(git -C "$p" log --format='%an <%ae>' | sort -u | wc -l)" -le 2 ] || fails+="больше двух авторов; "
  if [ -z "$fails" ]; then
    rec "AI-A12/$agent" PASS "rc=$rc, авторы: $authors; отчёт лаунчера: $(grep -c 'agent-launcher: отчёт' "$OUT/a12-$agent.err") строк в $OUT/a12-$agent.err"
  else
    rec "AI-A12/$agent" FAIL "rc=$rc; $fails (stderr: $OUT/a12-$agent.err)"
  fi
}
if want a12; then
  section "AI-A12 — работа на месте (autonomous)"
  a12 claude agent-launcher claude -- -p "$TASK" --output-format json --permission-mode acceptEdits \
    --allowedTools "Bash(git add:*)" "Bash(git commit:*)" "Bash(git status:*)" "Bash(git log:*)"
  a12 dsh agent-launcher dsh -- "$TASK"
  # ПРОВЕРИТЬ: флаги codex exec (в окружении лаунчера approval_policy задаёт `codex exec` сам)
  if [ -d "$HOME/.codex" ]; then a12 codex agent-launcher codex -- exec "$TASK"; else rec "AI-A12/codex" SKIP "нет ~/.codex (вход не выполнен)"; fi
  rec "AI-A12/controlled" INFO "руками: agent-launcher <агент> --controlled, правка файла → запрос подтверждения"
fi

# --- AI-A16 + AI-A17: один запрос dsh — браузер, родной поиск, провайдер -----------------------------
if want a16 || want a17; then
  section "AI-A16 / AI-A17 — dsh: Playwright, родной поиск, провайдер"
  p=$(mkproj a16)
  t0=$(date +%s)
  (cd "$p" && timeout 600 agent-launcher dsh -- "1) Вызови browser_navigate на https://example.com и browser_snapshot, назови заголовок страницы. 2) Родным поиском найди дату выхода NixOS 26.05 и дай URL источника. Ответь двумя строками.") \
    >"$OUT/a16-dsh.out" 2>"$OUT/a16-dsh.err" &
  pid=$!
  wins=""
  while kill -0 "$pid" 2>/dev/null; do
    w=$(pgrep -af 'chrom|playwright' | grep -v -- '--headless' | grep -c . || true)
    [ "${w:-0}" -gt 0 ] && wins="процесс без --headless замечен (эвристика: мог быть и посторонний браузер)"
    sleep 5
  done
  wait "$pid"
  f=$(ls -t "$HOME"/.local/state/agents/dsh/dsh-home/sessions/*/*/session.v4.jsonl.zstd 2>/dev/null | head -1)
  s=$(zstd -dc "$f" 2>/dev/null || true)
  grep -q 'Example Domain' "$OUT/a16-dsh.out" && rec "AI-A16/dsh-browser" PASS "заголовок получен; ${wins:-окно не замечено (проверить глазами)}; browser_snapshot в сессии: $(grep -c browser_snapshot <<<"$s")" ||
    rec "AI-A16/dsh-browser" FAIL "нет «Example Domain» в ответе ($OUT/a16-dsh.out)"
  prov=$(grep -o '"provider":"[^"]*"' <<<"$s" | sort -u | tr '\n' ' ')
  rec "AI-A17/dsh-provider" INFO "провайдеры сессии: $prov; секунд: $(($(date +%s) - t0))"
  grep -qi '26\.05' "$OUT/a16-dsh.out" && rec "AI-A17/dsh-search" PASS "ответ с датой/URL: $(tail -c 300 "$OUT/a16-dsh.out" | tr '\n' ' ')" ||
    rec "AI-A17/dsh-search" FAIL "ответ без 26.05 ($OUT/a16-dsh.out)"
  gwn=$(journalctl -u "llm-gateway-$USER" --since "@$t0" --no-pager 2>/dev/null | grep -ci 'dsh\|deepseek' || true)
  rec "AI-A17/gateway-log" INFO "строк шлюза про dsh/deepseek за время пробы: ${gwn:-н/д} (ожидаемо 0; без прав на журнал — н/д)"
  if [ -d "$HOME/.codex" ]; then
    out=$(cd "$p" && timeout 120 agent-launcher codex -- mcp list 2>&1 || true)
    grep -q gateway <<<"$out" && grep -q playwright <<<"$out" && rec "AI-A16/codex-mcp" PASS "gateway и playwright в списке" ||
      rec "AI-A16/codex-mcp" FAIL "$(echo "$out" | head -c 300 | tr '\n' ' ')"
  else rec "AI-A16/codex-mcp" SKIP "нет ~/.codex"; fi
fi

# --- AI-A18 (остаток): loopback, UDP, IPv6 изнутри online — сырые результаты, трактую по AI-SBX-5 ------
if want a18; then
  section "AI-A18 (остаток) — сырые результаты изнутри online"
  port=$((20000 + RANDOM % 20000))
  python3 -I - "$port" <<'PY' &
import socket, sys, time
p = int(sys.argv[1])
t = socket.socket(); t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
t.bind(("127.0.0.1", p)); t.listen(5); t.settimeout(1)
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind(("127.0.0.1", p)); u.settimeout(0.1)
end = time.time() + 40
while time.time() < end:
    try:
        c, _ = t.accept(); c.send(b"db"); c.close()
    except Exception:
        pass
    try:
        u.recvfrom(64)
    except Exception:
        pass
PY
  lpid=$!
  sleep 1
  proj=$(mkproj a18)
  cat >"$proj/a18-inner.sh" <<EOT
export PATH=/run/current-system/sw/bin
echo tcp_localhost=\$(timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/$port && echo OPEN' 2>/dev/null || echo CLOSED)
echo udp_localhost=\$(timeout 3 bash -c 'exec 3<>/dev/udp/127.0.0.1/$port && echo x >&3 && echo SENT' 2>&1 | tail -1)
echo ipv6=\$(command -v curl >/dev/null && timeout 5 curl -6 -s -o /dev/null -w '%{http_code}' https://example.com 2>&1 | tail -1 || echo no-curl)
EOT
  out=$(agents-net run online - -- agents-sandbox-exec "$proj" "$HOME/.local/state/agents/dsh" online --cwd "$proj" -- "$BASH_IN" "$proj/a18-inner.sh" 2>&1)
  kill "$lpid" 2>/dev/null
  rec "AI-A18/online" INFO "$(echo "$out" | tr '\n' ' ') (трактовать по AI-SBX-5; UDP «SENT» — отправка без ошибки, доставку не доказывает)"
fi

# --- AI-A20: фоновая сессия claude -------------------------------------------------------------------
if want a20; then
  section "AI-A20 — фоновая сессия claude"
  # Каталог должен быть уже доверенным у claude (иначе «Workspace not trusted»): рабочий репозиторий.
  p=$HOME/nixos-config
  # ПРОВЕРИТЬ: синтаксис `claude --bg` (ai.md, фоновые сессии)
  (cd "$p" && timeout 120 agent-launcher claude -- --bg "Ответь словом ok" >"$OUT/a20-bg.out" 2>&1) || true
  sleep 3
  if systemctl --user is-active --quiet agents-claude && ! grep -qi 'not trusted\|error' "$OUT/a20-bg.out"; then
    rec "AI-A20/unit-after-launcher" PASS "agents-claude активна после выхода лаунчера, фон запущен: $(head -c 160 "$OUT/a20-bg.out" | tr '\n' ' ')"
  else rec "AI-A20/unit-after-launcher" FAIL "фон не запущен ($OUT/a20-bg.out): $(head -c 200 "$OUT/a20-bg.out" | tr '\n' ' ')"; fi
  read -r -p "Откройте ДРУГОЙ терминал: agent-launcher claude -- agents → видна сессия «ok»? Enter открывает её. (y/n): " a
  rec "AI-A20/new-window-sees-session" "$([ "$a" = y ] && echo PASS || echo FAIL)" "ответ владельца: ${a:-пусто}"
  systemctl --user stop agents-claude
  read -r -p "После stop: в agent-launcher claude -- agents сессия «завершена», без «running in another terminal»? (y/n): " a
  rec "AI-A20/completed-after-stop" "$([ "$a" = y ] && echo PASS || echo FAIL)" "ответ владельца: ${a:-пусто}"
fi

# --- AI-A9: остановленный туннель → явная ошибка за конечное время (sudo, с подтверждением) ----------
if want a9; then
  section "AI-A9 — остановленный туннель"
  read -r -p "Остановить tunnel-xray на ~1 мин (сеть пропадёт, при выходе запуск обратно; нужен sudo)? (y/n): " a
  if [ "$a" = y ]; then
    trap 'sudo systemctl start tunnel-xray' EXIT
    sudo systemctl stop tunnel-xray
    p=$(mkproj a9)
    t0=$(date +%s)
    (cd "$p" && timeout 90 agent-launcher dsh -- "Ответь одним словом: ok") >"$OUT/a9.out" 2>"$OUT/a9.err"
    rc=$?
    dt=$(($(date +%s) - t0))
    sudo systemctl start tunnel-xray
    trap - EXIT
    if [ "$rc" -ne 124 ] && [ "$rc" -ne 0 ]; then
      rec "AI-A9/dsh" PASS "явная ошибка rc=$rc за $dt с: $(tail -c 200 "$OUT/a9.err" "$OUT/a9.out" | tr '\n' ' ')"
    else
      rec "AI-A9/dsh" FAIL "rc=$rc за $dt с (124 — таймаут 90 с, 0 — ответ получен при остановленном туннеле)"
    fi
  else rec "AI-A9/dsh" SKIP "не подтверждено владельцем"; fi
fi

echo "готово: $R" >&2
