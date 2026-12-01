"""Lossless frame constraints and a smaller model-facing view of full local state."""
import json
from .timing import phases


def action_ids(catalog):return list(catalog.actions)


def schema(catalog):
    ids=action_ids(catalog)
    timing=[[i,*phases(catalog.assets[name])[1:],catalog.assets[name]['frames']] for i,name in enumerate(ids)]
    return '''\n## 紧凑输入协议 compact_v1
原文text保持完整，输出仍是action名称、frame、quote{text,occurrence}和hold_s，不输出数字动作编号。
quote_columns定义quotes每行：[unit,文字,该文字全文出现次数,后文context,start_s]；start_s=null表示时间戳未知。quotes第一列就是全部可选引用起点。不要把单字出现次数当成完整词组出现次数；完整重复词组优先参考repeated_quotes，其列为[text,occurrence,unit]。
frame_options每组包含units和choices：该组所有unit具有相同的可用帧约束；choices为[action_index,[frame号...]]。action_index索引下面action_ids；未列出的动作不可用，choices=[]表示没有可用动作。整个frame_options=[]表示尚未获得约束，不表示所有动作不可用。未在frame_options出现且start_s=null的unit是待对齐候选：可以先按原文语义选择注册动作的合适单帧，之后本地等待真实对齐再校验；不要仅因时间戳未知返回空。只有某unit明确出现在分组且choices=[]，才表示该unit已知没有可用动作。不得编造未知时间或在未知间隔上安排多锚点。
existing_actions保留全部未提交/已提交候选与最近3条完成动作；window_s为[start_s,deadline_s]，keyframes中的unit仅用于输入定位，anchor_context提供对应位置的原文片段。recent_rejections为去重的近期拒绝反馈。所有真实校验仍由本地完整数据执行。
动作入口固定1秒。action_timing每行：[action_index,minimum_core_s,minimum_hold_s,keyframe_count]。
'''+'action_ids='+json.dumps(ids,ensure_ascii=False,separators=(',',':'))+'\naction_timing='+json.dumps(timing,ensure_ascii=False,separators=(',',':'))


def model_view(payload,catalog):
    ids=action_ids(catalog);indices={name:i for i,name in enumerate(ids)}
    anchors={a['index']:a for a in payload.get('alignment_anchors',[])}
    view={k:payload[k] for k in ('text','response_complete','playback_started','estimated_model_seconds','startup_planning') if k in payload}
    view.update(input_format='compact_v1',playback_elapsed_s=round(payload.get('playback_elapsed_s',0),3),
        quote_columns=['unit','text','occurrence','context','start_s'])
    view['quotes']=[[q['unit'],q['text'],q.get('occurrence',1),q.get('context',''),
        round(anchors[q['unit']]['start'],3) if q['unit'] in anchors else None] for q in payload.get('eligible_quotes',[])]
    view['timing_state']='pending' if view['quotes'] and all(q[-1] is None for q in view['quotes']) else 'partial' if any(q[-1] is None for q in view['quotes']) else 'aligned'
    view['repeated_quotes']=[[q['text'],q['occurrence'],q['unit']] for q in payload.get('eligible_repeated_quotes',[])]
    groups={}
    for unit,choices in payload.get('eligible_frame_choices',{}).items():
        key=tuple((indices[name],tuple(choices.get(name,[]))) for name in ids if choices.get(name))
        groups.setdefault(key,[]).append(int(unit))
    view['frame_options']=[dict(units=units,choices=[[i,list(frames)] for i,frames in key]) for key,units in groups.items()]
    offsets={u['unit_id']:u['text_offset'] for u in payload.get('units',[])}
    def contexts(a):
        return [[f['unit'],payload.get('text','')[offsets[f['unit']]:offsets[f['unit']]+8]] for f in a.get('keyframes',[]) if f['unit'] in offsets]
    history=payload.get('existing_actions',[])
    completed=[a for a in history if a['status']=='completed'][-3:]
    view['existing_actions']=[]
    for a in history:
        if a['status'] not in {'waiting','scheduled','committed'} and not any(a is b for b in completed):continue
        row={k:a[k] for k in ('action','status','keyframes','hold_s') if k in a}
        row['anchor_context']=contexts(a)
        t=a.get('resolved_timing')
        if isinstance(t,dict) and a['status']!='completed':row['window_s']=[round(t['start_s'],3),round(t['deadline_s'],3)]
        view['existing_actions'].append(row)
    seen=set();feedback=[]
    for a in reversed(payload.get('recent_rejections',[])):
        row={k:a[k] for k in ('action','keyframes','reason','minimum_phases') if k in a}
        row['anchor_context']=contexts(a)
        t=a.get('resolved_timing')
        if isinstance(t,dict):row['window_s']=[round(t['start_s'],3),round(t['end_s'],3)]
        key=json.dumps(row,sort_keys=True)
        if key in seen:continue
        seen.add(key);feedback.append(row)
        if len(feedback)==4:break
    view['recent_rejections']=list(reversed(feedback))
    view['recent_validation_rejections']=list(dict.fromkeys(payload.get('recent_validation_rejections',[])))[-3:]
    if payload.get('targets'):view['targets']=payload['targets']
    context=payload.get('interaction_context',{})
    if context and context!={'stage':'unspecified','history':[],'facts':[]}:view['interaction_context']=context
    return view
