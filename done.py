#!/usr/bin/env python3
"""
Claude のセッションで竹島から「完了」をもらったタスクを、taskboard で完了にする。
tasks.json は直接書かない。開いている画面が自分の内容で保存し直し、上書きしてしまうため。
done.json に書き、画面がフォーカスのたびと5分ごとに読んで完了にする。

    python done.py find <言葉 ...>
        未完了のタスクとサブタスクから、タイトルに言葉をすべて含むものを出す。
        inbox に残っていて、まだプロジェクトに移していないものも出す（これは完了にできない）
    python done.py add <taskId> [subId]
        done.json に足す。subId を付けるとサブタスクだけを完了にする
"""
import argparse
import datetime
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
TASKS = ROOT / 'tasks.json'
DONE = ROOT / 'done.json'
KEEP = 200


def load(path, empty):
    if not path.exists():
        return empty
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def save(doc):
    tmp = DONE.with_suffix('.json.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='') as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, DONE)


def cmd_find(a):
    board = load(TASKS, {})
    words = [w.lower() for w in a.words]
    hit = lambda s: all(w in s.lower() for w in words)
    projects = {p['id']: p.get('name', '') for p in board.get('projects', [])}
    out = []
    for t in board.get('tasks', []):
        if t.get('status') == 'done':
            continue
        if hit(t.get('title', '')):
            out.append({'taskId': t['id'], 'project': projects.get(t.get('projectId'), ''), 'title': t['title']})
        for k in t.get('subtasks', []):
            if not k.get('done') and hit(k.get('title', '')):
                out.append({'taskId': t['id'], 'subId': k['id'], 'project': projects.get(t.get('projectId'), ''),
                            'title': f"{t['title']} › {k['title']}"})
    for x in board.get('inbox', []):
        if hit(x.get('title', '')):
            out.append({'inbox': x.get('id'), 'title': x['title'], 'note': 'inbox のまま。先に画面で移す'})
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()


def cmd_add(a):
    board = load(TASKS, {})
    t = next((x for x in board.get('tasks', []) if x.get('id') == a.task), None)
    if t is None:
        sys.exit(f'タスクが無い: {a.task}')
    title = t.get('title', '')
    if a.sub:
        k = next((x for x in t.get('subtasks', []) if x.get('id') == a.sub), None)
        if k is None:
            sys.exit(f'サブタスクが無い: {a.sub}')
        title = f"{title} › {k.get('title', '')}"
    doc = load(DONE, {'items': []})
    now = datetime.datetime.now(datetime.timezone.utc)
    item = {'id': f"d-{int(now.timestamp() * 1000)}", 'taskId': a.task, 'title': title,
            'at': now.isoformat().replace('+00:00', 'Z')}
    if a.sub:
        item['subId'] = a.sub
    doc['items'] = (doc.get('items', []) + [item])[-KEEP:]
    save(doc)
    json.dump({'added': title}, sys.stdout, ensure_ascii=False)
    print()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('find')
    p.add_argument('words', nargs='+')
    p = sub.add_parser('add')
    p.add_argument('task')
    p.add_argument('sub', nargs='?')
    a = ap.parse_args()
    {'find': cmd_find, 'add': cmd_add}[a.cmd](a)


if __name__ == '__main__':
    main()
