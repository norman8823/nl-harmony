"""Bounded read-only console projection of one existing managed workflow.

No cursor store or event log is created. Recorder events retain source order;
untimestamped command/test output is grouped by its recorded phase/file time.
Only the latest workflow is exposed, never unrelated direct-session streams.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import base64
from collections import deque
import os
from pathlib import Path
import re
import stat
import tempfile

from harmony import task_follow, execution_report, observability_freshness as freshness

MAX_LINES = 300
SAFE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,180}\Z')


def readable_source(path, root, kind):
    """Accept recorder files and the exact private-temp link created by command_tee."""
    try:
        if not path.parent.resolve().is_relative_to(Path(root).resolve()): return None
        if not path.is_symlink(): return path
        if kind != 'commands': return None
        target = Path(os.readlink(path))
        parent = target.parent
        info = parent.stat()
        if (not target.is_absolute() or target.name != path.name or target.is_symlink()
            or parent.is_symlink() or parent.parent != Path(tempfile.gettempdir()).resolve()
            or not parent.name.startswith('harmony-commands-')
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            or target.stat().st_uid != os.getuid()): return None
        return target
    except OSError: return None


def metadata(path, root, health=None):
    try:
        path, root = Path(path), Path(root).resolve()
        if path.is_symlink() or not path.resolve().is_relative_to(root): raise ValueError()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode): raise ValueError()
            data = handle.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024: raise ValueError()
        result = json.loads(data)
        if not isinstance(result, dict): raise ValueError()
        return result
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        freshness.note_failure(health, "logs")
        return {}


def payload(workflow, runs_dir, task_id, cursor=None, *, activities=None):
    task_id = str(int(task_id))
    workflow = Path(workflow)
    health = {}
    ledger = metadata(workflow/'executions'/f'{task_id}.json', workflow, health)
    active = ledger.get('active')
    history = ledger.get('history') if isinstance(ledger.get('history'), list) else []
    row = active if isinstance(active, dict) else next((r for r in reversed(history) if isinstance(r, dict)), {})
    wid = row.get('workflow_id')
    empty = {'task_id': task_id, 'workflow_id': None, 'running': False, 'status': 'Unavailable',
             'elapsed_seconds': None, 'lines': [], 'truncated': False, 'read_health': health}
    if not isinstance(wid, str) or not SAFE.fullmatch(wid): return empty
    state = row.get('state') or row.get('outcome')
    if not isinstance(state,str): state = 'Unknown'
    running = state in ('active', 'launching', 'dispatch_pending')
    labels = {'active':'Running', 'launching':'Starting', 'dispatch_pending':'Starting',
              'awaiting_gate':'Review complete', 'completed':'Completed', 'stopped':'Stopped',
              'review_failed':'Review failed', 'cancelled':'Cancelled'}
    sources = []
    attempts = row.get('attempts') if isinstance(row.get('attempts'), list) else []
    for attempt in attempts:
        if not isinstance(attempt, dict): continue
        rid = attempt.get('run_id')
        if not isinstance(rid, str) or not SAFE.fullmatch(rid): continue
        provider = attempt.get('provider')
        if provider not in ('claude','codex'): continue
        at = attempt.get('invoked_at') or attempt.get('at')
        label = 'Claude' if provider == 'claude' else 'Codex'
        if runs_dir:
            record = metadata(Path(runs_dir)/(rid+'.json'), runs_dir, health)
            if str(record.get('task_id')) == task_id and record.get('run_id') == rid:
                sources.append((at, Path(runs_dir)/(rid+'.stream.jsonl'), Path(runs_dir), label, 'stream'))
        sources.append((at, workflow/'executions'/task_id/(rid+'.commands.log'), workflow, label, 'commands'))
    directory = workflow/'executions'/task_id
    # Validation creates its existing log before recording the completed result.
    if directory.is_dir() and not directory.is_symlink():
        try:
            with os.scandir(directory) as scan:
                entries = list(scan)
            for entry in entries:
                if not entry.name.startswith(wid+'-') or not entry.name.endswith('.log') or entry.name.endswith('.commands.log'): continue
                if not entry.is_file(follow_symlinks=False): continue
                at = dt.datetime.fromtimestamp(entry.stat(follow_symlinks=False).st_mtime, dt.timezone.utc).isoformat()
                sources.append((at,Path(entry.path),workflow,'Coordinator','suite'))
        except OSError: freshness.note_failure(health, "logs")
    sources.append((row.get('updated_at'),workflow/'executions'/f'{task_id}.{wid}.log',workflow,'Coordinator','worker'))
    sources.sort(key=lambda s: (execution_report._time_key(s[0]), 0 if s[4]=='stream' else 1, str(s[1])))
    # Cursors freeze source order and byte lengths, so appends cannot move a reader's anchor.
    by_key = {hashlib.sha256(str(s[1]).encode()).hexdigest()[:20]: s for s in sources}
    snapshot = []
    for key, source in by_key.items():
        try:
            resolved = readable_source(source[1], source[2], source[4])
            if resolved is None:
                freshness.note_failure(health, "logs")
                continue
            info = resolved.stat()
            if not stat.S_ISREG(info.st_mode):
                freshness.note_failure(health, "logs")
                continue
            snapshot.append([key, info.st_size, info.st_dev, info.st_ino])
        except FileNotFoundError:
            if source[4] == 'stream':
                freshness.note_failure(health, "logs")
        except OSError:
            freshness.note_failure(health, "logs")
    position = None
    direction = 'before'
    complete = not running
    if cursor:
        try:
            if len(cursor) > 100000: raise ValueError()
            token = json.loads(base64.urlsafe_b64decode(cursor))
            if token['workflow'] != wid: raise ValueError()
            position = int(token['position']); direction = token['direction']
            complete = token['complete']
            if type(complete) is not bool: raise ValueError()
            if position < 0 or direction not in ('before', 'after'): raise ValueError()
            snapshot = token['sources']
            if not isinstance(snapshot, list) or len(snapshot)>len(by_key): raise ValueError()
            if any(not isinstance(x,list) or len(x)!=4 or not isinstance(x[0],str)
                or x[0] not in by_key or any(type(v) is not int or v<0 for v in x[1:]) for x in snapshot): raise ValueError()
            if len({x[0] for x in snapshot}) != len(snapshot): raise ValueError()
            for key,size,device,inode in snapshot:
                source=by_key[key]
                resolved=readable_source(source[1],source[2],source[4])
                if resolved is None: raise ValueError()
                info=resolved.stat()
                if (info.st_dev,info.st_ino)!=(device,inode) or info.st_size<size: raise ValueError()
        except (ValueError, KeyError, TypeError, OSError, RecursionError):
            return {**empty, 'workflow_id': wid, 'reset': True}
    page = deque(maxlen=MAX_LINES)
    total = 0
    for key, size, device, inode in snapshot:
        at,path,root,label,kind = by_key[key]
        path = readable_source(path,root,kind)
        if path is None: continue
        renderer = task_follow.Source(path,label,kind,int(task_id),task_follow.Tail(path))
        for number,line in retained_lines(path,size,device,inode,complete,health=health):
            for index,text in enumerate(public_lines(renderer,line,health=health)):
                # Bound individual DOM rows too, without discarding long captured text.
                for part in range(0,max(1,len(text)),2000):
                    item={'source':label,'capture':kind,'text':text[part:part+2000],
                          'id':f'{key}:{number}:{index}:{part}', 'ordinal':total}
                    if (direction=='before' and (position is None or total<position)) or (
                        direction=='after' and total>=position and len(page)<MAX_LINES): page.append(item)
                    total+=1
    lines=list(page)
    first=lines[0]['ordinal'] if lines else 0
    last=lines[-1]['ordinal']+1 if lines else 0
    def token(position,direction):
        return base64.urlsafe_b64encode(json.dumps({'workflow':wid,'sources':snapshot,
            'position':position,'direction':direction,'complete':complete},separators=(',',':')).encode()).decode()
    older=token(first,'before') if first else None
    newer=token(last,'after') if last<total else None
    start=execution_report._time(row.get('started_at') or row.get('claimed_at'))
    end=execution_report._time(row.get('ended_at') or row.get('updated_at'))
    elapsed=max(0,int((end-start).total_seconds())) if start and end and not running else None
    activity = None
    if running and activities is not None:
        own = [run['activity'] for run in activities if str(run['run_id']).startswith(wid+'-')]
        activity = max(own, key=lambda item: (item['state'] == 'fresh', item['measured_at'] or item.get('quiet_since') or 0),
                       default=freshness.reading(None, 'recorder stream', None, freshness.LIVE_MAX_AGE, now=0))
        activity = freshness.activity_summary(activity)
    return {**empty,'workflow_id':wid,'running':running,'status':labels.get(state,state or 'Unknown'),
            'elapsed_seconds':elapsed,'lines':lines,'truncated':bool(older),'older':older,'newer':newer,
            'activity': activity,
            'notice': 'Some captured command output is no longer available.' if health else None}


def retained_lines(path, size, device, inode, complete, *, health=None):
    """Stream complete retained records; never follow a link or accept a caller-supplied path."""
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as handle:
            info=os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=(device,inode) or info.st_size<size:
                freshness.note_failure(health, "logs")
                return
            end=size
            while handle.tell()<end:
                offset=handle.tell()
                raw=handle.readline(end-offset)
                if not raw:
                    freshness.note_failure(health, "logs")
                    break
                if not raw.endswith(b'\n') and not complete: break
                yield offset,raw.removesuffix(b'\n').decode('utf-8','replace')
    except OSError:
        freshness.note_failure(health, "logs")


def public_lines(renderer, raw, *, health=None):
    """Full public message/tool output, retaining the existing private-channel filter."""
    if renderer.kind!='stream':
        if renderer.kind=='worker' and raw.lstrip().startswith('{'): return []
        return [raw]
    try:
        event=json.loads(raw)
        if not isinstance(event,dict):
            freshness.note_failure(health, "logs")
            return []
        if any(isinstance(p,dict) and p.get('channel') in ('analysis','reasoning')
               for p in (event,event.get('message'),event.get('item'))): return []
        fallback=renderer.render(raw)  # also updates command lifecycle state
        item=event.get('item') or {}
        if event.get('type')=='item.started' and item.get('type')=='command_execution':
            return ['$ '+str(item.get('command') or '')]
        if event.get('type')=='item.started' and item.get('type')=='web_search':
            return ['search '+str(item.get('query') or '')]
        if event.get('type')=='item.completed' and item.get('type')=='agent_message':
            return str(item.get('text') or '').splitlines()
        if event.get('type')=='item.completed' and item.get('type')=='command_execution':
            return ['$ '+str(item.get('command') or ''),*str(item.get('aggregated_output') or '').splitlines(),
                    'exit '+str(item.get('exit_code'))]
        if event.get('type') in ('assistant','user'):
            result=[]
            for block in (event.get('message') or {}).get('content') or []:
                if not isinstance(block,dict): continue
                if block.get('type')=='text': result.extend(str(block.get('text') or '').splitlines())
                elif block.get('type')=='tool_result': result.extend(task_follow._tool_text(block.get('content')).splitlines())
                elif block.get('type')=='tool_use': result.append(str(block.get('name'))+' '+json.dumps(block.get('input',{})))
            return result
        if event.get('type') in ('error','turn.failed'): return [str(event.get('message') or event.get('error') or 'Error')]
        return fallback
    except (ValueError, TypeError, AttributeError, RecursionError):
        freshness.note_failure(health, "logs")
        return []
