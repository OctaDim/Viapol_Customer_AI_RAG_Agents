import secrets
from .store import config,digest


def create(db,case,kind,identity,target):
    cfg=config(db);raw=secrets.token_urlsafe(24)
    if target=='telegram':
        name=cfg['channels']['public_bot_username']
        if not name:raise ValueError('Telegram bot name is not configured')
        url='https://t.me/'+name+'?start=link_'+raw
    else:
        url=cfg['channels'][target+'_url']+'#continue='+raw
    db.execute("INSERT INTO links(token,source_kind,source_identity,case_id,target,expires) VALUES(%s,%s,%s,%s,%s,now()+%s*interval '1 minute')",
               (digest(raw),kind,identity,case,target,cfg['conversation']['link_ttl_minutes']))
    return url


def claim(db,raw,target,identity):
    code=secrets.token_hex(4)
    claimed=db.execute('UPDATE links SET claimant=%s,code_hash=%s WHERE token=%s AND target=%s AND claimant IS NULL AND expires>now() AND NOT used RETURNING case_id',
                       (identity,digest(code),digest(raw),target)).fetchone()
    if not claimed:raise ValueError('Link expired or used')
    return code


def confirm(db,kind,identity,code):
    link=db.execute('UPDATE links SET used=true WHERE source_kind=%s AND source_identity=%s AND code_hash=%s AND NOT used AND expires>now() RETURNING *',
                    (kind,identity,digest(code.strip()))).fetchone()
    if not link:raise ValueError('Invalid or expired code')
    target='telegram' if link['target']=='telegram' else 'web'
    row=db.execute('SELECT case_id FROM channels WHERE kind=%s AND identity=%s FOR UPDATE',(target,link['claimant'])).fetchone()
    if row:
        db.execute('INSERT INTO memberships VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',(target,link['claimant'],row['case_id']))
    db.execute('INSERT INTO memberships VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',(target,link['claimant'],link['case_id']))
    db.execute('INSERT INTO channels VALUES(%s,%s,%s) ON CONFLICT(kind,identity) DO UPDATE SET case_id=excluded.case_id',(target,link['claimant'],link['case_id']))
    if target == 'telegram':
        from .routing import queue

        case = db.execute('SELECT lang FROM cases WHERE id=%s',(link['case_id'],)).fetchone()
        english = case['lang'] == 'en'
        queue(db,'public',int(link['claimant']),'sendMessage',{
            'text': ('You can continue conversation #' if english else 'Можно продолжить диалог №')
                    + str(link['case_id']) + '.',
            'reply_markup': {'inline_keyboard': [[{
                'text': 'Conversation history' if english else 'Вся переписка',
                'callback_data': '/history',
            }]]},
        }, link['case_id'])
    return link['case_id']
