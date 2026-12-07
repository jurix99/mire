# Container Apps (profil Consumption uniquement, environnement « workload profiles » intégré au VNet) :
# - mire-api      API + front, mise à zéro quand personne ne s'en sert ;
# - mire-migrate  job manuel : alembic upgrade head, lancé par la CI avant chaque mise à jour de l'API ;
# - mire-daily    job planifié (cron, UTC) : collecte, embeddings, présélection, évaluation ;
# - mire-worker   job déclenché par KEDA (scaler postgresql) quand des tâches sont en file ;
# - mire-agent-*  jobs planifiés de l'agent de recherche (si agent_enabled) : Claude Code, plafond de dépense ;
# - mire-restore-check  job manuel : vérifie la base restaurée par le test de restauration mensuel
#                 (.github/workflows/restore-test.yml), en lecture seule.
# Images sur GHCR (privées) : tirées avec un PAT read:packages lu dans Key Vault (secret ghcr-pat).

resource "azurerm_container_app_environment" "main" {
  name                           = "cae-mire-prod"
  resource_group_name            = local.rg
  location                       = local.location
  log_analytics_workspace_id     = azurerm_log_analytics_workspace.main.id
  logs_destination               = "log-analytics"
  infrastructure_subnet_id       = azurerm_subnet.aca.id
  internal_load_balancer_enabled = false # ingress externe
  tags                           = local.tags

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }

  lifecycle {
    ignore_changes = [infrastructure_resource_group_name] # groupe d'infrastructure nommé par Azure
  }
}

locals {
  api_image    = "ghcr.io/${var.ghcr_owner}/mire-api:${var.api_image_tag}"
  worker_image = "ghcr.io/${var.ghcr_owner}/mire-worker:${var.worker_image_tag}"
  agent_image  = "ghcr.io/${var.ghcr_owner}/mire-agent:${var.agent_image_tag}"
  public_url   = var.custom_domain != "" ? "https://${var.custom_domain}" : "https://mire-api.${azurerm_container_app_environment.main.default_domain}"

  # Configuration commune (non secrète) de l'API et des jobs
  common_env = {
    RUN_BACKGROUND_THREADS = "false"
    LOG_FORMAT             = "json"
    GEMINI_MODEL           = var.gemini_model
    GEMINI_FALLBACK_MODEL  = var.gemini_fallback_model
    GEMINI_EVAL_MODEL      = var.gemini_eval_model
    BILLING_ENABLED        = tostring(var.billing_enabled)
    TRIAL_DAYS             = tostring(var.trial_days)
    MATCH_TOP_K            = tostring(var.match_top_k)
  }
  # Récapitulatif par e-mail (digest.py) : envoyé par mire-daily ; l'API ne lit que SMTP_HOST (réglage affiché)
  digest_env = var.digest_enabled ? merge({
    SMTP_HOST = var.smtp_host
    SMTP_PORT = tostring(var.smtp_port)
    SMTP_USER = var.smtp_user
    SMTP_FROM = var.smtp_from
  }, var.smtp_reply_to != "" ? { SMTP_REPLY_TO = var.smtp_reply_to } : {}) : {}
  # Adresses (variables sensibles) : blocs env statiques, un for_each ne peut pas porter de valeur sensible
  api_env = merge(local.common_env, local.digest_env, local.api_pool_env, {
    PUBLIC_URL           = local.public_url
    DEV_LOGIN_BYPASS     = "false"
    SEED_DEMO            = "false"
    COLLECT_TIME         = "06:30" # affiché dans l'interface ; la planification réelle est var.daily_cron
    STRIPE_PRICE_MONTHLY = var.stripe_price_monthly
    STRIPE_PRICE_PASS_3M = var.stripe_price_pass_3m
  })
  # Connexions PostgreSQL (B1ms : 50, dont une partie réservée) : API max_replicas x 8 + (worker_max_executions
  # + daily) x 3 doit rester sous ~35. Au-delà : serveur B2s (ou plus) avant d'augmenter les répliques.
  api_pool_env = { DB_POOL_SIZE = "4", DB_MAX_OVERFLOW = "4" }
  job_pool_env = { DB_POOL_SIZE = "2", DB_MAX_OVERFLOW = "1" }
  worker_env   = merge(local.common_env, local.job_pool_env)
  # Job quotidien : PUBLIC_URL pour les liens des récapitulatifs ; lecture des ATS en parallèle
  daily_env = merge(local.common_env, local.digest_env, local.job_pool_env, {
    PUBLIC_URL          = local.public_url
    COLLECT_CONCURRENCY = tostring(var.collect_concurrency)
  })

  # Variable d'environnement -> secret (référence Key Vault)
  api_secret_env = merge({
    SESSION_SECRET         = "session-secret"
    LINKEDIN_CLIENT_ID     = "linkedin-client-id"
    LINKEDIN_CLIENT_SECRET = "linkedin-client-secret"
    GEMINI_API_KEY         = "gemini-api-key"
    AGENT_TOKEN            = "agent-token"
    DATABASE_URL           = "database-url"
    }, var.billing_enabled ? {
    STRIPE_SECRET_KEY     = "stripe-secret-key"
    STRIPE_WEBHOOK_SECRET = "stripe-webhook-secret"
  } : {})
  job_secret_env = {
    DATABASE_URL   = "database-url"
    GEMINI_API_KEY = "gemini-api-key"
  }
  daily_secret_env = merge(local.job_secret_env, { HEALTHCHECK_DAILY_URL = "healthcheck-daily-url" },
  var.digest_enabled ? { SMTP_PASSWORD = "smtp-password" } : {})
  # Agent : aucun accès à la base ni à Gemini, seulement l'API de l'agent (jeton) et l'API Anthropic
  agent_secret_env = {
    MIRE_AGENT_TOKEN  = "agent-token"
    ANTHROPIC_API_KEY = "anthropic-api-key"
  }
}

