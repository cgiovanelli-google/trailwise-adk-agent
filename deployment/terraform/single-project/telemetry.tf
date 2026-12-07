locals {
  enable_scrubbed_analytics = var.telemetry_content_tier == "scrubbed_gcs_bq" ? 1 : 0
}

# BigQuery dataset for TrailWise telemetry with 30-day automatic partition expiration.
resource "google_bigquery_dataset" "trailwise_telemetry" {
  project                         = var.project_id
  dataset_id                      = "trailwise_telemetry_${var.environment}"
  friendly_name                   = "TrailWise Telemetry (${var.environment})"
  location                        = var.region
  description                     = "Partitioned telemetry dataset for TrailWise agent analytics and optional scrubbed transcripts."
  default_partition_expiration_ms = 2592000000 # Expire aged partitions after 30 days, keeping tables intact

  depends_on = [google_project_service.services]
}

# Persistent partitioned table aligned with BigQueryAgentAnalyticsPlugin default table ID.
# Omit expiration_time so the table remains indefinitely while daily partitions expire after 30 days.
resource "google_bigquery_table" "trailwise_agent_events" {
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.trailwise_telemetry.dataset_id
  table_id            = "agent_events"
  description         = "Ingestion-time daily partitioned TrailWise agent telemetry events with 30-day partition expiration."
  deletion_protection = false

  # Ingestion-time (_PARTITIONTIME) daily partitioning works schema-free without
  # conflicting with BigQueryAgentAnalyticsPlugin managed table columns.
  time_partitioning {
    type          = "DAY"
    expiration_ms = 2592000000 # Drop individual daily partitions older than 30 days
  }

  depends_on = [google_bigquery_dataset.trailwise_telemetry]
}

# Route GenAI inference operation metadata logs from Cloud Logging to BigQuery.
resource "google_logging_project_sink" "trailwise_genai_logs_to_bq" {
  name                   = "${var.project_name}-${var.environment}-genai-logs"
  project                = var.project_id
  destination            = "bigquery.googleapis.com/projects/${var.project_id}/datasets/${google_bigquery_dataset.trailwise_telemetry.dataset_id}"
  filter                 = "labels.\"event.name\"=\"gen_ai.client.inference.operation.details\" OR jsonPayload.logger_name=~\"^app\\\\.\""
  unique_writer_identity = true

  bigquery_options {
    use_partitioned_tables = true
  }

  depends_on = [google_bigquery_dataset.trailwise_telemetry]
}

resource "google_bigquery_dataset_iam_member" "trailwise_logs_bq_writer" {
  project    = var.project_id
  dataset_id = google_bigquery_dataset.trailwise_telemetry.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_logging_project_sink.trailwise_genai_logs_to_bq.writer_identity
}

# ==============================================================================
# Optional Scrubbed Analytics Tier (enabled only when telemetry_content_tier = "scrubbed_gcs_bq")
# ==============================================================================

resource "google_bigquery_connection" "genai_telemetry_connection" {
  count         = local.enable_scrubbed_analytics
  project       = var.project_id
  location      = var.region
  connection_id = "${var.project_name}-${var.environment}-telemetry"
  friendly_name = "TrailWise Telemetry GCS Connection (${var.environment})"

  cloud_resource {}

  depends_on = [google_project_service.services]
}

resource "time_sleep" "wait_for_bq_connection_sa" {
  count           = local.enable_scrubbed_analytics
  create_duration = "10s"

  depends_on = [google_bigquery_connection.genai_telemetry_connection]
}

resource "google_storage_bucket_iam_member" "telemetry_connection_access" {
  count  = local.enable_scrubbed_analytics
  bucket = google_storage_bucket.trailwise_artifacts.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_bigquery_connection.genai_telemetry_connection[0].cloud_resource[0].service_account_id}"

  depends_on = [time_sleep.wait_for_bq_connection_sa]
}

