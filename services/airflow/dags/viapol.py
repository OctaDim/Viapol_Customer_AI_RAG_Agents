import os
from urllib.request import Request,urlopen

import pendulum
from airflow.sdk import dag,task,get_current_context


def workflow(job):
    @dag(dag_id='viapol_'+job.replace('-','_'),schedule='* * * * *',
         start_date=pendulum.datetime(2026,1,1,tz='Europe/Minsk'),catchup=False,max_active_runs=1,tags=['viapol'])
    def run():
        @task
        def call_api():
            context=get_current_context()
            run_id=context['run_id']
            scheduled=not run_id.startswith('manual')
            url=os.environ['VIAPOL_API_URL'].rstrip('/')+'/internal/jobs/'+job+'?scheduled='+str(scheduled).lower()
            req=Request(url,data=b'',headers={'Authorization':'Bearer '+os.environ['VIAPOL_AIRFLOW_SERVICE_TOKEN'],'Idempotency-Key':run_id})
            with urlopen(req,timeout=300) as response:response.read()
        call_api()
    return run()


for job in ('catalog','programs','health-check','retention','inactivity','escalations','knowledge-recovery','recover-events','invitation-reminders'):
    globals()['viapol_'+job.replace('-','_')]=workflow(job)
