#!/usr/bin/env python3
"""
hbk_repair.py: repair a native .hbk whose version deletion keeps failing on file versions
that point at lost chunks. Needs hbk_convert.py in the same folder. Stop Vault first.

  python3 hbk_repair.py --hbk "/volume1/Hyper Backup/MyNAS.hbk" \
      --safety "/volume1/Hyper Backup/_old/MyNAS_before_repair.hbk"        # report only
  python3 hbk_repair.py ... --apply                                         # repair

1. every main file that differs from its _dup copy gets the _dup contents back
   (the state from before the unfinished deletion);
2. file versions whose chunk list points at empty chunk-index slots are removed from
   every version list, and their file records cleared in both copies;
3. the Guard is regenerated. The pending deletion itself is left for Vault to finish.

With --free-missing, chunk-index entries that point at a missing bucket are freed when
nothing uses them (count 0 and cite 0); if any of them is still in use, none is freed.
Without --apply it only reports them.
"""
import argparse
import hashlib
import os
import shutil
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hbk_convert as C  # noqa: E402


def digest(p):
    h = hashlib.sha1()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def differing_pairs(root):
    out = []
    for dp, _, fns in os.walk(root):
        for fn in fns:
            if fn.endswith('_dup'):
                dup = os.path.join(dp, fn)
                main = dup[:-4]
                if os.path.exists(main) and (os.path.getsize(main) != os.path.getsize(dup) or digest(main) != digest(dup)):
                    out.append((main, dup))
    return sorted(out)


def missing_bucket_entries(root):
    """Chunk-index entries of type 0 whose bucket (Pool/0/<dir>/<n>.bucket and .index) is gone.
    Returns (offset, bucket) of those nothing uses (count 0 and cite 0), and
    (offset, bucket, count, cite) of those still in use."""
    pool = os.path.join(root, 'Pool', '0')
    buckets = set()
    for d in os.listdir(pool):
        if d.isdigit():
            fs = set(os.listdir(os.path.join(pool, d)))
            for f in fs:
                if f.endswith('.bucket') and f[:-7].isdigit() and f[:-7] + '.index' in fs:
                    buckets.add(int(d) * C.BUCKETS_PER_DIR + int(f[:-7]))
    cdir = os.path.join(root, 'Pool', 'chunk_index')
    files = sorted(int(f[:-4]) for f in os.listdir(cdir) if f.endswith('.idx') and f[:-4].isdigit())
    ent = struct.Struct('>BIIQqI')  # type, bucket, position, cite, count, crc32: 29 bytes
    free, used = [], []
    prev, carry = None, b''
    for n in files:
        with open(os.path.join(cdir, '%d.idx' % n), 'rb') as f:
            w = f.read()
        base = n * C.WIN_SIZE
        if prev == n - 1 and carry:
            buf, off0 = carry + w, base - len(carry)
        else:
            first = (C.HDR_CI - base) % 29 if base else C.HDR_CI
            buf, off0 = w[first:], base + first
        usable = len(buf) - len(buf) % 29
        for i, (t, bid, pos, cite, count, _crc) in enumerate(ent.iter_unpack(memoryview(buf)[:usable])):
            if t == 0 and (bid or pos) and bid not in buckets:
                if count == 0 and cite == 0:
                    free.append((off0 + i * 29, bid))
                else:
                    used.append((off0 + i * 29, bid, count, cite))
        carry = buf[usable:] if len(w) == C.WIN_SIZE else b''
        prev = n
    return free, used


def report_missing(free, used, log):
    log('   entries pointing at a missing bucket: %d unused, %d in use; buckets %s' % (
        len(free), len(used), sorted({b for _, b in free} | {u[1] for u in used})))
    for off, bid, count, cite in used[:10]:
        log('   IN USE: offset %d, bucket %d, count %d, cite %d' % (off, bid, count, cite))


