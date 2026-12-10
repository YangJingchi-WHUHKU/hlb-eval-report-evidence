import json, sys, re, glob, os
root = sys.argv[1]
pat_note = re.compile(r'offset=')
pat_real = re.compile(r'"offset"\s*:')
rows = []
for f in glob.glob(os.path.join(root, '**', 'transcript.jsonl'), recursive=True):
    note = real = trunc = 0
    for line in open(f, errors='replace'):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        def walk(o):
            global note, real, trunc
            if isinstance(o, str):
                trunc += o.count('characters omitted')
                note += len(pat_note.findall(o))
                real += len(pat_real.findall(o))
            elif isinstance(o, dict):
                for v in o.values(): walk(v)
            elif isinstance(o, list):
                for v in o: walk(v)
        walk(e)
    rows.append((trunc, real, note, f.replace(root, '')))
tr = [r for r in rows if r[0] > 0]
print(f"transcript 文件总数: {len(rows)}")
print(f"有截断的文件: {len(tr)}")
print(f"截断总次数: {sum(r[0] for r in rows)}")
print(f"其中出现真实 offset 工具调用的文件: {sum(1 for r in rows if r[1] > 0)}")
print(f"真实 offset 调用总数: {sum(r[1] for r in rows)}")
print(f"（提示文本 offset= 总数: {sum(r[2] for r in rows)}，用于对照）")
print("\n前 10 个截断最多的单元:")
for t, r, n, p in sorted(rows, reverse=True)[:10]:
    print(f"  截断{t:3} 真实offset{r:3}  {p[:100]}")
