# Data and async infrastructure

| | |
|---|---|
| **Status** | in PR #4 (`feat/data-infra`, stacked on PR #1) |
| **Code** | `infra/ar2p_checkout_infra/app_stack.py`, `infra/tests/test_app_stack.py` |
| **Related** | [architecture.md §3, §7, §8, §9](../architecture.md); US-30, US-31, US-32; [charge-state-machine.md](charge-state-machine.md) |

The tables, key, timers and alarms the worker and handlers need, with least-privilege IAM, so wiring a Lambda later
is only a grant. No Lambdas and no app code.

## Behavior

| Resource | Details |
|----------|---------|
| `Shops`, `Charges`, `Checkouts` tables (+ `Events` from PR #1) | On demand. Keys and GSIs as in [architecture.md §7](../architecture.md#7-data-model-dynamodb-on-demand), all `S`. `Checkouts` TTL attribute `ttl`. Prod: PITR + `RETAIN`; dev: no PITR, `DESTROY` |
| KMS CMK `alias/ar2p-checkout-{stage}-secrets` | Rotation on. Root may administer but not encrypt/decrypt/generate data keys. Users must be added with `secrets_key.add_to_resource_policy`; `grant_decrypt` alone won't work. `RETAIN` on prod |
| Scheduler role | Assumable only by `scheduler.amazonaws.com` from this account; only `sqs:SendMessage` on `jobs` |
| `ScheduleWriter` managed policy (unattached) | `scheduler:Create/Get/DeleteSchedule` on `schedule/ar2p-checkout-{stage}/*`; `iam:PassRole` on the scheduler role only, only to `scheduler.amazonaws.com` |
| Schedule group `ar2p-checkout-{stage}` + `Sweeper` | `rate(5 minutes)` → `jobs` with `{"type":"SWEEP"}`; 0 retries (the next tick is the retry) |
| SNS `ar2p-checkout-{stage}-alerts` | No subscription in code; not SSE-encrypted (payloads aren't sensitive) |
| Alarms | `JobsDlqNotEmpty` (now with the alerts action) and `ChargeNeedsAttention` Sum over 5 min > 0 |
| Budget `ar2p-monthly` | $20/month, prod only, 80% actual and 100% forecast → alerts |

Exposed for later wiring: `secrets_key`, `scheduler_role`, `schedule_group`, `schedule_writer`, the tables.

## Edge cases

| Case | What happens |
|------|--------------|
| Renaming a table construct or changing a key schema | Replaces the table (prod data retained but orphaned). Charges GSIs are pinned to PR #3 before the first prod deploy |
| `ar2p` platform stack also creates `ar2p-monthly` | The second deploy fails (open question) |
| One-time expiry schedules | Must be created with `ActionAfterCompletion: DELETE` (worker PR) |
| Worker emits the metric with another namespace or dimension | Alarm never fires; the worker PR must test the exact metric ([architecture.md §9](../architecture.md#9-observability)) |

## Tests

`infra/tests/test_app_stack.py`, both stages: `test_table_keys_and_gsis[...]`, `test_pitr_and_retain_on_prod_only`,
`test_secrets_key_rotates_and_nobody_can_use_it_yet`, `test_scheduler_role_can_only_send_to_jobs_queue`,
`test_schedule_writer_passes_only_the_scheduler_role`, `test_sweeper_enqueues_sweep_every_5_minutes`,
`test_alarms_notify_alerts_topic`, `test_budget_on_prod_only`, `test_no_iam_wildcards` (now also managed and inline
policies, any `*` in an action).

Not built (needs the worker): "worker errors > 0" and "stuck in `PAID` > 2 min" alarms; KMS and `ScheduleWriter`
grants. After deploy: Jose subscribes to the alerts topic.