# --- API ------------------------------------------------------------------------------------------

resource "azurerm_container_app" "api" {
  count                        = var.apps_enabled ? 1 : 0
  name                         = "mire-api"
  resource_group_name          = local.rg
  container_app_environment_id = azurerm_container_app_environment.main.id
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(concat(values(local.api_secret_env), ["ghcr-pat"]))
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  ingress {
    external_enabled           = true
    target_port                = 8000
    transport                  = "auto"
    allow_insecure_connections = false # HTTPS seulement (HTTP redirigé)

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.api_min_replicas # 0 : mise à zéro (quota gratuit) ; 1 : pas de démarrage à froid
    max_replicas = var.api_max_replicas

    http_scale_rule {
      name                = "http"
      concurrent_requests = "30"
    }

    container {
      name   = "api"
      image  = local.api_image
      cpu    = 0.5
      memory = "1Gi"

      dynamic "env" {
        for_each = local.api_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.api_secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }

      env {
        name  = "PRO_USER_EMAILS"
        value = var.pro_user_emails
      }
      env {
        name  = "BETA_EMAILS" # bêta privée (users.py) : vide avec BETA_INVITE_CODE = inscription ouverte
        value = var.beta_emails
      }
      env {
        name  = "BETA_INVITE_CODE"
        value = var.beta_invite_code
      }
      env {
        name  = "ADMIN_EMAILS"
        value = var.admin_emails
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/healthz"
      }
      readiness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/readyz"
      }
    }
  }

  # Dépendances explicites : les références Key Vault ne passent que par l'URI du coffre, et `-target` (CI)
  # doit aussi créer PostgreSQL et les secrets générés
  depends_on = [
    azurerm_role_assignment.runtime_key_vault,
    azurerm_key_vault_secret.database_url,
    azurerm_key_vault_secret.keda_postgres,
  ]
}

# Domaine personnalisé : enregistrements DNS (CNAME + TXT asuid) à créer AVANT de renseigner custom_domain.
# Le certificat managé (gratuit) est créé et lié une fois par `az containerapp hostname bind` (voir
# docs/deploiement-azure.md) : azurerm ne gère pas les certificats managés, d'où ignore_changes sur la liaison.
resource "azurerm_container_app_custom_domain" "api" {
  count            = var.apps_enabled && var.custom_domain != "" ? 1 : 0
  name             = var.custom_domain
  container_app_id = azurerm_container_app.api[0].id

  lifecycle {
    ignore_changes = [certificate_binding_type, container_app_environment_certificate_id]
  }
}

