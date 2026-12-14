#!/usr/bin/env python3
"""
hbk_removed.py: report the file versions present in an earlier copy of a backup but missing
from the current one (read-only). Only versions present in both copies are compared.

    python3 hbk_removed.py --before "/volume1/Hyper Backup/_cloud_original/MyNAS.hbk" \
        --after "/volume1/Hyper Backup/MyNAS.hbk"
"""
import argparse
import os
import re
import sqlite3
import time
import urllib.parse
from collections import Counter, defaultdict

DB = re.compile(r'^(\d+)\.db(\.\d+)?$')


def ro(p):
    c = sqlite3.connect('file:' + urllib.parse.quote(os.path.abspath(p)) + '?mode=ro&immutable=1', uri=True)
    c.text_factory = bytes
    return c


def version_dbs(root):
    out = defaultdict(dict)
    base = os.path.join(root, 'Config', '@Share')
    for share in os.listdir(base):
        d = os.path.join(base, share)
        if os.path.isdir(d):
            for f in os.listdir(d):
                m = DB.match(f)
                if m:
                    out[share][int(m.group(1))] = os.path.join(d, f)
    return out


def version_times(root):
    d = os.path.join(root, 'Config')
    for f in os.listdir(d):
        if re.match(r'^version_info\.db(\.\d+)?$', f):
            c = ro(os.path.join(d, f))
            t = dict(c.execute('select id, timestamp from version_info'))
            c.close()
            return t
    return {}


def day(ts):
    return time.strftime('%Y-%m-%d', time.localtime(ts)) if ts else '?'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--before', required=True)
    ap.add_argument('--after', required=True)
    a = ap.parse_args()
    A, B = version_dbs(a.before), version_dbs(a.after)
    times = version_times(a.after)
    times.update({k: v for k, v in version_times(a.before).items() if k not in times})

    per_share = {}
    samples = []
    skipped = []
    for share in sorted(A):
        common = sorted(set(A[share]) & set(B.get(share, {})))
        if not common:
            continue
        latest_b = max(B[share])
        files = {}
        rows = 0
        for v in common:
            try:
                ca, cb = ro(A[share][v]), ro(B[share][v])
                q = 'select name_id_v2, size, status, mode, file_name from version_list'
                have = set(r[0] for r in cb.execute('select name_id_v2 from version_list'))
                rows_a = ca.execute(q).fetchall()
            except sqlite3.DatabaseError as e:
                skipped.append((share, v, str(e)))
                continue
            for nid, size, stt, mode, fname in rows_a:
                if nid in have:
                    continue
                rows += 1
                f = files.setdefault(nid, [v, v, size, set(), mode])
                f[0], f[1] = min(f[0], v), max(f[1], v)
                f[3].add(stt.decode() if isinstance(stt, bytes) else str(stt))
                if len(samples) < 40:
                    samples.append((share, v, day(times.get(v)), size, stt, fname))
            ca.close()
            cb.close()
        if rows:
            in_latest = sum(1 for f in files.values() if f[1] == latest_b)
            per_share[share] = (len(files), rows, files, in_latest, latest_b)

    total_files = sum(x[0] for x in per_share.values())
    total_rows = sum(x[1] for x in per_share.values())
    print('Removed: %d file versions (%d distinct files) across %d shares\n' % (total_rows, total_files, len(per_share)))
    for share, (nfiles, rows, files, in_latest, latest_b) in sorted(per_share.items()):
        first = min(f[0] for f in files.values())
        last = max(f[1] for f in files.values())
        sizes = [f[2] or 0 for f in files.values()]
        print('%s: %d files, %d versions removed; versions %d (%s) to %d (%s); sizes up to %.1f MB, %.1f MB in total' % (
            share, nfiles, rows, first, day(times.get(first)), last, day(times.get(last)),
            max(sizes) / 1e6, sum(sizes) / 1e6))
        print('   files whose newest backed-up copy was removed (latest version %d): %d' % (latest_b, in_latest))
        print('   statuses: %s' % dict(Counter(s for f in files.values() for s in f[3])))
    if skipped:
        print('\nversion databases that could not be read (skipped): %d, first %s' % (len(skipped), skipped[:3]))
    print('\nFirst removed rows (share, version, date, size, status, stored name):')
    for s in samples:
        print('   %s' % (s,))


if __name__ == '__main__':
    main()
