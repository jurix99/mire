# Plan de infra/main avec des fournisseurs simulés (aucun accès à Azure) : vérifie les expressions, les
# for_each, les conditions et quelques règles importantes. Lancé par la CI : terraform test (dans infra/main).

mock_provider "azurerm" {
  override_during = plan # valeurs simulées connues dès le plan
  mock_data "azurerm_resource_group" {
    defaults = {
      id       = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod"
      location = "francecentral"
    }
  }
  mock_data "azurerm_client_config" {
    defaults = {
      tenant_id = "00000000-0000-0000-0000-000000000000"
    }
  }
  mock_resource "azurerm_key_vault" {
    defaults = {
      id        = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.KeyVault/vaults/kv-mire-test"
      vault_uri = "https://kv-mire-test.vault.azure.net/"
    }
  }
  mock_resource "azurerm_container_app_environment" {
    defaults = {
      id             = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.App/managedEnvironments/cae-mire-prod"
      default_domain = "test.francecentral.azurecontainerapps.io"
    }
  }
  mock_resource "azurerm_container_app" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.App/containerApps/mire-api"
    }
  }
  mock_resource "azurerm_log_analytics_workspace" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.OperationalInsights/workspaces/log-mire-prod"
    }
  }
  mock_resource "azurerm_virtual_network" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.Network/virtualNetworks/vnet-mire-prod"
    }
  }
  mock_resource "azurerm_subnet" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.Network/virtualNetworks/vnet-mire-prod/subnets/snet"
    }
  }
  mock_resource "azurerm_private_dns_zone" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.Network/privateDnsZones/mire.private.postgres.database.azure.com"
    }
  }
  mock_resource "azurerm_postgresql_flexible_server" {
    defaults = {
      id   = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.DBforPostgreSQL/flexibleServers/psql-mire-prod"
      fqdn = "psql-mire-prod.mire.private.postgres.database.azure.com"
    }
  }
  mock_resource "azurerm_postgresql_flexible_server_database" {
    defaults = {
      id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.DBforPostgreSQL/flexibleServers/psql-mire-prod/databases/mire"
    }
  }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-mire-prod/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-mire-runtime"
      principal_id = "00000000-0000-0000-0000-000000000001"
    }
  }
}

mock_provider "random" {
  override_during = plan
}

variables {
  budget_alert_email = "alertes@example.invalid"
  api_image_tag      = "abc1234"
  worker_image_tag   = "abc1234"
  agent_image_tag    = "abc1234"
}

run "premier_apply_sans_applications" {
  command = plan

  assert {
    condition     = length(azurerm_container_app.api) == 0 && length(azurerm_container_app_job.worker) == 0
    error_message = "apply initial : aucune Container App tant que les secrets ne sont pas posés"
  }
  assert {
    condition     = azurerm_postgresql_flexible_server.main.public_network_access_enabled == false
    error_message = "PostgreSQL doit être en accès privé"
  }
}

run "applications" {
  command = plan

  variables {
    apps_enabled    = true
    billing_enabled = true
    pro_user_emails = "pro@example.invalid"
  }

  assert {
    condition     = azurerm_container_app.api[0].template[0].container[0].image == "ghcr.io/jurix99/mire-api:abc1234"
    error_message = "image de l'API : tag passé par la CI"
  }
  assert {
    condition     = azurerm_container_app.api[0].template[0].min_replicas == 0
    error_message = "l'API doit pouvoir passer à zéro"
  }
  assert {
    condition = alltrue([for s in azurerm_container_app.api[0].secret :
    startswith(s.key_vault_secret_id, "https://kv-mire-test.vault.azure.net/secrets/") && s.value == null])
    error_message = "secrets : uniquement des références Key Vault, sans valeur"
  }
  assert {
    condition     = length(setsubtract(toset(["BETA_EMAILS", "BETA_INVITE_CODE"]), toset([for e in azurerm_container_app.api[0].template[0].container[0].env : e.name]))) == 0
    error_message = "bêta privée : configuration transmise à l'API (création des comptes)"
  }
  assert {
    condition     = contains([for s in azurerm_container_app.api[0].secret : s.name], "stripe-webhook-secret")
    error_message = "billing_enabled : secrets Stripe attendus"
  }
  assert {
    condition     = azurerm_container_app_job.worker[0].event_trigger_config[0].scale[0].rules[0].custom_rule_type == "postgresql"
    error_message = "mire-worker : règle KEDA postgresql"
  }
  assert {
    condition     = azurerm_container_app_job.restore_check[0].template[0].container[0].command == tolist(["python", "-m", "app.jobs", "restore-check"]) && contains([for e in azurerm_container_app_job.restore_check[0].template[0].container[0].env : e.name], "RESTORE_HOST")
    error_message = "mire-restore-check : vérifie le serveur RESTAURÉ, jamais la base de production"
  }
  assert {
    condition     = azurerm_container_app_job.daily[0].schedule_trigger_config[0].cron_expression == "30 5 * * *"
    error_message = "mire-daily : cron par défaut"
  }
  assert {
    condition = contains([for e in azurerm_container_app.api[0].template[0].container[0].env : e.name if e.name == "PUBLIC_URL" && e.value == "https://mire-api.test.francecentral.azurecontainerapps.io"],
    "PUBLIC_URL")
    error_message = "PUBLIC_URL sans domaine personnalisé : URL azurecontainerapps.io"
  }
}

