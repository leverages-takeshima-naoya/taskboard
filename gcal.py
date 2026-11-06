"""
Google カレンダーを画面から直接操作するための窓口。server.py が /api/cal/* で呼ぶ。

会議を作る・変える・消す、出欠を返す、詳細を見る、会議室と参加者の空きを調べる。
認証は gcloud の ADC（calendar スコープが要る）。カレンダーは primary だけを触る。

書いたあとは、その場で予定を取り直して calendar.json に入れる（calendar_sync.py の ingest を通す）。
calendar.json の形と、タスクの予定とのつなぎ（links）の扱いを ingest 1か所にまとめておくため。

タスクの予定（説明に taskboard: の目印があるもの）も、ここで書く（push）。何を書くかは calendar_sync.plan_ops() が決める。
server.py が tasks.json の保存のたびと3分ごとに sync() を回す。前は Claude の同期（taskboard-calendar）の仕事だった。
"""
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import uuid

import calendar_sync

ROOT = pathlib.Path(__file__).resolve().parent
ROOMS = ROOT / 'rooms.json'   # 本社24階の会議室の一覧。社内の情報なのでリポジトリに載せない（.gitignore）
JST = calendar_sync.JST
TZ = 'Asia/Tokyo'
BASE = 'https://www.googleapis.com/calendar/v3'
EVENTS = BASE + '/calendars/primary/events'

_tok = {'v': '', 'at': 0.0}
_lock = threading.Lock()          # calendar.json に書くのは1度に1つ
_people = {'v': None, 'at': 0.0}


class CalError(Exception):
    pass


def _python():
    """gcloud に渡す Python。サーバーは pythonw で動くことがあるので、隣の python.exe を選ぶ"""
    exe = pathlib.Path(sys.executable)
    p = exe.with_name('python.exe')
    return str(p) if exe.name.lower() == 'pythonw.exe' and p.exists() else sys.executable


def token():
    # 1時間で切れるので、50分は使い回す（毎回 gcloud を呼ぶと1〜2秒かかる）
    if _tok['v'] and time.time() - _tok['at'] < 50 * 60:
        return _tok['v']
    env = dict(os.environ, CLOUDSDK_PYTHON=_python())
    exe = shutil.which('gcloud') or 'gcloud'
    kw = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    p = subprocess.run([exe, 'auth', 'application-default', 'print-access-token'],
                       capture_output=True, text=True, env=env, **kw)
    tok = (p.stdout or '').strip().splitlines()[-1:] or ['']
    if p.returncode != 0 or len(tok[0]) < 50:
        raise CalError('Google の認証が切れています。calendar の権限付きで gcloud auth application-default login をやり直してください')
    _tok.update(v=tok[0], at=time.time())
    return tok[0]


def warm():
    try:
        token()
        people()   # 参加者の名前を引けるように、候補も先に集めておく
    except CalError:
        pass


