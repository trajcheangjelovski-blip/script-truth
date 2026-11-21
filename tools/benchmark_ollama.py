"""Measure actual native Ollama inference with the gateway's validation rules.

Input JSON: [{"name":"research", "mode":"chat", "payload":{...}}, ...].
Use captured, non-sensitive staging requests for article research/writing/checking.
No invented estimates, no publishing, no cloud requests. Run locally on the GPU PC.
"""
import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import psutil
import requests

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'coordinator'))
from local_ai import completion, normalize, private_url

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixtures',type=Path)
    parser.add_argument('--model',default='qwen3.5:9b')
    parser.add_argument('--context',type=int,default=16384)
    parser.add_argument('--repeat',type=int,default=3)
    parser.add_argument('--url',default='http://127.0.0.1:11434')
    parser.add_argument('--output',type=Path,default=Path('benchmark-results'))
    args=parser.parse_args()
    url=private_url(args.url)
    fixtures=([json.loads(p.read_text(encoding='utf-8')) for p in sorted(args.fixtures.glob('*.json'))]
              if args.fixtures.is_dir() else json.loads(args.fixtures.read_text(encoding='utf-8')))
    if not isinstance(fixtures,list) or not fixtures: parser.error('Provide a nonempty fixture list')
    args.output.mkdir(parents=True,exist_ok=True)
    stop=threading.Event(); hot=threading.Event()
    def monitor():
        with (args.output/'hardware.csv').open('w',newline='',encoding='utf-8') as output:
            writer=csv.writer(output);writer.writerow(['utc_epoch','system_ram_used_bytes','system_ram_available_bytes','gpu_memory_mib','gpu_util_percent','gpu_temp_c','gpu_power_w'])
            while not stop.is_set():
                gpu=['','','','']
                try:
                    line=subprocess.check_output(['nvidia-smi','--query-gpu=memory.used,utilization.gpu,temperature.gpu,power.draw','--format=csv,noheader,nounits'],text=True,timeout=5).splitlines()[0]
                    gpu=[v.strip() for v in line.split(',')]
                    if float(gpu[2])>=80: hot.set()
                except (OSError,subprocess.SubprocessError,ValueError): pass
                memory=psutil.virtual_memory()
                writer.writerow([time.time(),memory.used,memory.available,*gpu]);output.flush()
                stop.wait(2)
    thread=threading.Thread(target=monitor,daemon=True);thread.start()
    session=requests.Session();session.trust_env=False
    if os.getenv('OLLAMA_TOKEN'): session.headers['Authorization']='Bearer '+os.environ['OLLAMA_TOKEN']
    try:
        with (args.output/'runs.jsonl').open('a',encoding='utf-8') as log:
            for repeat in range(max(1,args.repeat)):
                for fixture in fixtures:
                    if hot.is_set(): raise RuntimeError('80 C threshold reached; no further requests. Inspect cooling and stability.')
                    native,schema=normalize(fixture['payload'],fixture.get('mode','chat'),args.model,args.context)
                    started=time.perf_counter()
                    response=session.post(url+'/api/chat',json=native,timeout=(5,900),allow_redirects=False)
                    response.raise_for_status()
                    data=response.json();result=completion(data,schema,fixture.get('mode','chat'))
                    metrics=result['metrics'];seconds=metrics['eval_duration']/1e9
                    row={'name':fixture['name'],'repeat':repeat,'model':args.model,'context':args.context,
                         'wall_seconds':time.perf_counter()-started,'tokens_per_second':metrics['eval_count']/seconds if seconds else None,
                         'prompt_seconds':metrics['prompt_eval_duration']/1e9,'metrics':metrics,
                         'resident_models':session.get(url+'/api/ps',timeout=5).json(),
                         'output':result.get('output_text') or result['choices'][0]['message']['content']}
                    log.write(json.dumps(row)+'\n');log.flush()
                    print(json.dumps({k:v for k,v in row.items() if k not in {'output','resident_models'}}),flush=True)
    finally:
        stop.set();thread.join(timeout=7);session.close()

if __name__=='__main__': main()