run "agent_desactive_par_defaut" {
  command = plan

  variables {
    apps_enabled = true
  }

  assert {
    condition     = length(azurerm_container_app_job.agent) == 0
    error_message = "agent : aucun job tant que agent_enabled est faux (secret anthropic-api-key à poser)"
  }
  assert {
    condition = (!contains([for s in azurerm_container_app_job.daily[0].secret : s.name], "smtp-password")
    && !contains([for e in azurerm_container_app_job.daily[0].template[0].container[0].env : e.name], "SMTP_HOST"))
    error_message = "récapitulatif : ni SMTP ni secret smtp-password tant que digest_enabled est faux"
  }
  assert {
    condition     = contains([for e in azurerm_container_app_job.daily[0].template[0].container[0].env : e.name], "PUBLIC_URL")
    error_message = "mire-daily : PUBLIC_URL (liens des récapitulatifs)"
  }
}

run "recapitulatif_par_email" {
  command = plan

  variables {
    apps_enabled   = true
    digest_enabled = true
    smtp_host      = "smtp.example.invalid"
    smtp_from      = "Mire <bonjour@example.invalid>"
    smtp_reply_to  = "equipe@example.invalid"
  }

  assert {
    condition     = contains([for e in azurerm_container_app_job.daily[0].template[0].container[0].env : e.value if e.name == "SMTP_REPLY_TO"], "equipe@example.invalid")
    error_message = "mire-daily : SMTP_REPLY_TO"
  }
  assert {
    condition     = contains([for s in azurerm_container_app_job.daily[0].secret : s.name], "smtp-password")
    error_message = "mire-daily : secret smtp-password (référence Key Vault)"
  }
  assert {
    condition     = contains([for e in azurerm_container_app_job.daily[0].template[0].container[0].env : e.secret_name if e.name == "SMTP_PASSWORD"], "smtp-password")
    error_message = "mire-daily : SMTP_PASSWORD lu dans le secret"
  }
  assert {
    condition     = contains([for e in azurerm_container_app_job.daily[0].template[0].container[0].env : e.value if e.name == "SMTP_HOST"], "smtp.example.invalid")
    error_message = "mire-daily : SMTP_HOST"
  }
  assert {
    condition     = contains([for e in azurerm_container_app.api[0].template[0].container[0].env : e.name], "SMTP_HOST")
    error_message = "API : SMTP_HOST (réglage « envoi activé » de la page Profil)"
  }
  assert {
    condition     = !contains([for s in azurerm_container_app.api[0].secret : s.name], "smtp-password")
    error_message = "API : n'envoie rien, pas besoin du mot de passe SMTP"
  }
}

run "agent_planifie" {
  command = plan

  variables {
    apps_enabled  = true
    agent_enabled = true
    agent_model   = "claude-sonnet-5-5"
  }

  assert {
    condition     = toset(keys(azurerm_container_app_job.agent)) == toset(["decouverte", "recherche", "offres", "rattrapage"])
    error_message = "agent : un job par type de passage planifié"
  }
  assert {
    condition     = azurerm_container_app_job.agent["decouverte"].template[0].container[0].image == "ghcr.io/jurix99/mire-agent:abc1234"
    error_message = "image de l'agent : tag passé par la CI"
  }
  assert {
    condition     = azurerm_container_app_job.agent["offres"].template[0].container[0].args == tolist(["offres"])
    error_message = "agent : le type de passage est l'argument du conteneur"
  }
  assert {
    condition     = toset([for s in azurerm_container_app_job.agent["decouverte"].secret : s.name]) == toset(["agent-token", "anthropic-api-key", "ghcr-pat"])
    error_message = "agent : ni la base ni Gemini, seulement le jeton de l'agent et la clé Anthropic"
  }
  assert {
    condition = contains([for e in azurerm_container_app_job.agent["decouverte"].template[0].container[0].env :
    e.name if e.name == "AGENT_MAX_BUDGET_USD" && e.value == "5"], "AGENT_MAX_BUDGET_USD")
    error_message = "agent : plafond de dépense par passage"
  }
  assert {
    condition     = azurerm_container_app_job.agent["decouverte"].replica_retry_limit == 0
    error_message = "agent : pas de nouvelle tentative (elle paierait le passage deux fois)"
  }
}

run "domaine_personnalise" {
  command = plan

  variables {
    apps_enabled  = true
    custom_domain = "mire.example.fr"
  }

  assert {
    condition     = azurerm_container_app_custom_domain.api[0].name == "mire.example.fr"
    error_message = "domaine personnalisé"
  }
  assert {
    condition     = output.public_url == "https://mire.example.fr"
    error_message = "PUBLIC_URL avec domaine personnalisé"
  }
}