def free_missing(root, log):
    """Zero every unused chunk-index entry that points at a missing bucket, unless any such
    entry is still in use. Returns True when none is left."""
    free, used = missing_bucket_entries(root)
    report_missing(free, used, log)
    if used:
        log('   nothing freed: some of these entries are still in use')
        return False
    wc = C.WinFiles(os.path.join(root, 'Pool', 'chunk_index'))
    for off, _ in free:
        wc.write(off, bytes(29))
    wc.flush()
    left, used = missing_bucket_entries(root)
    log('   freed %d; left %d' % (len(free), len(left) + len(used)))
    return not left and not used


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--hbk', required=True)
    ap.add_argument('--safety', required=True, help='a full copy of the .hbk made before the repair')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--skip-drop', action='store_true', help='skip step 2 (already done)')
    ap.add_argument('--cands', action='store_true', help='add a candidate row for every file name (step 2b)')
    ap.add_argument('--fix-counts', action='append', default=[], help='Guard/detect folder of a check on this target (step 2c)')
    ap.add_argument('--free-missing', action='store_true',
                    help='free chunk-index entries that point at a missing bucket, if nothing uses them (step 2e)')
    a = ap.parse_args()
    H = a.hbk
    log = print

    if not os.path.isdir(os.path.join(a.safety, 'Pool', 'chunk_index')):
        sys.exit('ERROR: no safety copy at %s; make it first (cp -r --reflink=always)' % a.safety)
    if os.path.samefile(a.safety, H):
        sys.exit('ERROR: --safety is the same folder as --hbk')

    import json
    state = json.load(open(os.path.join(H, 'Guard', 'config.json'))).get('state')
    pairs = differing_pairs(H)
    log('Guard state: %s' % state)
    log('== 1. main files that differ from their _dup copy: %d' % len(pairs))
    for m, _ in pairs:
        log('   %s' % os.path.relpath(m, H))
    if pairs and state not in ('write-begin', 'committed'):
        sys.exit('ERROR: files differ from their _dup copies in state %r; not touching anything' % state)
    for det in a.fix_counts:
        if not os.path.isdir(det):
            sys.exit('ERROR: no such folder: %s' % det)
    if pairs:
        log('   state %s: %s' % (state, 'the _dup copies hold the state from before an unfinished write; they replace the main files'
                                if state == 'write-begin' else
                                'the main files hold the finished write; they replace the older _dup copies'))
    if a.free_missing:
        log('== 2e. chunk-index entries that point at a missing bucket (report)')
        report_missing(*missing_bucket_entries(H), log)
    if not a.apply:
        log('\nReport only. Run again with --apply to repair.')
        return 0
    for m, d in pairs:
        if state == 'write-begin':
            shutil.copyfile(d, m)
        else:
            shutil.copyfile(m, d)
    left = differing_pairs(H)
    log('   copies brought in line; pairs still differing: %d' % len(left))
    if left:
        sys.exit('ERROR: restore incomplete')

    if not a.skip_drop:
        log('== 2. remove file versions whose chunks are gone')
        bad = C.drop_lost_rows(H, log)
        log('   file records cleared: %d' % len(bad))
    if a.cands:
        log('== 2b. a candidate for every file name')
        if not C.add_file_cands(H, log):
            sys.exit('ERROR: candidate table not written')
    for det in a.fix_counts:
        log('== 2c. reference counts from %s' % det)
        if not C.fix_counts(H, det, log):
            log('   note: see the lines above')
    if a.fix_counts:
        log('== 2d. cite counts from type-1 pointers')
        if not C.rebuild_cites(H, log):
            log('   note: live type-1 entries point to freed slots, see above')
    freed_ok = True
    if a.free_missing:
        log('== 2e. free chunk-index entries that point at a missing bucket')
        freed_ok = free_missing(H, log)
    edited = (os.path.join('Config', 'virtual_file.index'), os.path.join('Config', 'candidate_chunk.db'),
              os.path.join('Pool', 'chunk_index'))
    fixed = 0
    for m, d in differing_pairs(H):
        if os.path.relpath(m, H).startswith(edited):
            shutil.copyfile(m, d)
            fixed += 1
    log('   edited files copied to their _dup: %d' % fixed)
    left = differing_pairs(H)
    if left:
        sys.exit('ERROR: unexpected differences after the edit: %s' % [os.path.relpath(m, H) for m, _ in left])

    log('== 3. regenerate the Guard (state left as it is, so Vault finishes the pending deletion)')
    with tempfile.TemporaryDirectory() as t:
        tf = os.path.join(t, 'local_file.db')
        tb = os.path.join(t, 'local_bucket.db')
        shutil.copyfile(os.path.join(H, 'Guard', 'local_file.db'), tf)
        shutil.copyfile(os.path.join(H, 'Guard', 'local_bucket.db'), tb)
        gen_f, gen_b = C.gen_guard(H)
        C.write_guard(tf, os.path.join(H, 'Guard', 'local_file.db'), gen_f)
        C.write_guard(tb, os.path.join(H, 'Guard', 'local_bucket.db'), gen_b)
    for g in ('local_file.db', 'local_bucket.db'):
        shutil.copyfile(os.path.join(H, 'Guard', g), os.path.join(H, 'Guard', g + '_dup'))
    g2f, g2b = C.gen_guard(H)
    w_f, _ = C.load_guard(os.path.join(H, 'Guard', 'local_file.db'))
    w_b, _ = C.load_guard(os.path.join(H, 'Guard', 'local_bucket.db'))
    ok = C.compare('  Guard re-check local_file.db', g2f, w_f)
    ok &= C.compare('  Guard re-check local_bucket.db', g2b, w_b)
    ok &= not differing_pairs(H)
    ok &= freed_ok
    log('\nREPAIR RESULT: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
