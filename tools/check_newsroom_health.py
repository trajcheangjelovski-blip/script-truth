"""Private gateway monitor: structured output and nonzero exit for an existing alert system."""
import json
import os
import sys
import time
from pathlib import Path
import requests
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'coordinator'))
from local_ai import private_url

def main():
    problems=[];health={}
    try:
        with requests.Session() as session:
            session.trust_env=False
            response=session.get(private_url(os.environ['LOCAL_AI_URL'])+'/health',headers={'Authorization':'Bearer '+os.environ['LOCAL_AI_TOKEN']},timeout=10,allow_redirects=False)
            response.raise_for_status();health=response.json()
        worker=health.get('worker') or {}
        if time.time()-float(worker.get('heartbeat') or 0)>60: problems.append('worker heartbeat missing')
        state=json.loads(worker.get('status') or '{}')
        if not state.get('ollama_reachable'): problems.append('Ollama is offline; queued work retained')
        if health.get('queue',{}).get('failed',0): problems.append('failed AI jobs need review')
    except Exception as exc:
        problems.append('health check unavailable: '+type(exc).__name__)
    print(json.dumps({'ok':not problems,'problems':problems,'queue':health.get('queue',{}),'model':health.get('model')}))
    return bool(problems)

if __name__=='__main__': sys.exit(main())
