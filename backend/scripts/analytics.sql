-- Usage counts for the business model (SCRUM-603). Read docs/analytics.md first.
-- psql -v from_date=2027-01-01 -v to_date=2027-01-31 -f analytics.sql
-- Both dates are days in Cairo and both are included. It only reads.
-- The definitions (WITH ...) are written twice, once per query. Change both.

-- 1. Events per day.
WITH demo AS (
    -- The seed and demo accounts. Nobody can sign up with a .test address.
    SELECT id FROM users WHERE email LIKE '%.test'
),
questions AS (
    -- Answered questions: charged and not given back. A resent question has no
    -- second row. A credit account outlives its guest session or user, so its
    -- first grant is what still tells a guest from an account.
    SELECT
        question.created_at AS at,
        CASE WHEN EXISTS (
            SELECT FROM credit_ledger AS first_grant
            WHERE first_grant.account_id = question.account_id
              AND first_grant.reason = 'guest_grant'
        ) THEN 'guest' ELSE 'account' END AS who,
        -question.delta AS credits
    FROM credit_ledger AS question
    JOIN credit_accounts AS account ON account.id = question.account_id
    WHERE question.reason = 'question'
      AND NOT EXISTS (SELECT FROM demo WHERE demo.id = account.user_id)
      AND NOT EXISTS (
          -- The keys are the same after the first word (services.credits).
          SELECT FROM credit_ledger AS refund
          WHERE refund.account_id = question.account_id
            AND refund.reason = 'refund'
            AND refund.idempotency_key = replace(
                question.idempotency_key, 'question:', 'refund:'
            )
      )
),
events AS (
    -- users and audit_events keep UTC times without a time zone.
    SELECT
        created_at AT TIME ZONE 'UTC' AS at,
        'sign_up' AS event,
        role AS who,
        1 AS amount
    FROM users
    WHERE role IN ('client', 'lawyer') AND id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'lawyer_request', 'client', 1
    FROM audit_events AS audit
    WHERE audit.action = 'request.created'
      AND audit.actor_id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'acceptance', 'lawyer', 1
    FROM audit_events AS audit
    LEFT JOIN requests AS request ON request.id = audit.request_id
    WHERE audit.action = 'request.accepted'
      AND NOT EXISTS (
          SELECT FROM demo WHERE demo.id IN (audit.actor_id, request.client_id)
      )
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'booking', 'client', 1
    FROM audit_events AS audit
    WHERE audit.action = 'meeting.booked'
      AND audit.actor_id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT at, 'question_answered', who, 1 FROM questions
    UNION ALL
    SELECT at, 'credits_used', who, credits FROM questions
),
counted AS (
    SELECT (at AT TIME ZONE 'Africa/Cairo')::date AS day, event, who, amount
    FROM events
)
-- the result
SELECT day, event, who, sum(amount) AS count
FROM counted
WHERE day BETWEEN CAST(:'from_date' AS date) AND CAST(:'to_date' AS date)
GROUP BY day, event, who
ORDER BY day, event, who;

-- 2. The funnel for the whole period.
WITH demo AS (
    -- The seed and demo accounts. Nobody can sign up with a .test address.
    SELECT id FROM users WHERE email LIKE '%.test'
),
questions AS (
    -- Answered questions: charged and not given back. A resent question has no
    -- second row. A credit account outlives its guest session or user, so its
    -- first grant is what still tells a guest from an account.
    SELECT
        question.created_at AS at,
        CASE WHEN EXISTS (
            SELECT FROM credit_ledger AS first_grant
            WHERE first_grant.account_id = question.account_id
              AND first_grant.reason = 'guest_grant'
        ) THEN 'guest' ELSE 'account' END AS who,
        -question.delta AS credits
    FROM credit_ledger AS question
    JOIN credit_accounts AS account ON account.id = question.account_id
    WHERE question.reason = 'question'
      AND NOT EXISTS (SELECT FROM demo WHERE demo.id = account.user_id)
      AND NOT EXISTS (
          -- The keys are the same after the first word (services.credits).
          SELECT FROM credit_ledger AS refund
          WHERE refund.account_id = question.account_id
            AND refund.reason = 'refund'
            AND refund.idempotency_key = replace(
                question.idempotency_key, 'question:', 'refund:'
            )
      )
),
events AS (
    -- users and audit_events keep UTC times without a time zone.
    SELECT
        created_at AT TIME ZONE 'UTC' AS at,
        'sign_up' AS event,
        role AS who,
        1 AS amount
    FROM users
    WHERE role IN ('client', 'lawyer') AND id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'lawyer_request', 'client', 1
    FROM audit_events AS audit
    WHERE audit.action = 'request.created'
      AND audit.actor_id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'acceptance', 'lawyer', 1
    FROM audit_events AS audit
    LEFT JOIN requests AS request ON request.id = audit.request_id
    WHERE audit.action = 'request.accepted'
      AND NOT EXISTS (
          SELECT FROM demo WHERE demo.id IN (audit.actor_id, request.client_id)
      )
    UNION ALL
    SELECT audit.created_at AT TIME ZONE 'UTC', 'booking', 'client', 1
    FROM audit_events AS audit
    WHERE audit.action = 'meeting.booked'
      AND audit.actor_id NOT IN (SELECT id FROM demo)
    UNION ALL
    SELECT at, 'question_answered', who, 1 FROM questions
    UNION ALL
    SELECT at, 'credits_used', who, credits FROM questions
),
counted AS (
    SELECT (at AT TIME ZONE 'Africa/Cairo')::date AS day, event, who, amount
    FROM events
)
-- the result
SELECT step, funnel.event, funnel.who, coalesce(sum(amount), 0) AS count
FROM (
    VALUES
        (1, 'question_answered', 'guest'),
        (2, 'sign_up', 'client'),
        (3, 'question_answered', 'account'),
        (4, 'lawyer_request', 'client'),
        (5, 'acceptance', 'lawyer'),
        (6, 'booking', 'client')
) AS funnel (step, event, who)
LEFT JOIN counted
    ON counted.event = funnel.event
    AND counted.who = funnel.who
    AND day BETWEEN CAST(:'from_date' AS date) AND CAST(:'to_date' AS date)
GROUP BY step, funnel.event, funnel.who
ORDER BY step;
