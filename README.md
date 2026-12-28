# PLC Monitor

Reads tags from Siemens S7 PLCs, stores them in PostgreSQL, and provides a web page to manage PLCs, tags, scan
intervals and PLC status. Python, Flask, Jinja. It only reads from the PLCs and never writes to them.

## Install on the Windows server

Needs Python 3.11 or newer and PostgreSQL. The server must reach the PLCs on TCP port 102.

1. Copy this folder to the server (without `.venv`).
2. Create the database: `createdb -U postgres ems`. The app creates its own tables.
3. In an Administrator PowerShell, in this folder:

   ```powershell
   powershell -ExecutionPolicy Bypass -File install.ps1   # first run creates .env
   notepad .env                                           # set PGPASSWORD, EDIT_PASSWORD, MAX_DB_GB, and HOST if needed
   powershell -ExecutionPolicy Bypass -File install.ps1   # installs and starts it
   ```

4. Open <http://localhost:8080>.

PLC Monitor runs as the scheduled task "EMS Collector" (its original name) and starts with Windows. After changing `.env` or the code, run
`install.ps1` again. The log is `logs\app.log`.

**Server without internet:** on a PC with the same Python version, run
`pip download -r requirements.txt -d wheels` and copy the `wheels` folder along.

**Access from other PCs:** set `HOST=0.0.0.0` in `.env` and allow port 8080 in Windows Firewall. Everyone
who can open the page can view it. Changing the configuration needs edit mode.

**Edit mode:** set `EDIT_PASSWORD` in `.env` and restart the app, then use the Edit mode button at the top right. It
ends 60 minutes after the last change, or when the app restarts. While `EDIT_PASSWORD` is empty nobody can edit. The
page uses plain HTTP, so use a password you use nowhere else.

## How it behaves

- `historian_config.json` holds all PLCs, tags and timing. The web page edits this file. It is not in git, so pulling
  never touches it; back it up yourself. If it is missing, the app starts from `historian_config.example.json`. After editing it by hand,
  restart the task.
- Each PLC is scanned independently, so a dead PLC does not delay the others. It is retried every 10 seconds, or at
  its scan interval if that is longer.
- PLC entries with the same IP, rack, slot and port share one connection and are read one after another, because a
  device accepts only a few connections.
- At each capture time (00:00 by default, Configure > Timing) every PLC worker reads all its tags at the same moment.
  A PLC that does not answer is retried for 15 minutes; the real read time is stored next to the scheduled time. The
  times follow the server's clock, so keep Windows time synchronisation on, ideally for the PLCs as well.
- A status check is a connection to the PLC's S7 port. Uptime is the share of checked time that the port
  answered. Time when nothing was checked (app stopped) is reported separately as "No data".
- If PostgreSQL is down, up to 1,000,000 values are kept in memory and written when it returns. They are lost if the
  app stops first.
- Scan state WARNING means the PLC answered but refused a read: usually a wrong DB number, an offset past the end of the DB,
  or "Optimized block access" enabled on the DB. S7-1200/1500 also need PUT/GET access permitted.

## Reading the data

In the app: Configure > Tags, then click a tag to see its history. "Captures" shows the values taken at the capture
times and the change since the previous one. With SQL:

```sql
SELECT ts, value FROM history
WHERE plc = 'PLC1_SS1' AND tag = 'HT_INCOMER1_KWH' AND ts > now() - interval '1 day' ORDER BY ts;
```

Scheduled captures have their own view. All tags at midnight today:

```sql
SELECT plc, tag, value, ts FROM captured WHERE scheduled = date_trunc('day', now()) ORDER BY plc, tag;
```

## Disk space

1,116 tags every 5 seconds is about 19 million rows, or 2.3 GB, per day; at 60 seconds it is about 190 MB.

Set `MAX_DB_GB` in `.env` (for example `MAX_DB_GB=200`) and restart the app to limit the database. When it is full, the
oldest day of readings of all PLCs is deleted, checked every minute. Captures and uptime history are small and are
kept. Leave a few GB between the limit and the size of the disk. Without `MAX_DB_GB` nothing is deleted.

Configure > Storage shows the size against the limit and the disk, and can clear all stored data of one PLC (edit mode).

## Test

`python test_app.py` runs against a simulated PLC. `python test_storage.py` needs a PostgreSQL
login in the `PG*` environment variables; it creates and drops its own database, `plc_monitor_test`.
