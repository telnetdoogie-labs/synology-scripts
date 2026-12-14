#!/usr/bin/env python3
"""
hbk_targetinfo.py: show or reset a target's status row (Config/target_info.db).

  python3 hbk_targetinfo.py --hbk "/volume1/Hyper Backup/MyNAS.hbk"                # show
  python3 hbk_targetinfo.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" --ready        # reset (stop Vault first)

--ready sets the idle values a native target has (status 'ready', pid -1, pcmd '', save_pid -1,
save_pcmd 'empty'). An empty file_chunk_index_size is filled from the file-chunk index sizes.
"""
import argparse
import os
import re
import sqlite3
import sys

WIN = 8388608


def stream_sizes(root):
    out = []
    for n in range(1, 9):
        d = os.path.join(root, 'Config', 'file_chunk%d.index' % n)
        size = 0
        if os.path.isdir(d):
            wins = [int(m.group(1)) for f in os.listdir(d) for m in [re.match(r'^(\d+)\.idx$', f)] if m]
            if wins:
                last = max(wins)
                size = last * WIN + os.path.getsize(os.path.join(d, '%d.idx' % last))
        out.append('%d:%d,' % (n, size))
    return ''.join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--hbk', required=True)
    ap.add_argument('--ready', action='store_true')
    a = ap.parse_args()
    p = os.path.join(a.hbk, 'Config', 'target_info.db')
    c = sqlite3.connect(p)
    cols = [r[1] for r in c.execute('pragma table_info(target_info)')]
    row = dict(zip(cols, c.execute('select * from target_info').fetchone()))
    calc = stream_sizes(a.hbk)
    print('target_info: %s' % row)
    print('file-chunk index sizes from the files: %s (%s)' % (
        calc, 'same as recorded' if calc == row.get('file_chunk_index_size') else 'recorded value differs'))
    if not a.ready:
        return 0
    new = {'status': 'ready', 'pid': -1, 'pcmd': '', 'save_pid': -1, 'save_pcmd': 'empty'}
    if not row.get('file_chunk_index_size'):
        new['file_chunk_index_size'] = calc
    c.execute('update target_info set %s' % ', '.join('"%s" = ?' % k for k in new), list(new.values()))
    c.commit()
    print('now: %s' % dict(zip(cols, c.execute('select * from target_info').fetchone())))
    c.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
