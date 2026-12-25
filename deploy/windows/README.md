# Windows Deployment (Task Scheduler)

Run Memory Hub on Windows with Python 3.10+ (standard library only). No
database server or Node.js is required unless you use the opencode CLI backend.

## 1. Setup

```powershell
cd C:\path\to\memory-hub-framework
python -m venv .venv
.\.venv\Scripts\Activate.ps1
copy .env.example .env
python mh.py --init
python mh.py migrate
```

Edit `.env` with your own token and model backend (`examples/local-llm.env.example`
shows a privacy-first local Ollama setup).

## 2. Register scheduled tasks

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\windows\register_tasks.ps1
powershell -ExecutionPolicy Bypass -File .\deploy\windows\start_server.ps1
```

`register_tasks.ps1` registers the same cadence as the Linux units: sync /
tree every 10 min, embed / health every 30 min, backup daily, auto every 3 h.
`start_server.ps1` registers and starts `memory-hub.service`-equivalent task
`MemoryHub-Server` at logon.

## 3. Verify

```powershell
python mh.py stats
python mh.py review
python -m unittest discover -s tests -v
```

The server binds `127.0.0.1:8765` by default. Only set
`MEMORY_HUB_HOST=0.0.0.0` with a strong token and firewall rules.

## 4. Remove tasks

```powershell
Get-ScheduledTask -TaskName 'MemoryHub-*' | Unregister-ScheduledTask -Confirm:$false
```
