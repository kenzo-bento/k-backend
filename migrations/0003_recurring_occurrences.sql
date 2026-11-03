-- Occurrences of recurring tasks are ordinary task rows.
--
-- A job creates each rule's occurrences a few weeks ahead (see
-- service.recurring). Columns are appended, never inserted, because
-- data.task reads task rows by position.
--
-- recurring_task_id / occurrence_date: the rule and the date this task is an
--   occurrence of; NULL for one-off tasks. When a rule is deleted its past
--   occurrences are kept as one-off tasks.
-- detached: the occurrence was changed on its own (in K., by the agents or
--   in Google), so editing or ending the rule leaves it alone.
ALTER TABLE task
    ADD COLUMN recurring_task_id bigint REFERENCES recurring_task (id) ON DELETE SET NULL,
    ADD COLUMN occurrence_date date,
    ADD COLUMN detached boolean NOT NULL DEFAULT false;

-- One occurrence per rule per date, so generating twice creates nothing.
CREATE UNIQUE INDEX task_recurring_occurrence ON task (recurring_task_id, occurrence_date);

-- The last date occurrences have been created for; NULL before the first
-- run. Each date is generated once, so an occurrence the user deleted is not
-- created again.
ALTER TABLE recurring_task ADD COLUMN generated_through date;
