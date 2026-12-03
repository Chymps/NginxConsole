"""Development helper: clear jobs that a killed server left behind."""
import psycopg

URL = "postgresql://postgres:ncdev@127.0.0.1:55432/nginx_console"

with psycopg.connect(URL, options="-c search_path=nginx_console") as conn, conn.cursor() as cur:
    cur.execute("""UPDATE jobs SET status = 'failed', finished_at = now()
                    WHERE status IN ('running','queued')""")
    print("cleared %d job(s)" % cur.rowcount)
    conn.commit()
