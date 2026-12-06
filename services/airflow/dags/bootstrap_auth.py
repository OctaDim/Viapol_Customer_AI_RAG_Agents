import json
import os
from pathlib import Path

if __name__=='__main__':
    os.umask(0o077)
    p=Path(os.environ['AIRFLOW__CORE__SIMPLE_AUTH_MANAGER_PASSWORDS_FILE'])
    tmp=p.with_suffix('.tmp')
    tmp.write_text(json.dumps({'viapol':os.environ['VIAPOL_AIRFLOW_PASSWORD']}));tmp.replace(p)
