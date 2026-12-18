import pendulum
from airflow.sdk import dag, get_current_context, task
from viapol_job_api import run_job


def workflow(job):
    # The API claims due windows and catches up using committed job ticks.
    # Airflow only needs to resume the current tick after a pause.
    @dag(dag_id='viapol_'+job.replace('-','_'),schedule='* * * * *',
         start_date=pendulum.datetime(2026,1,1,tz='Europe/Minsk'),catchup=False,max_active_runs=1,tags=['viapol'])
    def run():
        @task
        def call_api():
            return run_job(job, get_current_context()['run_id'])
        call_api()
    return run()


for job in ('catalog','programs','health-check','retention','inactivity','escalations','knowledge-recovery','recover-events'):
    globals()['viapol_'+job.replace('-','_')]=workflow(job)
