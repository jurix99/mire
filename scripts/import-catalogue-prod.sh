#!/bin/sh
# Catalogue local (entreprises, offres, compétences, sources) fusionné dans la base de production, sans toucher
# aux comptes. Voir docs/deploiement-azure.md, « Importer seulement le catalogue ».
#
# Prérequis : docker compose local démarré ; image mire-worker déployée qui contient `import-catalogue` (code
# fusionné sur main et Deploy terminé) ; `az login` fait. Sans az installé, l'image officielle convient (même
# chemin de travail monté des deux côtés) :
#   AZ="docker run --rm -v $HOME/.azure:/root/.azure -v $HOME/mire-catalogue:$HOME/mire-catalogue \
#       mcr.microsoft.com/azure-cli az"
#
#   sh scripts/import-catalogue-prod.sh            # export, dépôt, import, ménage
#   ESSAI=1 sh scripts/import-catalogue-prod.sh    # compte ce qui serait fait, sans rien enregistrer
set -eu
cd "$(dirname "$0")/.."

RG=${RG:-rg-mire-prod}
ENV_NAME=${ENV_NAME:-cae-mire-prod}
JOB=mire-catalogue
WORK=${WORK:-$HOME/mire-catalogue}
AZ=${AZ:-az}
IMAGE=${IMAGE:-ghcr.io/jurix99/mire-worker:latest}
mkdir -p "$WORK"

echo "1/4 Export du catalogue local"
docker compose exec -T backend uv run --frozen --group worker python -m app.jobs export-catalogue /tmp/catalogue.jsonl.gz
docker compose cp backend:/tmp/catalogue.jsonl.gz "$WORK/catalogue.jsonl.gz"

echo "2/4 Dépôt temporaire (compte de stockage du state, conteneur privé « catalogue », lien lecture 1 h)"
SA=$($AZ storage account list -g rg-mire-tfstate --query "[0].name" -o tsv)
KEY=$($AZ storage account keys list -g rg-mire-tfstate -n "$SA" --query "[0].value" -o tsv)
$AZ storage container create -n catalogue --account-name "$SA" --account-key "$KEY" -o none
$AZ storage blob upload -c catalogue -n catalogue.jsonl.gz -f "$WORK/catalogue.jsonl.gz" --overwrite \
  --account-name "$SA" --account-key "$KEY" -o none
EXPIRY=$(date -u -d "+1 hour" +%Y-%m-%dT%H:%MZ)
URL=$($AZ storage blob generate-sas -c catalogue -n catalogue.jsonl.gz --permissions r --expiry "$EXPIRY" \
  --https-only --full-uri --account-name "$SA" --account-key "$KEY" -o tsv)

echo "3/4 Job ponctuel dans l'environnement (base et PAT GHCR lus dans Key Vault par l'identité runtime)"
KV=$($AZ keyvault list -g "$RG" --query "[0].name" -o tsv)
ID=$($AZ identity show -g "$RG" -n id-mire-runtime --query id -o tsv)
ENV_ID=$($AZ containerapp env show -g "$RG" -n "$ENV_NAME" --query id -o tsv)
LOCATION=$($AZ containerapp env show -g "$RG" -n "$ENV_NAME" --query location -o tsv)
ARGS='["python", "-m", "app.jobs", "import-catalogue"]'
[ -n "${ESSAI:-}" ] && ARGS='["python", "-m", "app.jobs", "import-catalogue", "--essai"]'
cat > "$WORK/job.yaml" <<EOF
location: $LOCATION
identity:
  type: UserAssigned
  userAssignedIdentities:
    $ID: {}
properties:
  environmentId: $ENV_ID
  workloadProfileName: Consumption
  configuration:
    triggerType: Manual
    replicaTimeout: 3600
    replicaRetryLimit: 0
    manualTriggerConfig:
      parallelism: 1
      replicaCompletionCount: 1
    secrets:
      - name: database-url
        keyVaultUrl: https://$KV.vault.azure.net/secrets/database-url
        identity: $ID
      - name: ghcr-pat
        keyVaultUrl: https://$KV.vault.azure.net/secrets/ghcr-pat
        identity: $ID
      - name: catalogue-url
        value: "$URL"
    registries:
      - server: ghcr.io
        username: jurix99
        passwordSecretRef: ghcr-pat
  template:
    containers:
      - name: import
        image: $IMAGE
        command: $ARGS
        resources:
          cpu: 1
          memory: 2Gi
        env:
          - name: DATABASE_URL
            secretRef: database-url
          - name: CATALOGUE_URL
            secretRef: catalogue-url
          - name: LOG_FORMAT
            value: json
EOF
cleanup() {
  echo "Ménage : job, fichier déposé, fichiers locaux"
  $AZ containerapp job delete -g "$RG" -n "$JOB" --yes -o none || true
  $AZ storage container delete -n catalogue --account-name "$SA" --account-key "$KEY" -o none || true
  rm -rf "$WORK"
}
trap cleanup EXIT
$AZ containerapp job create -g "$RG" -n "$JOB" --yaml "$WORK/job.yaml" -o none
EXECUTION=$($AZ containerapp job start -g "$RG" -n "$JOB" --query name -o tsv)

echo "4/4 Import en cours ($EXECUTION)…"
while :; do
  STATUS=$($AZ containerapp job execution show -g "$RG" -n "$JOB" --job-execution-name "$EXECUTION" \
    --query properties.status -o tsv)
  case "$STATUS" in Succeeded|Failed|Stopped|Degraded) break ;; esac
  sleep 20
done
echo "Résultat : $STATUS"
$AZ containerapp job logs show -g "$RG" -n "$JOB" --execution "$EXECUTION" --container import --tail 20 2>/dev/null \
  || echo "(journaux : Log Analytics, ContainerAppConsoleLogs_CL, ContainerJobName_s == \"$JOB\")"
[ "$STATUS" = Succeeded ]  # ménage fait à la sortie (trap), même en cas d'échec
