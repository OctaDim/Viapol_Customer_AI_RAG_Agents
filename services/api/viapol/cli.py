import argparse
import getpass
from pathlib import Path

from . import store


def needs_superadmin():
    with store.connect() as db:
        return db.execute("SELECT 1 FROM accounts WHERE role='super' LIMIT 1").fetchone() is None
from .admin import Change,change


def main():
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('superadmin')
    sub.add_parser('init')
    imp=sub.add_parser('config').add_subparsers(dest='action',required=True).add_parser('import')
    imp.add_argument('file',type=Path)
    flags=imp.add_mutually_exclusive_group(required=True)
    flags.add_argument('--preview',action='store_true')
    flags.add_argument('--apply',action='store_true')
    imp.add_argument('--replace',action='store_true')
    args=parser.parse_args();store.setup()
    if args.command == 'init' and not needs_superadmin():
        return
    login=input('Логин: ').strip()
    if args.command in ('init', 'superadmin'):
        password=getpass.getpass('Пароль: ')
        if not login or not password or password!=getpass.getpass('Повторите пароль: '):raise SystemExit('Проверьте введённые данные')
        with store.connect() as db:
            saved=db.execute("""INSERT INTO accounts(login,password,role) VALUES(%s,%s,'super')
                ON CONFLICT(login) DO UPDATE SET password=excluded.password,updated_at=now()
                WHERE accounts.role='super' RETURNING id""",(login,store.password_hash(password))).fetchone()
            if not saved:raise SystemExit('Логин занят')
        return
    with store.connect() as db:
        a=db.execute('SELECT * FROM accounts WHERE login=%s AND enabled AND NOT deleted',(login,)).fetchone()
        if not a or not store.password_ok(getpass.getpass('Пароль: '),a['password']):raise SystemExit('Доступ закрыт')
        revision=db.execute('SELECT revision FROM settings').fetchone()['revision']
    body=Change(text=args.file.read_text(),revision=revision,replace=args.replace)
    for d in change(body,a,False)['changes']:print(d['action'],d['key'],repr(d['old']),'→',repr(d['new']))
    if args.apply and input('Применить? Y/n ').strip().lower()=='y':
        if not store.password_ok(getpass.getpass('Повторите пароль: '),a['password']):raise SystemExit('Доступ закрыт')
        change(body,a,True)


if __name__=='__main__':main()
