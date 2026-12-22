"""Stateless Telegram transport. The API owns identity, topics, queue and database."""
import os
import sys
import time

import httpx


def run(role):
    base=os.environ['VIAPOL_API_URL'].rstrip('/')+'/internal'
    key=os.environ['VIAPOL_SERVICE_TOKEN']
    bot_token=os.environ['VIAPOL_'+role.upper()+'_BOT_TOKEN']
    api=httpx.Client(base_url=base,headers={'Authorization':'Bearer '+key},timeout=120)
    cfg=api.get('/transport/'+role).raise_for_status().json()
    telegram=httpx.Client(base_url=cfg['telegram_url'].rstrip('/')+'/bot'+bot_token+'/',timeout=cfg['poll_seconds']+30)
    prefix='/telegram/'+role
    offset=None
    while True:
        try:
            while api.post(prefix+'/process').raise_for_status().json()['processed']:pass
            while True:
                cmd=api.post(prefix+'/next').raise_for_status().json()
                if not cmd:break
                answer=telegram.post(cmd['method'],json=cmd['args']).raise_for_status().json()
                if not answer.get('ok'):raise ValueError('Telegram rejected delivery')
                receipt={'lease':cmd['lease']}
                if cmd['method']=='createForumTopic':receipt['thread']=answer['result']['message_thread_id']
                api.post(prefix+'/'+str(cmd['id'])+'/ack',json=receipt).raise_for_status()
            args={'timeout':cfg['poll_seconds'],'allowed_updates':['message','callback_query']}
            if offset is not None:args['offset']=offset
            for event in telegram.post('getUpdates',json=args).raise_for_status().json()['result']:
                api.post(prefix+'/updates',json=event).raise_for_status()
                offset=event['update_id']+1
        except (httpx.HTTPError,ValueError,KeyError):
            print(role,'transport retry',file=sys.stderr,flush=True)
            time.sleep(cfg['retry_seconds'])
