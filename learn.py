#!/usr/bin/env python3
"""
学びのページ（週ごとの学びと「できるようになったこと」）に入れるものを learnings.json に書く。
tasks.json は書かない。画面が learnings.json を読み、採用したものを tasks.json に持つ。

    python learn.py add --text "学び" [--ref "どの作業で"] [--url URL] [--date YYYY-MM-DD]
        セッションの中で竹島が「貯める」と答えた学びを足す。画面にはそのまま学びとして入る
    python learn.py context [--week YYYY-MM-DD]
        その週（月〜日。省略時は今週）の材料を出す：完了したタスク、その週の学び、
        前の4週に採用した「できるようになったこと」、その週に更新された Claude のメモリ
    python learn.py grow <候補の JSON ファイル> [--week YYYY-MM-DD]
        「できるようになったこと」の候補を足す。画面の受け箱に出て、竹島が選んで書き直す。
        JSON は [{"before": "先週まで", "after": "今週できたこと", "evidence": "根拠の出来事",
                  "source": {"type": "task|learning|slack|memory", "ref": "...", "url": "..."}}, ...]
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent
LEARN = ROOT / 'learnings.json'
TASKS = ROOT / 'tasks.json'
MEMORY = pathlib.Path.home() / '.claude' / 'projects' / 'c--Users-----' / 'memory'
JST = datetime.timezone(datetime.timedelta(hours=9))
KEEP = 1000


def load(path, empty):
    if not path.exists():
        return empty
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def save(doc):
    tmp = LEARN.with_suffix('.json.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='') as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, LEARN)


def today():
    return datetime.datetime.now(JST).date()


def monday(d):
    return d - datetime.timedelta(days=d.weekday())


def week_of(s):
    return monday(datetime.date.fromisoformat(s) if s else today())


def jst_date(iso):
    """tasks.json の UTC の時刻を JST の日付にする"""
    try:
        return datetime.datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone(JST).date()
    except (AttributeError, ValueError):
        return None


def new_id(prefix, *parts):
    h = hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()[:10]
    return f'{prefix}-{h}'


def push(doc, item):
    have = {x.get('id') for x in doc['items']}
    if item['id'] in have:
        return False
    doc['items'] = (doc['items'] + [item])[-KEEP:]
    return True


def cmd_add(a):
    text = a.text.strip()
    if not text:
        sys.exit('学びが空です')
    d = datetime.date.fromisoformat(a.date) if a.date else today()
    doc = load(LEARN, {'items': []})
    item = {'id': new_id('l', d.isoformat(), text), 'kind': 'learning', 'date': d.isoformat(), 'text': text,
            'source': {'type': 'claude', 'ref': (a.ref or '').strip(), 'url': (a.url or '').strip()}}
    added = push(doc, item)
    save(doc)
    json.dump({'added': text if added else '', 'week': monday(d).isoformat()}, sys.stdout, ensure_ascii=False)
    print()


def cmd_context(a):
    wk = week_of(a.week)
    end = wk + datetime.timedelta(days=6)
    inweek = lambda d: d is not None and wk <= d <= end
    board = load(TASKS, {})
    doc = load(LEARN, {'items': []})
    projects = {p['id']: p.get('name', '') for p in board.get('projects', [])}

    done = [{'project': projects.get(t.get('projectId'), ''), 'title': t.get('title', ''),
             'subtasks': [k.get('title', '') for k in t.get('subtasks', [])]}
            for t in board.get('tasks', [])
            if t.get('status') == 'done' and inweek(jst_date(t.get('completedAt') or ''))]

    learned, seen = [], set()
    for x in board.get('learnings', []) + [x for x in doc['items'] if x.get('kind') == 'learning']:
        try:
            d = datetime.date.fromisoformat(x.get('date', ''))
        except ValueError:
            continue
        if inweek(d) and x.get('text') and x['text'] not in seen:
            seen.add(x['text'])
            learned.append({'date': x['date'], 'text': x['text'], 'ref': (x.get('source') or {}).get('ref', '')})

    past_from = wk - datetime.timedelta(weeks=4)
    grown = [{'week': g.get('week', ''), 'text': g.get('text') or g.get('after', '')}
             for g in board.get('grown', []) if past_from.isoformat() <= g.get('week', '') < wk.isoformat()]

    memory = []
    for f in sorted(MEMORY.glob('*.md')):
        if f.name == 'MEMORY.md':
            continue
        d = datetime.datetime.fromtimestamp(f.stat().st_mtime, JST).date()
        if not inweek(d):
            continue
        head = f.read_text(encoding='utf-8')[:600]
        m = re.search(r'^description:\s*(.+)$', head, re.M)
        memory.append({'file': f.name, 'description': m.group(1).strip() if m else ''})

    json.dump({'week': wk.isoformat(), 'to': end.isoformat(), 'doneTasks': done, 'learnings': learned,
               'grownBefore': grown, 'memory': memory}, sys.stdout, ensure_ascii=False, indent=1)
    print()


def cmd_grow(a):
    wk = week_of(a.week)
    with open(a.file, encoding='utf-8') as fh:
        picks = [x for x in json.load(fh) if isinstance(x, dict) and str(x.get('after', '')).strip()]
    doc = load(LEARN, {'items': []})
    added = []
    for x in picks:
        after = str(x['after']).strip()
        s = x.get('source') if isinstance(x.get('source'), dict) else {}
        item = {'id': new_id('g', wk.isoformat(), after), 'kind': 'grown', 'week': wk.isoformat(),
                'before': str(x.get('before', '')).strip(), 'after': after,
                'evidence': str(x.get('evidence', '')).strip(),
                'source': {'type': s.get('type', ''), 'ref': s.get('ref', ''), 'url': s.get('url', '')}}
        if push(doc, item):
            added.append(after)
    save(doc)
    json.dump({'added': added, 'week': wk.isoformat()}, sys.stdout, ensure_ascii=False)
    print()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('add')
    p.add_argument('--text', required=True)
    p.add_argument('--ref')
    p.add_argument('--url')
    p.add_argument('--date')
    p = sub.add_parser('context')
    p.add_argument('--week')
    p = sub.add_parser('grow')
    p.add_argument('file')
    p.add_argument('--week')
    a = ap.parse_args()
    {'add': cmd_add, 'context': cmd_context, 'grow': cmd_grow}[a.cmd](a)


if __name__ == '__main__':
    main()
