"""Choose a nonoverlapping tentative plan without consuming losing candidates."""


def compatible(a,b):
    return a['deadline_s'] <= b['start_s'] or b['deadline_s'] <= a['start_s']


def score(job,timing,catalog,elapsed):
    name=job.plan.action
    rhythmic=any(word in name for word in ('Beat','Nudge','Emphasis'))
    value=1.2 if rhythmic else 2.0
    if name=='B_Neutral_Rest':value=1.0
    value += .5*(len(job.plan.parameters['keyframes'])>1)
    value += .1*min(3.,max(0.,timing['start_s']-elapsed))
    value -= .08*(timing['deadline_s']-timing['start_s'])
    value -= .5*bool(timing.get('compressed'))
    return max(.1,value)


def select(candidates,locked,catalog,elapsed,switch_margin=.15):
    feasible=[(j,t) for j,t in candidates if all(compatible(t,l) for l in locked)]
    ordered=sorted(feasible,key=lambda row:(row[1]['deadline_s'],row[0].id))
    def repetition(a,b):
        close=abs(getattr(a.plan,'arrival_unit',0)-getattr(b.plan,'arrival_unit',0))<=8
        return .4 if a.plan.action==b.plan.action and close else 0.
    # Small bounded pool: O(n²) paths allow an adjacent-repetition penalty.
    paths=[]
    for i,(job,timing) in enumerate(ordered):
        weight=score(job,timing,catalog,elapsed)
        best=(weight,(job.id,))
        for j,(previous,prior_timing) in enumerate(ordered[:i]):
            if prior_timing['deadline_s']<=timing['start_s']:
                value,ids=paths[j]
                take=(value+weight-repetition(previous,job),ids+(job.id,))
                if take[0]>best[0]+1e-9:best=take
        paths.append(best)
    optimum=max(paths,default=(0.,()),key=lambda row:row[0])
    old=[(j,t) for j,t in feasible if j.status=='scheduled']
    if all(compatible(a[1],b[1]) for i,a in enumerate(old) for b in old[i+1:]):
        old.sort(key=lambda row:row[1]['start_s'])
        old_score=sum(score(j,t,catalog,elapsed) for j,t in old)-sum(repetition(a[0],b[0]) for a,b in zip(old,old[1:]))
        if old and optimum[0] <= old_score+switch_margin:
            return {j.id for j,_ in old}
    return set(optimum[1])