resource "google_bigquery_table" "completions_external_table" {
  count               = local.enable_scrubbed_analytics
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.trailwise_telemetry.dataset_id
  table_id            = "completions"
  description         = "External table over PII-scrubbed JSONL completions stored under completions/ with 30-day GCS lifecycle deletion."
  deletion_protection = false

  external_data_configuration {
    autodetect            = false
    source_format         = "NEWLINE_DELIMITED_JSON"
    source_uris           = ["gs://${google_storage_bucket.trailwise_artifacts.name}/completions/*"]
    connection_id         = google_bigquery_connection.genai_telemetry_connection[0].name
    ignore_unknown_values = true
    max_bad_records       = 1000
  }

  schema = jsonencode([
    {
      name = "parts"
      type = "RECORD"
      mode = "REPEATED"
      fields = [
        { name = "type", type = "STRING", mode = "NULLABLE" },
        { name = "content", type = "STRING", mode = "NULLABLE" },
        { name = "mime_type", type = "STRING", mode = "NULLABLE" },
        { name = "uri", type = "STRING", mode = "NULLABLE" },
        { name = "data", type = "BYTES", mode = "NULLABLE" },
        { name = "id", type = "STRING", mode = "NULLABLE" },
        { name = "name", type = "STRING", mode = "NULLABLE" },
        { name = "arguments", type = "JSON", mode = "NULLABLE" },
        { name = "response", type = "JSON", mode = "NULLABLE" }
      ]
    },
    { name = "role", type = "STRING", mode = "NULLABLE" },
    { name = "index", type = "INTEGER", mode = "NULLABLE" }
  ])

  depends_on = [
    google_storage_bucket.trailwise_artifacts,
    google_storage_bucket_iam_member.telemetry_connection_access,
  ]
}

resource "google_bigquery_table" "genai_logs_table" {
  count               = local.enable_scrubbed_analytics
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.trailwise_telemetry.dataset_id
  table_id            = "aiplatform_googleapis_com_reasoning_engine_stdout"
  description         = "Pre-created Agent Runtime sink table for GenAI inference logs with 30-day partition expiration."
  deletion_protection = false

  time_partitioning {
    type          = "DAY"
    field         = "timestamp"
    expiration_ms = 2592000000
  }

  schema = jsonencode([
    { name = "logName", type = "STRING", mode = "NULLABLE" },
    { name = "textPayload", type = "STRING", mode = "NULLABLE" },
    { name = "timestamp", type = "TIMESTAMP", mode = "NULLABLE" },
    { name = "receiveTimestamp", type = "TIMESTAMP", mode = "NULLABLE" },
    { name = "severity", type = "STRING", mode = "NULLABLE" },
    { name = "insertId", type = "STRING", mode = "NULLABLE" },
    { name = "trace", type = "STRING", mode = "NULLABLE" },
    { name = "spanId", type = "STRING", mode = "NULLABLE" },
    { name = "traceSampled", type = "BOOLEAN", mode = "NULLABLE" },
    {
      name = "labels"
      type = "RECORD"
      mode = "NULLABLE"
      fields = [
        { name = "gen_ai_conversation_id", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_agent_name", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_input_messages_ref", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_output_messages_ref", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_usage_input_tokens", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_usage_output_tokens", type = "STRING", mode = "NULLABLE" },
        { name = "gen_ai_response_finish_reasons", type = "STRING", mode = "NULLABLE" },
        { name = "event_name", type = "STRING", mode = "NULLABLE" },
        { name = "service_version", type = "STRING", mode = "NULLABLE" }
      ]
    }
  ])

  lifecycle {
    ignore_changes = [schema]
  }

  depends_on = [google_bigquery_dataset.trailwise_telemetry]
}

resource "google_bigquery_table" "completions_view" {
  count               = local.enable_scrubbed_analytics
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.trailwise_telemetry.dataset_id
  table_id            = "completions_view"
  description         = "Optional scrubbed analytics view joining Cloud Logging inference metadata with 30-day GCS completions."
  deletion_protection = false

  view {
    use_legacy_sql = false
    query          = <<-SQL
      SELECT
        logs.timestamp,
        logs.insertId AS insert_id,
        logs.trace,
        logs.spanId AS span_id,
        logs.labels.gen_ai_conversation_id AS conversation_id,
        logs.labels.gen_ai_agent_name AS agent_name,
        logs.labels.gen_ai_usage_input_tokens AS usage_input_tokens,
        logs.labels.gen_ai_usage_output_tokens AS usage_output_tokens,
        JSON_VALUE(TO_JSON_STRING(logs.labels), '$.service_version') AS service_version,
        c.role,
        c.index AS message_idx,
        part.type AS part_type,
        part.content,
        part.name AS tool_name
      FROM `${var.project_id}.${google_bigquery_dataset.trailwise_telemetry.dataset_id}.${google_bigquery_table.genai_logs_table[0].table_id}` AS logs
      JOIN `${var.project_id}.${google_bigquery_dataset.trailwise_telemetry.dataset_id}.${google_bigquery_table.completions_external_table[0].table_id}` AS c
        ON logs.labels.gen_ai_input_messages_ref = c._FILE_NAME
        OR logs.labels.gen_ai_output_messages_ref = c._FILE_NAME
      CROSS JOIN UNNEST(c.parts) AS part
    SQL
  }

  depends_on = [
    google_bigquery_table.completions_external_table,
    google_bigquery_table.genai_logs_table,
    google_logging_project_sink.trailwise_genai_logs_to_bq,
  ]
}
