# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

resource "juju_offer" "postgresql_database_offer" {
  model_uuid = local.model_uuid
  name       = "postgresql-database-offer"

  application_name = juju_application.machine_postgresql.name
  endpoints        = ["database"]
}
