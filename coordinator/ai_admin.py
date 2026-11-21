"""Inspect health/failed jobs or retry an explicitly chosen failed job. No source text printed."""
import argparse
import json
import os
import requests
from local_ai import private_url

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["health", "retry"])
    parser.add_argument("job_id", nargs="?")
    args = parser.parse_args()
    url = private_url(os.getenv("LOCAL_AI_URL", "http://127.0.0.1:8091"))
    token = os.environ["LOCAL_AI_TOKEN"]
    with requests.Session() as session:
        session.trust_env = False
        headers = {"Authorization": "Bearer " + token}
        if args.action == "retry":
            if not args.job_id or len(args.job_id) != 64: parser.error("Provide the failed job's 64-character ID")
            response = session.post(url + "/v1/jobs/" + args.job_id + "/retry", headers=headers, timeout=10, allow_redirects=False)
        else:
            response = session.get(url + "/health", headers=headers, timeout=10, allow_redirects=False)
        response.raise_for_status()
        print(json.dumps(response.json(), indent=2))

if __name__ == "__main__": main()
