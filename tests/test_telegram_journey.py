"""Run against an isolated PostgreSQL database, two simulated Bot API transports."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from services.api.viapol import store
from services.api.viapol.app import app
from tests.test_telegram_isolation import fake_telegram_model


class TelegramJourney(unittest.TestCase):
    def test_concurrent_cases_and_racing_staff_replies(self):
        dsn=os.environ.get('VIAPOL_TEST_DATABASE_URL')
        if not dsn:self.skipTest('Provide isolated VIAPOL_TEST_DATABASE_URL')
        schema='test_'+uuid4().hex
        with patch.dict(os.environ,VIAPOL_DATABASE_URL=dsn,VIAPOL_PUBLIC_SERVICE_TOKEN='test-public', VIAPOL_STAFF_SERVICE_TOKEN='test-staff'):
            with store.connect() as db:db.execute('CREATE SCHEMA '+schema)
            try:
                with patch.dict(os.environ,PGOPTIONS='-c search_path='+schema):
                    self.run_journey()
            finally:
                with store.connect() as db:db.execute('DROP SCHEMA '+schema+' CASCADE')

    def run_journey(self):
        day=(date.today()+timedelta(days=10)).isoformat()
        rows = [
            {'key': str(i), 'date': day, 'price': '180 BYN', 'seats': '5', 'route': route, 'title': route+' '+str(i),
                 'start_time': '08:45', 'photo': '', 'url': f'https://viapol.by/test-{i}.htm', 'cached': False, 'checked': day}
            for i, route in enumerate(['Несвиж']*3+['Мир']*3, 1)
        ]
        with (patch('services.api.viapol.catalog.refresh', return_value=rows),
              TestClient(app) as client, pytest.MonkeyPatch.context() as monkeypatch):
            fake_telegram_model(monkeypatch, {
                'Подберите поездку': {'intent': 'clarify', 'clarification': {
                    'missing': ['group size'], 'question': 'Сколько человек планируют ехать?'}},
                'Help me choose a tour': {'intent': 'clarify', 'clarification': {
                    'missing': ['group size'], 'question': 'How many people are travelling?'}},
                f'Несвиж, нас 4, {day}': {'intent': 'plan', 'route': 'Несвиж', 'people': 4,
                                        'date_options': [{'start': day, 'end': day}]},
                f'Mir, 2 adults, {day}': {'intent': 'plan', 'route': 'Мир', 'people': 2,
                                        'date_options': [{'start': day, 'end': day}]},
            })
            with store.connect() as db:
                cfg=store.config(db);cfg['staff']['telegram_ids']=[700,701]
                db.execute('UPDATE settings SET value=%s',(Jsonb(cfg),));store.sync_staff(db,cfg)
            def post(path,body=None):
                r=client.post('/internal/telegram/'+path,json=body,headers={'Authorization':'Bearer test-'+path.split('/')[0]})
                assert r.status_code==200,(r.status_code,r.text)
                return r.json()
            def event(bot,seq,who,text,thread=None):
                msg={'chat':{'type':'private','id':who},'from':{'id':who,'language_code':'ru' if who==101 else 'en'},'text':text}
                if thread:msg['message_thread_id']=thread
                post(bot+'/updates',{'update_id':seq,'message':msg})
            def drain(bot):
                while post(bot+'/process')['processed']:pass
                sent=[]
                while cmd:=post(bot+'/next'):
                    ack={'lease':cmd['lease']}
                    path=bot+'/'+str(cmd['id'])
                    self.assertEqual(post(path+'/begin',ack),{'send':True})
                    if cmd['method']=='createForumTopic':ack['thread']=cmd['id']
                    if bot=='public' and cmd['method'] in {'sendMessage','sendPhoto'}:
                        ack['message_id']=1000+cmd['id']
                    post(path+'/ack',ack);sent.append(cmd)
                return sent
            from datetime import datetime
            from zoneinfo import ZoneInfo

            from services.api.viapol import jobs
            with store.connect() as db:
                cfg=store.config(db)
                today=datetime.now(ZoneInfo(cfg['work_calendar']['timezone'])).date()
                cfg['work_calendar']['exceptions'][str(today)]={'hours':['00:00-23:59']}
                db.execute('UPDATE settings SET value=%s',(Jsonb(cfg),))
                jobs.run(db,'health-check')
            for seq,ack in enumerate(drain('staff'),1):
                data=ack['args']['reply_markup']['inline_keyboard'][0][0]['callback_data']
                chat=ack['args']['chat_id']
                post('staff/updates',{'update_id':seq,'callback_query':{'id':str(seq),'from':{'id':chat},
                    'message':{'chat':{'id':chat,'type':'private'}},'data':data}})
            drain('staff')
            for who,request in [(101,'Подберите поездку'),(102,'Help me choose a tour')]:
                event('public',who,who,request)
            prompts=drain('public')
            self.assertTrue(any('Сколько человек' in c['args']['text'] for c in prompts))
            self.assertTrue(any('How many' in c['args']['text'] for c in prompts))
            event('public',110,101,'Несвиж, нас 4, '+day)
            event('public',111,102,'Mir, 2 adults, '+day)
            cards=drain('public')
            picks=[c for c in cards if 'reply_markup' in c['args']]
            self.assertEqual(len(picks),6)
            for pick in picks:
                self.assertIn(day + " 08:45", pick["args"]["text"])
            for n,who in enumerate([101,102]):
                card=next(c for c in picks if c['args']['chat_id']==who)
                data=card['args']['reply_markup']['inline_keyboard'][0][0]['callback_data']
                post('public/updates',{'update_id':120+n,'callback_query':{'id':str(n),'from':{'id':who},'message':{'chat':{'id':who,'type':'private'}},'data':data}})
            drain('public')
            summaries=[c['args'] for c in drain('staff') if c['method']=='sendMessage']
            self.assertEqual(len(summaries),4)
            self.assertTrue(all(c['text'].splitlines()[0].startswith(('Просьба','Request')) for c in summaries))
            def thread(chat,route):
                return next(s['message_thread_id'] for s in summaries if s['chat_id']==chat and route in s['text'])
            event('staff',50,700,'Сколько лет ребёнку?',thread(700,'Несвиж'))
            event('staff',51,701,'Second answer',thread(701,'Несвиж'))
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda _:post('staff/process'),range(2)))
            event('staff',52,700,'Meeting point?',thread(700,'Мир'))
            # Telegram redelivers the same event before offset advances.
            event('staff',52,700,'Meeting point?',thread(700,'Мир'))
            rejected=drain('staff')
            self.assertTrue(any('Ваш ответ не отправлен' in x['args']['text'] for x in rejected))
            replies=[x['args'] for x in drain('public') if x['method']=='sendMessage']
            self.assertEqual([(r['chat_id'],r['text']) for r in replies if ' · ' in r['text']],[(101,'Сотрудник Виаполя · Сколько лет ребёнку?'),(102,'Viapol staff · Meeting point?')])
            event('public',140,102,'At the station?')
            event('public',141,101,'Семь лет');drain('public')
            messages=[x['args'] for x in drain('staff')]
            self.assertEqual([(r['message_thread_id'],r['text']) for r in messages],[(thread(700,'Мир'),'At the station?'),(thread(700,'Несвиж'),'Семь лет')])
