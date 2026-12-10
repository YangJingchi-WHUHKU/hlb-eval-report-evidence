import json, sys, glob, os, collections
root = sys.argv[1]
rows = []
for f in glob.glob(os.path.join(root, '**', 'receipt.json'), recursive=True):
    try:
        d = json.load(open(f))
    except Exception as e:
        rows.append(('PARSE_ERROR', str(e)[:80], f))
        continue
    if 'receiptMetadata' in d:
        continue  # metadata wrapper, not a real receipt
    status = d.get('status')
    err = d.get('error') or {}
    etype = err.get('type') if isinstance(err, dict) else None
    emsg = (err.get('message') if isinstance(err, dict) else str(err)) or ''
    rows.append((status, f"{etype}:{emsg[:70]}", f.replace(root, '')))
cnt = collections.Counter((r[0], (r[1] or '').split(':')[0]) for r in rows)
print(f"receipt 总数: {len(rows)}")
print("\n状态 × 错误类型:")
for (s, t), n in cnt.most_common():
    print(f"  status={s!s:12} error={t or '-':24} {n}")
print("\n=== 所有 failed 的明细 ===")
for s, t, p in rows:
    if s != 'returned':
        print(f"  [{s}] {t}")
        print(f"      {p[:120]}")
