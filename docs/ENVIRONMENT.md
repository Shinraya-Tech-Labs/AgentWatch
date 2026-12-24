# Environment Variables Reference

This document lists the environment variables used by AgentWatch and Panoptis,
including their purpose, default values, and the components where they are used.

Environment variables allow you to configure the application without modifying
the source code.

## Core Configuration

These variables configure the core AgentWatch runtime.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_ENV` | Sets the application environment, such as development or production. | `development` | Core configuration |
| `AGENTWATCH_BASE_URL` | Sets the base URL of the AgentWatch API. | `http://localhost:8000` | Core configuration |
| `AGENTWATCH_DATABASE_URL` | Defines the database connection URL. | `postgresql+asyncpg://panoptis:panoptis@localhost:5432/panoptis` | Core configuration |
| `AGENTWATCH_REDIS_URL` | Defines the Redis connection URL. | `redis://localhost:6379/0` | Core configuration |
| `AGENTWATCH_AUDIT_LOG_PATH` | Sets the location of the audit log file. | `data/audit-log.jsonl` | Core configuration |
| `AGENTWATCH_DEFAULT_PLAN` | Sets the default plan for users. | `free` | Core configuration |
| `AGENTWATCH_INGESTION_BATCH_SIZE` | Sets the number of events processed in one ingestion batch. | `100` | Core configuration |
| `AGENTWATCH_INGESTION_FLUSH_INTERVAL` | Sets the ingestion flush interval in seconds. | `5.0` | Core configuration |
| `AGENTWATCH_CLOUD_MODE` | Enables cloud mode when set to `true`. | `false` | Core configuration |
| `STRIPE_SECRET_KEY` | Provides the Stripe secret key for payment integration. | Unset | Core configuration |
| `STRIPE_WEBHOOK_SECRET` | Provides the Stripe webhook signing secret. | Unset | Core configuration |

## HTTP Forwarding

These variables control how events are forwarded to the AgentWatch API.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_API_URL` | Defines the target API URL for forwarding events. | `http://localhost:8000` | HTTP forwarder |
| `AGENTWATCH_API_KEY` | Provides the API key used for forwarding requests and legacy API authentication. | Unset | HTTP forwarder / API authentication |
| `AGENTWATCH_FORWARD_EVENTS` | Enables or disables event forwarding. | `1` | HTTP forwarder |
| `AGENTWATCH_FORWARD_BACKOFF_S` | Sets the delay in seconds before retrying after a connection failure. | `30.0` | HTTP forwarder |

## Loop Detection

These variables configure repeated action cycle detection.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_LOOP_THRESHOLD` | Sets the number of repeated action cycles required to trigger loop detection. | `3` | Loop detector |

## Storage Configuration

These variables control persistent storage, payload encryption, and the AgentWatch home directory.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_HOME` | Sets the home directory used by AgentWatch for local data. | `~/.agentwatch` | Storage |
| `AGENTWATCH_STORE` | Defines the storage backend URL. | SQLite database at `~/.agentwatch/agentwatch.db` | Storage |
| `AGENTWATCH_BLOB_DIR` | Sets the directory used to store blob data. | Depends on the storage backend; may be derived from the SQLite path or AgentWatch home directory. | Storage |
| `AGENTWATCH_ENCRYPT_PAYLOADS` | Enables payload encryption when set to `1`, `true`, or `yes`. | Disabled | Storage |
| `AGENTWATCH_CONFIG_DIR` | Sets the directory containing global policy configuration. | `~/.agentwatch` | Policy loader |
| `AGENTWATCH_POLICY_FILE` | Specifies a policy file path for the RBAC policy store. | Unset; the default policy store is used. | RBAC |

## Database Configuration

