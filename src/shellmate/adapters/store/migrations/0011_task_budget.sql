-- 0011: a ceiling on what one task may spend (v0.3).
--
-- Budgets existed on Run since v0.1 and were enforced, but nothing ever populated
-- them: `default_budget()` returned an empty Budget, so `max_cost_usd` and
-- `max_tokens` were None and the check never fired. Unattended agents therefore ran
-- until they finished or hit the provider's quota wall — the operator's ceiling was
-- whatever Anthropic's was.
--
-- Two columns, because a ceiling has to live where the number it guards lives:
--
--   task_executions.budget  a task's ceiling, checked against task_executions.usage,
--                           which is the sum over every Run the task spawned. A Run
--                           ceiling alone is not a task ceiling: a review loop is
--                           several Runs, and each would get the full allowance.
--
--   tasks.max_tokens        a per-task override for the queue path, set at submit
--   tasks.max_cost_usd      time. NULL means "use the configured default".
--
-- Existing rows get an empty budget, which is exactly the behaviour they have had
-- all along: unlimited. Upgrading does not silently start enforcing a ceiling on
-- work that was queued without one.

ALTER TABLE task_executions ADD COLUMN budget TEXT NOT NULL DEFAULT '{}';
ALTER TABLE tasks ADD COLUMN max_tokens INTEGER;
ALTER TABLE tasks ADD COLUMN max_cost_usd REAL;
