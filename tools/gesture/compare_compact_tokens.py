"""Offline paired input-size comparison; no API calls or device access."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from GuideBot.gesture.catalog import Catalog,messages

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--requests',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--tokenizer',type=Path,default=Path.home()/'.local/share/guidebot/tokenizers/deepseek-v4/tokenizer.json')
    args=p.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    from tokenizers import Tokenizer
    tokenizer=Tokenizer.from_file(str(args.tokenizer));count=lambda m:sum(len(tokenizer.encode(x['content'],add_special_tokens=False).ids) for x in m)
    c=Catalog();rows=[]
    for directory in sorted(args.requests.iterdir()):
        if not (directory/'input.json').is_file():continue
        payload=json.loads((directory/'input.json').read_text())['payload'];payload.pop('input_format',None)
        before=messages(c,payload);payload['input_format']='compact_v1';after=messages(c,payload)
        rows.append(dict(request=directory.name,before=count(before),after=count(after)))
        (args.output/(directory.name+'-compact.json')).write_text(json.dumps(json.loads(after[1]['content']),ensure_ascii=False,indent=2))
    old=sum(r['before'] for r in rows);new=sum(r['after'] for r in rows)
    report=dict(tokenizer='official V4 content-only offline estimate, not billed usage',requests=rows,before=old,after=new,reduction=1-new/old if old else 0)
    (args.output/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))
if __name__=='__main__':main()