These variables configure database connection details.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `DB_HOST` | Specifies the database server hostname. | `localhost` | Database models |
| `DB_PORT` | Specifies the database server port. | `5432` | Database models |
| `DB_NAME` | Specifies the database name. | `panoptis` | Database models |
| `DB_USER` | Specifies the database username. | `panoptis` | Database models |
| `DB_PASSWORD` | Provides the database password. | Unset; may fall back to `PGPASSWORD` | Database models |
| `PGPASSWORD` | Provides a fallback database password. | Unset | Database models |
| `DATABASE_URL` | Defines the API database connection URL. | Empty; database connection is skipped when unset | API server |
| `AGENTWATCH_ALLOW_MEMORY_FALLBACK` | Allows the API to fall back to in-memory storage when database connection fails, if enabled. | Unset (disabled) | API server |

## API Rate Limiting

These variables control API request limits and rate-limit windows.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `API_RATE_LIMIT_READ` | Sets the maximum number of read requests allowed within the rate-limit window. | `1000` | API server |
| `API_RATE_LIMIT_WRITE` | Sets the maximum number of write requests allowed within the rate-limit window. | `200` | API server |
| `API_RATE_LIMIT_WINDOW_SEC` | Sets the API read/write rate-limit window in seconds. | `60` | API server |
| `API_RATE_LIMIT_BUCKET_TTL_SEC` | Sets the lifetime of rate-limit buckets in seconds. | `90` (60-second window + 30 seconds) | API server |
| `RATE_LIMIT_PER_USER` | Sets the rate limit per user. | `100` | API server |
| `RATE_LIMIT_GLOBAL` | Sets the global rate limit. | `10000` | API server |
| `RATE_LIMIT_WINDOW_SEC` | Sets the user/global rate-limit window in seconds. | `3600` | API server |

## Security, Authentication, and Tenancy

These variables control API authentication, tenant configuration, and security-related behavior.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_ADMIN_KEY` | Provides the admin/operator API key for authentication. | Unset | API authentication |
| `AGENTWATCH_TENANT_KEYS` | Defines tenant-specific API keys as a comma- or newline-separated mapping. | Unset | Tenancy |
| `AGENTWATCH_TENANT_STORE` | Sets the storage URL for tenants and API keys. | In-memory for non-cloud setups; cloud mode uses persistent storage. | Tenant authentication |
| `AGENTWATCH_TRUSTED_PROXIES` | Lists trusted proxy IP addresses for forwarded client IP handling. | Empty | API server |
| `AGENTWATCH_SAML_SECRET` | Provides the secret used for SAML token enforcement. | Unset | Authentication |
| `AGENTWATCH_ALLOW_REEXECUTION` | Enables command re-execution when set to `1`, `true`, or `yes`. | Unset (disabled) | API v3 |
| `AGENTWATCH_ERASURE_SECRET` | Provides the secret used for session erasure. | Empty | API server |
| `AGENTWATCH_WEBHOOK_SIGNING_SECRET` | Provides the secret used to sign outgoing webhooks. | Unset | API server |

## Safety and Policy

These variables configure safety checks, approval timeouts, and emergency controls.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_SAFETY_TIMEOUT_S` | Overrides the timeout in seconds for safety decisions. | Unset; uses the policy approval timeout plus a margin. | Watcher |
| `AGENTWATCH_SAFETY_CHECK_MAX_COMMAND` | Sets the maximum command size accepted by safety checks, in bytes. | `8192` | API server |
| `AGENTWATCH_SAFETY_CHECK_MAX_ARGS_BYTES` | Sets the maximum argument payload size accepted by safety checks, in bytes. | `16384` | API server |
| `AGENTWATCH_KILL_FILE` | Sets the path to the emergency kill file. | `~/.agentwatch/protect.kill` | Protection control |
| `AGENTWATCH_EVIDENCE_ANCHORS` | Specifies the path used to store evidence anchors. | `~/.agentwatch/anchors` | Evidence storage |
| `AGENTWATCH_SESSION_TTL_SECONDS` | Sets the session time-to-live in seconds. | `3600` (1 hour) | Cost tracker |
| `SESSION_TTL_SECONDS` | Fallback session TTL when the primary variable is unset. | `3600` (1 hour) | Cost tracker |

## Notifications and Webhooks

