WITH
cte_services_filtered AS (
    SELECT
        service_id,
        contract_id,
        mo_id,
        service_date AS dt,
        quantity,
        amount
    FROM fins.fv_services
    WHERE status = 'completed'
),
cte_services_agg AS (
    SELECT
        mo_id,
        dt,
        count(*) AS services_count,
        count(DISTINCT contract_id) AS contracts_count,
        round(sum(quantity * amount), 2) AS services_amount
    FROM cte_services_filtered
    GROUP BY mo_id, dt
),
cte_payments_agg AS (
    SELECT
        mo_id,
        payment_date AS dt,
        round(sum(amount), 2) AS paid_amount
    FROM fins.fv_payments
    WHERE status = 'paid'
    GROUP BY mo_id, payment_date
),
cte_mo_dim AS (
    SELECT
        mo_id,
        any(region) AS region
    FROM fins.fv_mo
    GROUP BY mo_id
)
SELECT
    if(s.mo_id = 0, p.mo_id, s.mo_id) AS mo_id,
    if(s.dt = toDate('1970-01-01'), p.dt, s.dt) AS dt,
    s.services_count AS services_count,
    s.contracts_count AS contracts_count,
    s.services_amount AS services_amount,
    p.paid_amount AS paid_amount,
    m.region AS region
FROM cte_services_agg AS s
FULL OUTER JOIN cte_payments_agg AS p
    ON s.mo_id = p.mo_id
   AND s.dt = p.dt
LEFT JOIN cte_mo_dim AS m
    ON if(s.mo_id = 0, p.mo_id, s.mo_id) = m.mo_id