def api(url, body=None, method='GET', query=None):
    if query:
        url += '?' + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={'Authorization': 'Bearer ' + token(), 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get('error', {}).get('message', '')
        except (ValueError, AttributeError):
            msg = ''
        if e.code == 401:
            _tok['v'] = ''
            raise CalError('Google の認証が切れています。もう一度試すか、gcloud auth application-default login をやり直してください')
        if e.code == 403 and 'scope' in msg.lower():
            raise CalError('gcloud の認証に calendar の権限がありません。calendar を含めてログインし直してください')
        if e.code == 404:
            raise CalError('予定が見つかりません。カレンダーで消されたのかもしれません')
        raise CalError(f'Google カレンダーがエラーを返しました（{e.code}）{msg}')
    except urllib.error.URLError as e:
        raise CalError(f'Google カレンダーにつながりません（{e.reason}）')


# --- 会議室・参加者 ---------------------------------------------------------

def rooms():
    try:
        return json.loads(ROOMS.read_text(encoding='utf-8')).get('rooms', [])
    except (OSError, ValueError):
        return []


def is_room(email):
    return email.endswith('@resource.calendar.google.com')


def people():
    """参加者の候補。この半年の予定に一緒に入っていた人を、回数の多い順に。1時間は使い回す"""
    if _people['v'] is not None and time.time() - _people['at'] < 3600:
        return _people['v']
    now = datetime.datetime.now(JST)
    cnt, names = {}, {}
    for e in list_events(now - datetime.timedelta(days=180), now + datetime.timedelta(days=60),
                         fields='nextPageToken,items(attendees(email,displayName,self,resource))'):
        for a in e.get('attendees') or []:
            em = a.get('email', '')
            if a.get('self') or a.get('resource') or is_room(em) or not em:
                continue
            cnt[em] = cnt.get(em, 0) + 1
            if a.get('displayName'):
                names[em] = a['displayName']
    out = [{'email': em, 'name': names.get(em, ''), 'n': n} for em, n in sorted(cnt.items(), key=lambda x: -x[1])][:400]
    _people.update(v=out, at=time.time())
    return out


def freebusy(date, start, end, emails, except_id=None):
    """date の start〜end に、各カレンダー（会議室・人）が埋まっているか。
       except_id の予定（いま編集している会議）と重なっているだけなら空きとみなす"""
    t0, t1 = _dt(date, start), _dt(date, end)
    mine = None
    if except_id:
        try:
            mine = get(except_id)
        except CalError:
            mine = None
    out = {}
    emails = [e for e in dict.fromkeys(emails) if e]
    for i in range(0, len(emails), 20):    # 1回に20件まで（超えると tooManyCalendarsRequested）
        r = api(BASE + '/freeBusy', {'timeMin': t0, 'timeMax': t1, 'timeZone': TZ,
                                     'items': [{'id': e} for e in emails[i:i + 20]]}, 'POST')
        for em, v in (r.get('calendars') or {}).items():
            if v.get('errors'):
                out[em] = 'unknown'
                continue
            busy = v.get('busy') or []
            if mine and busy and _in_event(em, mine):
                # 自分の会議に入っている人・部屋は、その会議の時間ぶんを除いて見る
                ms, me = mine['start'].get('dateTime'), mine['end'].get('dateTime')
                busy = [b for b in busy if not (_same(b['start'], ms) and _same(b['end'], me))]
            out[em] = 'busy' if busy else 'free'
    return out


def _in_event(email, e):
    return any(a.get('email') == email for a in e.get('attendees') or [])


def _same(a, b):
    try:
        return datetime.datetime.fromisoformat(a.replace('Z', '+00:00')) == datetime.datetime.fromisoformat(b.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        return False


# --- 予定 ------------------------------------------------------------------

def _dt(date, hm):
    return f'{date}T{hm}:00+09:00'


def list_events(t0, t1, fields=None):
    out, page = [], None
    while True:
        q = {'timeMin': t0.isoformat(), 'timeMax': t1.isoformat(), 'singleEvents': 'true', 'orderBy': 'startTime',
             'maxResults': 2500, 'timeZone': TZ}
        if fields:
            q['fields'] = fields
        if page:
            q['pageToken'] = page
        r = api(EVENTS, query=q)
        out.extend(r.get('items') or [])
        page = r.get('nextPageToken')
        if not page:
            return out


def get(eid):
    return api(EVENTS + '/' + urllib.parse.quote(eid, safe=''))


def detail(eid):
    """画面の詳細表示に要るものだけにして返す"""
    e = get(eid)
    names = {r['id']: r for r in rooms()}
    known = {p['email']: p['name'] for p in (_people['v'] or []) if p['name']}   # Google は社内の人の名前を返さないことが多い
    s, all_day = calendar_sync.parse_when(e['start'])
    en, _ = calendar_sync.parse_when(e['end'])
    meet = e.get('hangoutLink') or ''
    for ep in (e.get('conferenceData') or {}).get('entryPoints') or []:
        if ep.get('entryPointType') == 'video' and not meet:
            meet = ep.get('uri', '')
    atts, room_list = [], []
    for a in e.get('attendees') or []:
        em = a.get('email', '')
        if a.get('resource') or is_room(em):
            r = names.get(em)
            room_list.append({'email': em, 'name': (r or {}).get('name') or a.get('displayName') or em,
                              'cap': (r or {}).get('cap'), 'resp': a.get('responseStatus')})
            continue
        atts.append({'email': em, 'name': a.get('displayName') or known.get(em, ''), 'resp': a.get('responseStatus'),
                     'self': bool(a.get('self')), 'organizer': bool(a.get('organizer')), 'optional': bool(a.get('optional'))})
    org = e.get('organizer') or {}
    me = next((a for a in atts if a['self']), None)
    return {
        'id': e['id'], 'title': e.get('summary', ''), 'description': e.get('description', ''),
        'location': e.get('location', ''), 'allDay': all_day,
        'date': s.strftime('%Y-%m-%d'), 'start': s.strftime('%H:%M'), 'end': en.strftime('%H:%M'),
        'endDate': en.strftime('%Y-%m-%d'),
        'meet': meet, 'htmlLink': e.get('htmlLink', ''),
        'organizer': {'email': org.get('email', ''), 'name': org.get('displayName') or known.get(org.get('email', ''), ''), 'self': bool(org.get('self'))},
        'own': bool(org.get('self')),
        'canEdit': bool(org.get('self')) or bool(e.get('guestsCanModify')),
        'myResp': me['resp'] if me else ('accepted' if org.get('self') else None),
        'colorId': e.get('colorId') or '',
        'attendees': atts, 'rooms': room_list,
        'recurring': bool(e.get('recurringEventId')),
        'task': calendar_sync.MARK in (e.get('description') or ''),
    }


def _attendees(want, rooms_want, old=None):
    """参加者の並びを作る。前からいた人の出欠は残す"""
    prev = {a.get('email'): a for a in (old or [])}
    out = []
    for em in want + rooms_want:
        a = dict(prev.get(em) or {'email': em})
        if em in rooms_want:
            a['resource'] = True
        out.append(a)
    # 自分（主催者として入っている行）は残す。消すと自分の出欠が消える
    for a in old or []:
        if a.get('self') and a.get('email') not in want:
            out.insert(0, a)
    return out


def _clean_emails(v):
    out = []
    for em in v or []:
        em = str(em).strip().lower()
        if '@' in em and ' ' not in em and em not in out:
            out.append(em)
    return out


def create(b):
    want, room = _clean_emails(b.get('attendees')), _clean_emails(b.get('rooms'))
    body = {'summary': str(b.get('title') or '（無題）'), 'description': str(b.get('description') or ''),
            'start': {'dateTime': _dt(b['date'], b['start']), 'timeZone': TZ},
            'end': {'dateTime': _dt(b['date'], b['end']), 'timeZone': TZ}}
    if want or room:
        body['attendees'] = _attendees(want, room)
    if b.get('meet'):
        body['conferenceData'] = {'createRequest': {'requestId': uuid.uuid4().hex,
                                                    'conferenceSolutionKey': {'type': 'hangoutsMeet'}}}
    if b.get('colorId'):
        body['colorId'] = str(b['colorId'])
    e = api(EVENTS, body, 'POST', {'sendUpdates': 'all' if b.get('notify') else 'none', 'conferenceDataVersion': 1})
    refresh([b['date']])
    return {'id': e['id']}


def update(b):
    eid = b['id']
    old = get(eid)
    if calendar_sync.MARK in (old.get('description') or ''):
        raise CalError('タスクの予定はボードの週ビューで動かしてください')
    # 色は自分のカレンダーでの見え方なので、誰の会議でも変えられる。
    # それ以外は、主催者か「ゲストによる変更」を許された会議だけ（API は受け付けても反映されないことがある）
    can = bool((old.get('organizer') or {}).get('self')) or bool(old.get('guestsCanModify'))
    if not can and any(k in b for k in ('title', 'description', 'date', 'attendees', 'rooms', 'meet')):
        raise CalError('主催者が予定の変更を許可していないので、時刻や参加者は変えられません')
    body = {}
    if 'colorId' in b:
        body['colorId'] = str(b['colorId']) if b['colorId'] else None   # 空なら既定の色に戻す
    if 'title' in b:
        body['summary'] = str(b['title'] or '（無題）')
    if 'description' in b:
        body['description'] = str(b['description'] or '')
    if b.get('date') and b.get('start') and b.get('end'):
        body['start'] = {'dateTime': _dt(b['date'], b['start']), 'timeZone': TZ}
        body['end'] = {'dateTime': _dt(b['date'], b['end']), 'timeZone': TZ}
    if 'attendees' in b or 'rooms' in b:
        cur = old.get('attendees') or []
        want = _clean_emails(b['attendees']) if 'attendees' in b else \
            [a['email'] for a in cur if not (a.get('resource') or is_room(a.get('email', ''))) and not a.get('self')]
        room = _clean_emails(b['rooms']) if 'rooms' in b else \
            [a['email'] for a in cur if a.get('resource') or is_room(a.get('email', ''))]
        body['attendees'] = _attendees(want, room, cur)
    q = {'sendUpdates': 'all' if b.get('notify') else 'none', 'conferenceDataVersion': 1}
    if 'meet' in b:
        has = bool(old.get('hangoutLink') or old.get('conferenceData'))
        if b['meet'] and not has:
            body['conferenceData'] = {'createRequest': {'requestId': uuid.uuid4().hex,
                                                        'conferenceSolutionKey': {'type': 'hangoutsMeet'}}}
        elif not b['meet'] and has:
            body['conferenceData'] = None
    api(EVENTS + '/' + urllib.parse.quote(eid, safe=''), body, 'PATCH', q)
    s, _ = calendar_sync.parse_when(old['start'])
    refresh([s.strftime('%Y-%m-%d')] + ([b['date']] if b.get('date') else []))
    return {'id': eid}


def delete(b):
    eid = b['id']
    old = get(eid)
    if calendar_sync.MARK in (old.get('description') or ''):
        raise CalError('タスクの予定はボードの週ビューで外してください')
    api(EVENTS + '/' + urllib.parse.quote(eid, safe=''), method='DELETE',
        query={'sendUpdates': 'all' if b.get('notify') else 'none'})
    s, _ = calendar_sync.parse_when(old['start'])
    refresh([s.strftime('%Y-%m-%d')])
    return {'id': eid}


def rsvp(b):
    """出欠を返す。主催者には Google が出欠の変化として見せるので、メールは送らない"""
    resp = b.get('response')
    if resp not in ('accepted', 'tentative', 'declined'):
        raise CalError('出欠は accepted / tentative / declined のどれかです')
    old = get(b['id'])
    atts = old.get('attendees') or []
    me = next((a for a in atts if a.get('self')), None)
    if not me:
        raise CalError('この会議の参加者に自分が入っていません')
    me['responseStatus'] = resp
    api(EVENTS + '/' + urllib.parse.quote(b['id'], safe=''), {'attendees': atts}, 'PATCH', {'sendUpdates': 'none'})
    s, _ = calendar_sync.parse_when(old['start'])
    refresh([s.strftime('%Y-%m-%d')])
    return {'id': b['id'], 'response': resp}


# --- calendar.json への取り込み ----------------------------------------------

def _sunday(d):
    return d - datetime.timedelta(days=(d.weekday() + 1) % 7)


def refresh(dates=()):
    """今週・来週と、触った日の週を取り直して calendar.json に入れる"""
    today = datetime.datetime.now(JST).date()
    s0 = _sunday(today)
    ranges = [(s0, s0 + datetime.timedelta(days=13))]
    for d in dates:
        try:
            w = _sunday(datetime.date.fromisoformat(d))
        except (TypeError, ValueError):
            continue
        if not any(f <= w <= t for f, t in ranges):
            ranges.append((w, w + datetime.timedelta(days=6)))
    raw = []
    for f, t in ranges:
        t0 = datetime.datetime.combine(f, datetime.time(), JST)
        t1 = datetime.datetime.combine(t + datetime.timedelta(days=1), datetime.time(), JST)
        raw.extend(list_events(t0, t1))
    with _lock:
        fd, path = tempfile.mkstemp(suffix='.json', prefix='gcal-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(raw, fh, ensure_ascii=False)
            a = types.SimpleNamespace(files=[path], date_from=None, date_to=None,
                                      ranges=[f'{f.isoformat()}:{t.isoformat()}' for f, t in ranges])
            calendar_sync.cmd_ingest(a)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


# --- タスクの予定をカレンダーへ（前は Claude の同期 taskboard-calendar の仕事） ----------------
# 何を作る・動かす・消すかは calendar_sync.plan_ops() が決める。ここはその通りに API を叩いて記録するだけ。
# 1件終わるたびに link / unlink を書く。途中で落ちても、作った予定がボードとつながらずに二重になるのを防ぐため

_push_lock = threading.Lock()    # タスクの予定を書くのは1度に1本（同じ予定を二重に作らない）
state = {'ok': True, 'error': '', 'at': '', 'ops': 0}


def _link(tid, eid, date, start, end, title):
    with _lock:
        calendar_sync.cmd_link(types.SimpleNamespace(taskId=tid, eventId=eid, date=date, start=start, end=end, title=title))


def _unlink(tid):
    with _lock:
        calendar_sync.cmd_unlink(types.SimpleNamespace(taskId=tid))


def _create_task_event(op):
    body = {'summary': op['title'], 'description': op['description'],
            'start': {'dateTime': op['startTime'], 'timeZone': TZ}, 'end': {'dateTime': op['endTime'], 'timeZone': TZ},
            'colorId': '3', 'transparency': 'opaque'}
    e = api(EVENTS, body, 'POST', {'sendUpdates': 'none'})
    _link(op['taskId'], e['id'], op['date'], op['start'], op['end'], op['title'])


def push():
    """plan の ops をカレンダーに書く。返すのは処理した件数"""
    n = 0
    for op in calendar_sync.plan_ops():
        url = EVENTS + '/' + urllib.parse.quote(op.get('eventId', ''), safe='')
        try:
            if op['op'] == 'create':
                _create_task_event(op)
            elif op['op'] == 'update':
                api(url, {'summary': op['title'], 'start': {'dateTime': op['startTime'], 'timeZone': TZ},
                          'end': {'dateTime': op['endTime'], 'timeZone': TZ}}, 'PATCH', {'sendUpdates': 'none'})
                _link(op['taskId'], op['eventId'], op['date'], op['start'], op['end'], op['title'])
            elif op['op'] == 'delete':
                api(url, method='DELETE', query={'sendUpdates': 'none'})
                _unlink(op['taskId'])
            elif op['op'] == 'move_event':
                # ボードで動かした自分だけの予定（前の仕組みの残り）。時刻だけ変える。記録は次の取り込みで
                api(url, {'start': {'dateTime': op['startTime'], 'timeZone': TZ},
                          'end': {'dateTime': op['endTime'], 'timeZone': TZ}}, 'PATCH', {'sendUpdates': 'none'})
        except CalError as e:
            if '見つかりません' not in str(e):
                raise
            # カレンダーで消されていた。update なら作り直し、delete ならもう消えているので記録だけ外す
            if op['op'] == 'update':
                _create_task_event(op)
            elif op['op'] == 'delete':
                _unlink(op['taskId'])
        n += 1
    return n


def sync(dates=()):
    """タスクの予定を書いてから、カレンダーを取り直す。失敗は state に残して画面に見せる"""
    if not _push_lock.acquire(blocking=False):
        return state       # もう走っている。そちらに任せる
    try:
        n = push()
        refresh(dates)
        state.update(ok=True, error='', ops=n)
    except CalError as e:
        state.update(ok=False, error=str(e))
    except Exception as e:    # 定期の同期を止めないため、何が起きても記録して続ける
        state.update(ok=False, error=f'{type(e).__name__}: {e}')
    finally:
        state['at'] = datetime.datetime.now(JST).isoformat(timespec='seconds')
        _push_lock.release()
    return state


_kick = threading.Event()
EVERY = 3 * 60     # Google カレンダー側の変更を取り込む間隔（秒）


def kick():
    """tasks.json が保存されたら呼ぶ。少し待ってから同期する（続けて保存されたらまとめる）"""
    _kick.set()


def loop():
    """server.py が裏で回す。保存されたら3秒後に、何も無くても3分ごとに同期する"""
    warm()
    last = 0.0
    while True:
        hit = _kick.wait(timeout=5)
        if hit:
            time.sleep(3)
            _kick.clear()
        if hit or time.time() - last >= EVERY:
            sync()
            last = time.time()


# --- server.py から呼ぶ入口 ---------------------------------------------------

def handle_get(path, q):
    if path == '/api/cal/event':
        return detail(q.get('id', ''))
    if path == '/api/cal/status':
        return dict(state)
    if path == '/api/cal/rooms':
        return {'rooms': rooms()}
    if path == '/api/cal/people':
        return {'people': people()}
    raise CalError('not found')


def handle_post(path, b):
    if path == '/api/cal/create':
        return create(b)
    if path == '/api/cal/update':
        return update(b)
    if path == '/api/cal/delete':
        return delete(b)
    if path == '/api/cal/rsvp':
        return rsvp(b)
    if path == '/api/cal/freebusy':
        return {'busy': freebusy(b['date'], b['start'], b['end'], b.get('emails') or [], b.get('exceptId'))}
    if path == '/api/cal/refresh':
        refresh(b.get('dates') or [])
        return {}
    if path == '/api/cal/sync':
        return dict(sync(b.get('dates') or []))
    raise CalError('not found')
