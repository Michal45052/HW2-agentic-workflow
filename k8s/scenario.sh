#!/usr/bin/env bash
# The 4 test scenarios inside the k3d cluster (same as scenarios/run_scenario.py locally).
#   ./k8s/scenario.sh 1    běžný týden
#   ./k8s/scenario.sh 2    vyprodaná smetana -> náhrada bez nového alergenu
#   ./k8s/scenario.sh 3    katalog dodavatelů 2x selže -> agent reaguje
#   ./k8s/scenario.sh 3b   MCP server dole -> Job selže a Kubernetes ho zopakuje
#   ./k8s/scenario.sh 4    objednávka už odeslaná -> pravidlo zastaví nový běh
#   ./k8s/scenario.sh restart   smaže pod MCP serveru a ukáže, že data zůstala
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: do not rewrite /app/... into C:/Program Files/Git/app/...
CLUSTER=${CLUSTER:-hw2-restaurant}
K=(kubectl --context "k3d-$CLUSTER" -n restaurant)

seed() { "${K[@]}" exec deploy/mcp -- /app/.venv/bin/python -m mcp_server.seed --scenario "$1"; }
run_job() {
  local name="scenario-$1-$(date +%s)"
  "${K[@]}" create job --from=cronjob/weekly-order "$name"
  "${K[@]}" wait --for=condition=ready pod -l job-name="$name" --timeout=120s || true
  "${K[@]}" logs -f "job/$name" || true
  "${K[@]}" get job "$name"
}
health() { "${K[@]}" exec deploy/web -- /app/.venv/bin/python -c \
  "import urllib.request;print(urllib.request.urlopen('http://mcp:8050/healthz').read().decode())"; }

case "${1:-}" in
  1)  seed base;       run_job 1 ;;
  2)  seed cream-out;  run_job 2 ;;
  3)  seed catalog-down; run_job 3 ;;
  3b) seed base
      "${K[@]}" scale deploy/mcp --replicas=0
      echo "==> MCP server zastaven; Job selže (exit 1) a Kubernetes ho zkusí znovu (backoffLimit: 2)"
      name="scenario-3b-$(date +%s)"
      "${K[@]}" create job --from=cronjob/weekly-order "$name"
      "${K[@]}" wait --for=jsonpath='{.status.failed}'=1 "job/$name" --timeout=180s
      "${K[@]}" logs "job/$name" || true
      echo "==> 1. pokus selhal (exit 1). MCP server zpět - Kubernetes Job zopakuje (backoff)"
      "${K[@]}" scale deploy/mcp --replicas=1
      "${K[@]}" rollout status deploy/mcp --timeout=120s
      "${K[@]}" wait --for=condition=complete "job/$name" --timeout=600s
      "${K[@]}" get pods -l job-name="$name"
      ok_pod=$("${K[@]}" get pods -l job-name="$name" --field-selector=status.phase=Succeeded -o name | head -1)
      "${K[@]}" logs "$ok_pod" | tail -5 ;;
  4)  echo "==> předpoklad: návrh z kroku 1 schválil šéfkuchař ve webu (http://restaurant.localhost:8088)"
      run_job 4 ;;
  restart)
      health
      "${K[@]}" delete pod -l app=mcp
      "${K[@]}" rollout status deploy/mcp --timeout=120s
      health ;;
  *)  echo "usage: $0 1|2|3|3b|4|restart" >&2; exit 2 ;;
esac