These variables configure external alerting and webhook integrations.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `SLACK_WEBHOOK_URL` | Provides the webhook URL used to send Slack alerts. | Unset | API server / CLI |
| `PAGERDUTY_WEBHOOK_URL` | Provides the webhook URL used for PagerDuty alerts. | Unset | API server / CLI |
| `PAGERDUTY_ROUTING_KEY` | Provides the PagerDuty routing key for alert delivery. | Unset | CLI |

## API and Runtime Behavior

These variables control API environment behavior, CORS configuration, Redis connectivity, and local UI activation.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `ENVIRONMENT` | Sets the runtime environment; may fall back to `AGENTWATCH_ENV`. | `development` in API server/authentication | API server |
| `REDIS_URL` | Provides the Redis connection URL used by the API and task system. | Unset in API server; task system may fall back to `redis://localhost:6379/1` | API / Tasks |
| `CORS_ALLOWED_ORIGINS` | Defines the allowed origins for cross-origin API requests. | `*` in non-production; `http://localhost:3000` in production | API server |
| `AGENTWATCH_V3_TEE` | Enables or disables the v3 TEE behavior. | `1` (enabled) | API v3 |
| `PANOPTIS_LOCAL_UI` | Enables the local UI when set to `1`, outside production and cloud mode. | Unset (disabled) | Local UI |

## MCP Gateway and Session Configuration

These variables configure the MCP gateway identity and session context.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_AGENT_ID` | Sets the agent identifier. | `mcp-client` | MCP gateway |
| `AGENTWATCH_SESSION_ID` | Sets the session identifier. | Unset | MCP gateway |
| `AGENTWATCH_TENANT_ID` | Sets the tenant identifier. | `default` | MCP gateway |
| `AGENTWATCH_OBJECTIVE` | Sets the objective associated with the gateway session. | Unset | MCP gateway |

## Licensing

These variables configure license verification.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_LICENSE_PUBLIC_KEY` | Provides the license verification public key inline. | Unset | CLI |
| `AGENTWATCH_LICENSE_PUBLIC_KEY_FILE` | Specifies the file containing the license verification public key. | Unset | CLI |

## Benchmark Configuration

These variables configure benchmark execution.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_BENCH_KEY` | Sets the benchmark key. | `default` | Benchmark |

## Observation and Replay Configuration

These variables configure observation files and replay execution.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_OBSERVE_FILE` | Specifies the file used to record observations. | Unset | Instrumentation / Launch |
| `AGENTWATCH_SYSTEM` | Sets the system name for observation or replay. | Unset | Instrumentation / Launch |
| `AGENTWATCH_REPLAY_SPEC` | Provides a JSON replay specification. | Unset | Launch |
| `AGENTWATCH_COMMAND` | Provides the command to execute, as JSON. When unset or set to `null`, the launch code uses its fallback command. | `null` | Launch |
| `AGENTWATCH_RUN_ID` | Sets the replay or execution run identifier. | Unset | Launch |
| `AGENTWATCH_REPLAY_OF` | Identifies the run being replayed. | Unset | Launch |
| `AGENTWATCH_BRANCH_ID` | Sets the branch identifier for execution tracking. | Unset | Launch |

## Entity Resolution

These variables configure entity alias resolution.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `AGENTWATCH_ENTITY_ALIASES` | Specifies a JSON file containing observed-to-canonical entity aliases. | Unset (no aliases) | Entity resolution |

## Celery Task Configuration

These variables configure the Celery task broker and result backend.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `CELERY_BROKER_URL` | Sets the Celery message broker URL. | `REDIS_URL` or `redis://localhost:6379/1` | Tasks |
| `CELERY_RESULT_BACKEND` | Sets the Celery result backend URL. | `REDIS_URL` or `redis://localhost:6379/1` | Tasks |

## External API Configuration

These variables configure access to external services.

| Variable | Purpose | Default | Component |
|---|---|---|---|
| `OPENAI_API_KEY` | Provides the API key used for OpenAI API access. | Unset | Live demo |