#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )) || { (( $# == 1 )) && [[ ! $1 =~ ^[0-9a-f]{40}$ ]]; }; then
  printf 'Использование: bash deploy/deploy.sh [полный SHA коммита]\n' >&2
  exit 2
fi
cd "$(dirname "$0")/.."
if (( $# == 0 )); then
  git fetch -q origin main
fi
revision=$(git rev-parse --verify "${1:-origin/main}^{commit}")
for path in Dockerfile deploy/compose.yml deploy/entrypoint.sh; do
  git cat-file -e "$revision:$path" || exit 2
done

kit=${BRON_DEPLOY_KIT:-../../kit}
route_helper="$kit/tools/deploy/caddy_route.sh"
[[ -r $route_helper ]] || { echo 'Укажите каталог kit в BRON_DEPLOY_KIT' >&2; exit 2; }
base=/home/deploy/hack/bron
host=pavel-production-vps
url=https://bron.hack.logachev.net/health
ssh_vps=(ssh -o BatchMode=yes "$host")

# Передаем только коммит и внешний помощник маршрутизации, без локального .env.
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
cp "$route_helper" "$staging/route.sh"
git archive --format=tar.gz "$revision" > "$staging/source.tgz"
bundle=$(tar -C "$staging" -cf - route.sh source.tgz | "${ssh_vps[@]}" "
  set -eu; umask 077; test -s '$base/.env'; mkdir -p '$base/ops';
  file=\$(mktemp '$base/ops/upload.XXXXXXXX');
  if cat > \"\$file\"; then printf '%s\\n' \"\${file##*/}\"; else rm -f \"\$file\"; exit 1; fi
")
[[ $bundle =~ ^upload\.[a-zA-Z0-9]{8}$ ]] || exit 3

"${ssh_vps[@]}" "bash -s -- $revision $bundle" <<'REMOTE'
set -euo pipefail
umask 077
revision=$1
base=/home/deploy/hack/bron
bundle="$base/ops/$2"
release="$base/releases/$revision"

exec 9> "$base/ops/deploy.lock"
flock -w 120 9
scratch=$(mktemp -d "$base/ops/work.XXXXXXXX")
trap 'rm -rf "$scratch"; rm -f "$bundle"' EXIT
tar -xf "$bundle" -C "$scratch"
if [[ ! -d $release ]]; then
  mkdir -p "$base/releases" "$scratch/release"
  tar -xzf "$scratch/source.tgz" -C "$scratch/release"
  mv "$scratch/release" "$release"
fi

[[ $(stat -c '%a %u' "$base/.env") == '600 1000' ]] || { echo 'Ожидался .env с режимом 600 и UID 1000' >&2; exit 3; }
install -d -m 700 "$base/data"
[[ $(stat -c %u "$base/data") == 1000 ]] || { echo 'Каталог data должен принадлежать UID 1000' >&2; exit 3; }

export BRON_REVISION="$revision" BRON_BUILD_CONTEXT="$release"
compose=(docker compose -p hack-bron --project-directory "$base" --env-file /dev/null -f "$release/deploy/compose.yml")
"${compose[@]}" config --quiet
if ! "${compose[@]}" up -d --build --wait --wait-timeout 90 bron > "$base/ops/compose-last.log" 2>&1; then
  echo "Сборка или запуск не удались: $base/ops/compose-last.log" >&2
  exit 4
fi
container=$("${compose[@]}" ps -q bron)
[[ $(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}} {{.State.Health.Status}}' "$container") == "$revision healthy" ]]
docker run --rm --network logachev-site_default curlimages/curl:8.11.1 -fsS -m 10 http://bron:8000/health
printf '\n'

sh "$scratch/route.sh" add bron bron.hack.logachev.net bron:8000 "$base/ops"
# При повторной выкладке kit оставляет существующий маршрут: убеждаемся, что он нужный.
awk '
  $0 == "# BEGIN hack-bron" { ++begin; active=1 }
  /^bron[.]hack[.]logachev[.]net[[:space:]]+[{]/ { ++domains; inside += active }
  active && $1 == "reverse_proxy" { ++proxies; good += ($2 == "bron:8000") }
  $0 == "# END hack-bron" { ++end; active=0 }
  END { exit !(begin == 1 && end == 1 && domains == 1 && inside == 1 && proxies == 1 && good == 1) }
' /home/deploy/logachev-site/caddy/Caddyfile
printf '%s\n' "$revision" > "$scratch/REVISION"
mv "$scratch/REVISION" "$base/REVISION"
printf 'SHA: %s\n' "$revision"
REMOTE

for (( attempt=1; attempt<=12; attempt++ )); do
  if result=$(curl -fsS --max-time 12 --write-out '\nHTTP %{http_code}' "$url") && [[ $result == *$'\nHTTP 200' ]]; then
    printf '%s\n%s\n' "$url" "$result"
    exit 0
  fi
  sleep 3
done
echo "TLS или /health не прошли проверку: $url" >&2
exit 5
