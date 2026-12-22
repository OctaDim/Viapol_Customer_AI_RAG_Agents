"""Keep the verified origin of each legacy dialog and retire transfers and views."""

from alembic import op

revision = "0023_original_tourist_channel"
down_revision = "0022_retire_catalog_options"


def upgrade():
    op.execute("""
        ALTER TABLE cases ADD COLUMN origin_channel text, ADD COLUMN origin_identity text,
            ADD CONSTRAINT tourist_case_origin CHECK (
                (origin_channel IS NULL AND origin_identity IS NULL) OR
                (origin_channel IS NOT NULL AND origin_channel IN ('telegram','pwa','widget') AND origin_identity IS NOT NULL)
            );
        CREATE INDEX tourist_cases_by_origin ON cases(origin_channel,origin_identity,id);

        WITH access AS (
            SELECT case_id,kind,identity FROM channels UNION SELECT case_id,kind,identity FROM memberships
        ), claimants AS (
            SELECT case_id,CASE WHEN target='telegram' THEN 'telegram' ELSE 'web' END AS kind,claimant AS identity
            FROM links WHERE used AND claimant IS NOT NULL
        ), candidates AS (
            SELECT a.case_id, a.identity, CASE WHEN a.kind='telegram' THEN 'telegram' ELSE w.channel END AS channel
            FROM access a LEFT JOIN web_sessions w ON a.kind='web' AND w.identity=a.identity
            WHERE NOT EXISTS (SELECT 1 FROM claimants x WHERE (x.case_id,x.kind,x.identity)=(a.case_id,a.kind,a.identity))
        ), verified AS (
            SELECT case_id,min(channel) AS channel,min(identity) AS identity
            FROM candidates GROUP BY case_id HAVING count(*)=1 AND count(channel)=1
        )
        UPDATE cases c SET origin_channel=v.channel,origin_identity=v.identity FROM verified v WHERE c.id=v.case_id;

        DELETE FROM channels h USING cases c WHERE h.case_id=c.id AND NOT (
            h.identity IS NOT DISTINCT FROM c.origin_identity AND
            h.kind IS NOT DISTINCT FROM CASE WHEN c.origin_channel IN ('pwa','widget') THEN 'web' ELSE c.origin_channel END
        );
        DELETE FROM memberships h USING cases c WHERE h.case_id=c.id AND NOT (
            h.identity IS NOT DISTINCT FROM c.origin_identity AND
            h.kind IS NOT DISTINCT FROM CASE WHEN c.origin_channel IN ('pwa','widget') THEN 'web' ELSE c.origin_channel END
        );
        UPDATE outbox o SET status='revoked' FROM cases c WHERE o.case_id=c.id AND o.bot='public' AND o.status='ready'
            AND (c.origin_channel IS DISTINCT FROM 'telegram' OR c.origin_identity IS DISTINCT FROM o.target::text);
        UPDATE inbox i SET done=true,phase='revoked',attempt_id=NULL,attempt_until=NULL,next_attempt=NULL
            FROM cases c WHERE i.case_id=c.id AND i.bot IN ('public','web') AND NOT i.done AND NOT (
                (i.bot='public' AND c.origin_channel IS NOT DISTINCT FROM 'telegram'
                    AND c.origin_identity IS NOT DISTINCT FROM i.stream_key) OR
                (i.bot='web' AND COALESCE(c.origin_channel IN ('pwa','widget'),false)
                    AND c.origin_identity IS NOT DISTINCT FROM i.event->>'identity')
            );
        WITH cleaned AS (
            SELECT o.id,COALESCE(jsonb_agg(markup.buttons ORDER BY row.position)
                FILTER (WHERE markup.buttons IS NOT NULL),'[]'::jsonb) AS keyboard
            FROM outbox o
            CROSS JOIN LATERAL jsonb_array_elements(o.args #> '{reply_markup,inline_keyboard}') WITH ORDINALITY row(buttons,position)
            CROSS JOIN LATERAL (
                SELECT jsonb_agg(button ORDER BY position) AS buttons
                FROM jsonb_array_elements(row.buttons) WITH ORDINALITY item(button,position)
                WHERE COALESCE(button->>'callback_data','') NOT LIKE '/continue%'
            ) markup
            WHERE o.bot='public' AND o.status='ready' AND o.args::text LIKE '%"callback_data": "/continue%'
            GROUP BY o.id
        )
        UPDATE outbox o SET args=jsonb_set(o.args,'{reply_markup,inline_keyboard}',cleaned.keyboard)
            FROM cleaned WHERE o.id=cleaned.id;
        UPDATE outbox SET status='revoked' WHERE status='ready'
            AND (id IN (SELECT command FROM web_status_cards) OR args::text LIKE '%"callback_data": "/shown %');
        DROP TABLE web_status_cards, web_receipts, links;

        UPDATE settings SET value=jsonb_set(value,'{handoff,staff_draft_ttl_hours}',COALESCE(
                value #> '{handoff,staff_draft_ttl_hours}',value #> '{conversation,draft_ttl_hours}','24'::jsonb
            )) #- '{conversation,draft_ttl_hours}' #- '{conversation,link_ttl_minutes}',revision=revision+1
            WHERE (value -> 'conversation') ?| ARRAY['draft_ttl_hours','link_ttl_minutes']
                OR NOT COALESCE((value -> 'handoff') ? 'staff_draft_ttl_hours',false);
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