# --- Jobs -----------------------------------------------------------------------------------------

resource "azurerm_container_app_job" "migrate" {
  count                        = var.apps_enabled ? 1 : 0
  name                         = "mire-migrate"
  resource_group_name          = local.rg
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 900
  replica_retry_limit          = 0
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(["database-url", "ghcr-pat"])
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  template {
    container {
      name    = "migrate"
      image   = local.api_image # même image que l'API : mêmes migrations que le code déployé
      command = ["python", "-m", "app.jobs", "migrate"]
      cpu     = 0.5
      memory  = "1Gi"

      env {
        name        = "DATABASE_URL"
        secret_name = "database-url"
      }
      env {
        name  = "LOG_FORMAT"
        value = "json"
      }
    }
  }

  # Dépendances explicites : les références Key Vault ne passent que par l'URI du coffre, et `-target` (CI)
  # doit aussi créer PostgreSQL et les secrets générés
  depends_on = [
    azurerm_role_assignment.runtime_key_vault,
    azurerm_key_vault_secret.database_url,
    azurerm_key_vault_secret.keda_postgres,
  ]
}

resource "azurerm_container_app_job" "daily" {
  count                        = var.apps_enabled ? 1 : 0
  name                         = "mire-daily"
  resource_group_name          = local.rg
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 3600
  replica_retry_limit          = 1
  tags                         = local.tags

  schedule_trigger_config {
    cron_expression          = var.daily_cron # UTC : voir la description de la variable
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(concat(values(local.daily_secret_env), ["ghcr-pat"]))
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  template {
    container {
      name    = "daily"
      image   = local.worker_image
      command = ["python", "-m", "app.jobs", "daily"]
      cpu     = 1
      memory  = "2Gi"

      dynamic "env" {
        for_each = local.daily_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.daily_secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      env {
        name  = "PRO_USER_EMAILS"
        value = var.pro_user_emails
      }
      env {
        name  = "ADMIN_EMAILS"
        value = var.admin_emails
      }
    }
  }

  # Dépendances explicites : les références Key Vault ne passent que par l'URI du coffre, et `-target` (CI)
  # doit aussi créer PostgreSQL et les secrets générés
  depends_on = [
    azurerm_role_assignment.runtime_key_vault,
    azurerm_key_vault_secret.database_url,
    azurerm_key_vault_secret.keda_postgres,
  ]
}

resource "azurerm_container_app_job" "worker" {
  count                        = var.apps_enabled ? 1 : 0
  name                         = "mire-worker"
  resource_group_name          = local.rg
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 1200 # > --max-seconds 900 : le worker finit sa tâche en cours
  replica_retry_limit          = 0    # les tâches en échec sont réessayées par la file elle-même
  tags                         = local.tags

  # KEDA (scaler postgresql) : une exécution par tâche due, var.worker_max_executions au plus en parallèle
  # (SELECT … FOR UPDATE SKIP LOCKED : jamais la même tâche deux fois). Les tâches sont par utilisateur
  # (match_user, assess_user) : plus d'utilisateurs = plus d'exécutions en parallèle, pas un job plus long.
  event_trigger_config {
    parallelism              = 1
    replica_completion_count = 1

    scale {
      min_executions              = 0
      max_executions              = var.worker_max_executions
      polling_interval_in_seconds = 30

      rules {
        name             = "tasks-queue"
        custom_rule_type = "postgresql"
        metadata = {
          query            = "SELECT count(*) FROM tasks WHERE status = 'queued' AND run_after <= now()"
          targetQueryValue = "1"
        }
        authentication {
          secret_name       = "keda-postgres-connection"
          trigger_parameter = "connection"
        }
      }
    }
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(concat(values(local.job_secret_env), ["ghcr-pat", "keda-postgres-connection"]))
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  template {
    container {
      name    = "worker"
      image   = local.worker_image
      command = ["python", "-m", "app.jobs", "worker", "--max-seconds", "900"]
      cpu     = 1
      memory  = "2Gi"

      dynamic "env" {
        for_each = local.worker_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.job_secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      env {
        name  = "PRO_USER_EMAILS"
        value = var.pro_user_emails
      }
      env {
        name  = "ADMIN_EMAILS"
        value = var.admin_emails
      }
    }
  }

  # Dépendances explicites : les références Key Vault ne passent que par l'URI du coffre, et `-target` (CI)
  # doit aussi créer PostgreSQL et les secrets générés
  depends_on = [
    azurerm_role_assignment.runtime_key_vault,
    azurerm_key_vault_secret.database_url,
    azurerm_key_vault_secret.keda_postgres,
  ]
}

# --- Agent de recherche ---------------------------------------------------------------------------
# Un job planifié par type de passage (var.agent_schedules). Il ne touche pas la base : il passe par l'API de
# l'agent (URL publique + jeton agent-token), exactement comme depuis un poste (agent/run_agent.py).

resource "azurerm_container_app_job" "agent" {
  for_each                     = var.apps_enabled && var.agent_enabled ? var.agent_schedules : {}
  name                         = "mire-agent-${each.key}"
  resource_group_name          = local.rg
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 10800 # un passage approfondi peut durer plus d'une heure
  replica_retry_limit          = 0     # une nouvelle tentative paierait le passage une deuxième fois
  tags                         = local.tags

  schedule_trigger_config {
    cron_expression          = each.value
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(concat(values(local.agent_secret_env), ["ghcr-pat"]))
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  template {
    container {
      name   = "agent"
      image  = local.agent_image
      args   = [each.key]
      cpu    = 1
      memory = "2Gi"

      env {
        name  = "MIRE_URL"
        value = local.public_url
      }
      env {
        name  = "AGENT_MODEL"
        value = var.agent_model
      }
      env {
        name  = "AGENT_MAX_BUDGET_USD"
        value = tostring(var.agent_max_budget_usd)
      }
      env {
        name  = "AGENT_TOTAL_BUDGET_USD"
        value = tostring(var.agent_total_budget_usd)
      }
      dynamic "env" {
        for_each = local.agent_secret_env
        content {
          name        = env.key
          secret_name = env.value
        }
      }
    }
  }

  depends_on = [azurerm_role_assignment.runtime_key_vault]
}

# --- Test de restauration de la sauvegarde PostgreSQL ------------------------------------------------
# Le workflow restore-test.yml restaure la base (PITR) vers un serveur temporaire au nom FIXE
# (local.pg_restore_test_name, dans le même sous-réseau privé), lance ce job, puis supprime le serveur. Le job
# tourne dans le VNet (la base n'a pas d'accès public) et vérifie la base restaurée en lecture seule
# (backend/app/restore_check.py). Sans serveur restauré, il échoue sans rien toucher.

locals {
  pg_restore_test_name = "psql-mire-restore-${local.suffix}"
}

resource "azurerm_container_app_job" "restore_check" {
  count                        = var.apps_enabled ? 1 : 0
  name                         = "mire-restore-check"
  resource_group_name          = local.rg
  location                     = local.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  workload_profile_name        = "Consumption"
  replica_timeout_in_seconds   = 600
  replica_retry_limit          = 0
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.runtime.id]
  }

  registry {
    server               = "ghcr.io"
    username             = var.ghcr_owner
    password_secret_name = "ghcr-pat"
  }

  dynamic "secret" {
    for_each = toset(["database-url", "ghcr-pat"])
    content {
      name                = secret.value
      key_vault_secret_id = local.secret_id[secret.value]
      identity            = azurerm_user_assigned_identity.runtime.id
    }
  }

  template {
    container {
      name    = "restore-check"
      image   = local.api_image # migrations du code déployé : révision attendue du schéma
      command = ["python", "-m", "app.jobs", "restore-check"]
      cpu     = 0.25
      memory  = "0.5Gi"

      env {
        name        = "DATABASE_URL" # identifiants de la base d'origine, copiés par la restauration
        secret_name = "database-url"
      }
      env {
        name  = "RESTORE_HOST"
        value = "${local.pg_restore_test_name}.postgres.database.azure.com"
      }
      env {
        name  = "LOG_FORMAT"
        value = "json"
      }
    }
  }

  depends_on = [azurerm_role_assignment.runtime_key_vault, azurerm_key_vault_secret.database_url]
}
