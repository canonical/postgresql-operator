# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

mock_provider "juju" {
  mock_resource "juju_offer" {
    defaults = {
      url = "admin/test.postgresql-database-offer"
    }
  }
}

variables {
  model_uuid = "11111111-2222-4333-8444-555555555555"
}

run "database_offer_exposes_postgresql" {
  command = plan

  assert {
    condition     = juju_offer.postgresql_database_offer.name == "postgresql-database-offer"
    error_message = "the database offer must have a stable name"
  }

  assert {
    condition     = juju_offer.postgresql_database_offer.model_uuid == var.model_uuid
    error_message = "the database offer must use the application's model UUID"
  }

  assert {
    condition     = juju_offer.postgresql_database_offer.application_name == juju_application.machine_postgresql.name
    error_message = "the database offer must expose the deployed application"
  }

  assert {
    condition     = juju_offer.postgresql_database_offer.endpoints == toset([output.provides.database])
    error_message = "the database offer must expose only the database endpoint"
  }
}

run "database_offer_follows_custom_application_name" {
  command = plan

  variables {
    app_name = "pg-custom"
  }

  assert {
    condition     = juju_offer.postgresql_database_offer.application_name == "pg-custom"
    error_message = "the database offer must follow the app_name input"
  }
}

run "offers_output_contains_database_url" {
  command = apply

  assert {
    condition     = output.offers == { database = "admin/test.postgresql-database-offer" }
    error_message = "offers.database must contain the database offer URL"
  }
}
