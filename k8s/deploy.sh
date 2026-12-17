#!/usr/bin/env bash
# Build, import and deploy everything into the local k3d cluster.
#   ./k8s/deploy.sh            build 3 images, create the cluster if needed, deploy, restart
# Run it again after every code change.
set -euo pipefail
cd "$(dirname "$0")/.."                       # repo root = docker build context

CLUSTER=${CLUSTER:-hw2-restaurant}
NAMESPACE=restaurant
KUBECTL=(kubectl --context "k3d-$CLUSTER")
IMAGES=(
  "localhost/restaurant-mcp-server:1.0  mcp_server/Dockerfile"
  "localhost/restaurant-agent:1.0       agent/Dockerfile"
  "localhost/restaurant-web:1.0         web/Dockerfile"
)

# 1. cluster
if ! k3d cluster get "$CLUSTER" >/dev/null 2>&1; then
  echo "==> create k3d cluster $CLUSTER"
  k3d cluster create --config k8s/cluster.yaml
fi
k3d cluster start "$CLUSTER" >/dev/null

# 2. images (no registry: build locally, copy into the nodes)
names=()
for entry in "${IMAGES[@]}"; do
  read -r image dockerfile <<<"$entry"
  echo "==> build $image"
  docker build -q -f "$dockerfile" -t "$image" .
  names+=("$image")
done
echo "==> import into k3d"
k3d image import "${names[@]}" -c "$CLUSTER"

# 3. namespace + Secret from the local .env (the key never goes into git or a manifest)
"${KUBECTL[@]}" apply -f k8s/namespace.yaml
if [[ -f .env ]]; then
  echo "==> secret llm-api-key from .env"
  "${KUBECTL[@]}" -n "$NAMESPACE" create secret generic llm-api-key --from-env-file=.env \
    --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f -
elif ! "${KUBECTL[@]}" -n "$NAMESPACE" get secret llm-api-key >/dev/null 2>&1; then
  echo "!! .env not found and secret llm-api-key missing - the CronJob will not start. See k8s/secret.example.yaml" >&2
fi

# 4. deploy + restart (the tag stays 1.0, so apply alone would keep the old pods)
"${KUBECTL[@]}" apply -k k8s/
"${KUBECTL[@]}" -n "$NAMESPACE" rollout restart deploy/mcp deploy/web
"${KUBECTL[@]}" -n "$NAMESPACE" rollout status deploy/mcp --timeout=180s
"${KUBECTL[@]}" -n "$NAMESPACE" rollout status deploy/web --timeout=180s

cat <<EOF

==> hotovo
  web (šéfkuchař):     http://restaurant.localhost:8088
  ruční týdenní běh:   kubectl -n $NAMESPACE create job --from=cronjob/weekly-order manual-\$(date +%s)
  logy běhu:           kubectl -n $NAMESPACE logs -f job/<jméno jobu>
  testovací scénáře:   ./k8s/scenario.sh 1|2|3|3b|4
EOF
