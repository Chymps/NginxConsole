"""Print the last few jobs, for development only."""
import json
import sys

import psycopg

URL = "postgresql://postgres:ncdev@127.0.0.1:55432/nginx_console"

with psycopg.connect(URL, options="-c search_path=nginx_console") as conn, conn.cursor() as cur:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    cur.execute("""SELECT id, host, kind, status, exit_code, result, left(output, 1200)
                     FROM jobs ORDER BY created_at DESC LIMIT %s""", (limit,))
    for job_id, host, kind, status, code, result, output in cur.fetchall():
        print("job %s %s %s %s exit=%s" % (job_id, host, kind, status, code))
        if result:
            print("  result:", json.dumps(result)[:300])
        if output:
            print("  output:", output.strip()[:900])
        print()
