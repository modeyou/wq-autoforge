const pool = (() => {
  const views={all:'全部候选',READY:'READY 成品',REVIEW_B:'REVIEW_B 待复核',PURE_PPA:'PURE_PPA 纯池',
    premium:'精品 S/A',super:'Super 36/35',stable:'稳健通过',risk:'风险警告',history:'历史待复核'};
  const categories={track:'赛道',status:'状态',tier:'档位',region:'地区',dataset_id:'数据集',robustness_verdict:'稳健性',
    alpha_type:'Alpha 类型',atom_status:'Atom',regular_status:'Regular',powerpool_status:'Power Pool',research_status:'研究状态',
    universe:'股票池',delay:'Delay',theme_id:'主题',pyramid_key:'金字塔键',neutralization:'中性化',reason:'历史缺口'};
  const numbers={sharpe:'Sharpe',fitness:'Fitness',two_year:'2Y Sharpe',sub:'子池 Sharpe',margin:'Margin bp',
    turnover:'换手 %',returns:'收益 %',drawdown:'回撤 %',cv:'3Y CV',self_corr:'Self',prod_corr:'Prod',mutual_corr:'Mutual',
    operator_count:'算子数',operator_types:'算子种类',field_count:'独立字段',dataset_count:'数据集数',
    new_operators:'新算子',new_fields:'新字段',decay:'Decay',truncation:'Truncation',theme_multiplier:'主题倍率'};
  const form=$('pool-form'), sort=$('pool-sort'), picked=new Set(), saved=$('pool-saved');
  const storage='autoforge.pool.filters.v1';
  let view='all',page=1,desc=true,request=0,revision=0;
  const button=(id,fn)=>$(id).onclick=()=>perform($(id),fn);
  const option=(label,value)=>new Option(label,value);
  const label=(key,title,host)=>{
    const l=el('label',title), s=el('select');s.name=key;
    s.append(option('全部',''));l.append(s);$(host).append(l);
  };
  Object.entries(categories).forEach(([k,v],i)=>label(k,v,i<6?'pool-fields':'pool-advanced'));
  for(const [k,title] of Object.entries(numbers)){
    const box=el('div'),range=el('div',null,'pool-range');
    box.append(el('small',title),range);
    for(const [side,name] of [['lo','下限'],['hi','上限']]){
      const input=el('input');input.type='number';input.step='any';input.placeholder=name;
      input.name=k+'_'+side;input.setAttribute('aria-label',title+name);range.append(input);
    }
    $('pool-advanced').append(box);
  }
  for(const [key,title] of Object.entries({created_at:'生成日期',alpha_id:'Alpha ID',...numbers,...categories}))
    sort.append(option(title,key));
  function query(){
    const f=new FormData(form), filters={}, ranges={};
    for(const k in categories)if(f.get(k))filters[k]=f.get(k);
    for(const k in numbers){
      const vals=['lo','hi'].map(s=>f.get(k+'_'+s));
      if(vals.some(Boolean))ranges[k]=vals.map(x=>x===''?null:Number(x));
    }
    return {view,page,desc,sort:sort.value,filters,ranges,text:f.get('text').trim(),start:f.get('start')||null,end:f.get('end')||null};
  }
  function presets(){
    try {
      const values=JSON.parse(localStorage.getItem(storage)||'[]');
      return new Map(Array.isArray(values)?values:[]);
    } catch {
      try { localStorage.removeItem(storage); } catch {}
      return new Map();
    }
  }
  function showSaved(){
    saved.replaceChildren(option('选择方案',''),...[...presets().keys()].map(k=>option(k,k)));
  }
  button('pool-save',()=>{
    const name=prompt('筛选方案名称')?.trim();if(!name)return;
    const entries=presets();entries.set(name,{values:Object.fromEntries(new FormData(form)),view,desc,sort:sort.value});
    localStorage.setItem(storage,JSON.stringify([...entries]));showSaved();saved.value=name;
  });
  button('pool-delete',()=>{
    const entries=presets();entries.delete(saved.value);localStorage.setItem(storage,JSON.stringify([...entries]));showSaved();
  });
  saved.onchange=()=>{
    const p=presets().get(saved.value);if(!p)return;
    for(const [k,v] of Object.entries(p.values))if(form.elements.namedItem(k))form.elements.namedItem(k).value=v;
    view=p.view;desc=p.desc;sort.value=p.sort;apply();
  };
  function apply(){page=1;return load().catch(e=>message(e.message,true));}
  form.onsubmit=e=>{e.preventDefault();apply();};
  button('pool-reset',()=>{form.reset();view='all';desc=true;sort.value='created_at';return apply();});
  button('pool-dir',()=>{desc=!desc;return apply();});
  sort.onchange=apply;
  button('pool-sync',async()=>{
    message('正在只读同步当季明细和 Genius 榜单…');
    const result=await api('pool/refresh',{});
    picked.clear();renderPicked();await load();
    message(result.issues.join('；')||'当季基准已同步',!!result.issues.length);
  });
  function renderPicked(){
    revision++;$('projection').replaceChildren();
    $('pool-picked').replaceChildren(...[...picked].map(id=>action(id+' ×',()=>{
      picked.delete(id);renderPicked();
    },'','移出篮子')));
    $('candidate-table').querySelectorAll('input').forEach(i=>i.checked=picked.has(i.value));
    $('pool-preview').disabled=!picked.size;
  }
  button('pool-clear',()=>{picked.clear();renderPicked();});
  button('pool-preview',async()=>{
    const rev=revision, host=$('projection');host.textContent='计算中…';
    const data=await api('pool/basket',{ids:[...picked]}).catch(e=>{host.replaceChildren();throw e;});
    if(rev!==revision)return;
    if(data.issues){host.textContent=data.issues.join('；');return;}
    const wrap=el('div',null,'table-wrap'),before=data.before,after=data.after;
    const cells=(key,v,w)=>[key,fmt(v,3),fmt(w,3),v==null||w==null?'—':(w>v?'+':'')+fmt(w-v,3)];
    table(wrap,['Genius 估算','当前','模拟后','变化'],Object.keys(before.values).map(k=>cells(k,before.values[k],after.values[k])));
    host.replaceChildren(wrap,el('p','新增算子：'+(data.added.operators.join(', ')||'无')+' · 新增字段：'+(data.added.fields.join(', ')||'无'),'meta'),
      el('p',Object.keys(before.positions).map(k=>k+' '+(before.positions[k]??'—')+' → '+(after.positions[k]??'—')).join('　')),
      el('small','排名为社区口径估算，金字塔数量及组合绩效保持不变。未达资格或缺数据时不显示名次。'));
  });

  async function load(){
    const seq=++request, q=query();
    const data=await api('pool/search',q);if(seq!==request)return;
    const b=data.baseline;
    $('pool-baseline').textContent=[b.season,b.synced?b.count+' 条 · '+when(b.synced):'',...b.issues].filter(Boolean).join(' · ');
    $('pool-dir').textContent=desc?'降序 ↓':'升序 ↑';
    $('pool-views').replaceChildren(...Object.entries(views).map(([key,name])=>{
      const btn=action(name+' '+(data.counts[key]||0),()=>{
        view=key;form.elements.status.value='';form.elements.tier.value='';form.elements.reason.value='';return apply();
      },view===key?'primary':'');
      btn.setAttribute('aria-pressed',view===key);return btn;
    }));
    for(const [key,values] of Object.entries(data.options)){
      const s=form.elements.namedItem(key), old=s.value;
      s.replaceChildren(option('全部',''),...values.map(v=>option(trackNames[v]||v,v)));s.value=old;
    }
    const pages=Math.max(1,Math.ceil(data.total/50));
    $('pool-count').textContent=data.total+' 条 · '+page+' / '+pages+(view==='history'?' · 历史预检拒绝，后续检查未验证':' · * 本地估算，字段按表达式去重');
    const nav=$('pool-pages');nav.replaceChildren();
    if(page>1)nav.append(action('上一页',()=>{page--;return load();}));
    if(page<pages)nav.append(action('下一页',()=>{page++;return load();}));
    const columns=['','alpha_id','status','region','sharpe','fitness','two_year','margin','turnover','operator_count',
      'operator_types','field_count','new_operators','new_fields','robustness_verdict','prod_corr','self_corr','mutual_corr',
      'atom_status','regular_status','powerpool_status','theme_multiplier','sub','cv','returns','drawdown',
      'dataset_count','decay','neutralization','truncation','created_at'];
    const titles={...numbers,...categories,region:'地区 / 数据集',alpha_id:'档位 / Alpha',created_at:'生成日期'};
    const host=$('candidate-table');
    table(host,columns,data.rows.map(r=>{
      const check=el('input');check.type='checkbox';check.value=r.alpha_id;check.checked=picked.has(r.alpha_id);
      check.setAttribute('aria-label','试算 '+r.alpha_id);
      check.onchange=()=>{if(check.checked)picked.add(r.alpha_id);else picked.delete(r.alpha_id);renderPicked();};
      const id=el('div'),scope=el('div',r.region+' · '+trackNames[r.track]);
      scope.append(el('br'),el('small',r.dataset_id||r.universe));
      id.append(badge(r.tier||'复核',r.tier==='B'||!r.tier?'warn':'ok'),' ',action(r.alpha_id,()=>detail(r)));
      if(r.reason)id.append(el('br'),el('small',r.reason));
      if(r.warnings.length)id.append(el('br'),badge(r.warnings.join(' · '),'bad'));
      return columns.map(k=>{
        if(!k)return r.selectable?check:'';
        if(k==='alpha_id')return id;
        if(k==='region')return scope;
        if(k==='created_at')return when(r[k]);
        if(k==='operator_count'&&r.estimated)return r[k]+'*';
        if(k==='robustness_verdict')return badge(r[k],r[k]==='PASS'?'ok':r[k]==='REJECT'?'bad':'warn');
        if(k.startsWith('new_')&&r[k]!=null)return '+'+r[k];
        return typeof r[k]==='number'&&!Number.isInteger(r[k])?fmt(r[k],k.endsWith('_corr')||k==='cv'?3:2):r[k];
      });
    }),'暂无匹配记录');
    host.querySelectorAll('th').forEach((th,i)=>{
      const k=columns[i];if(!k)return;
      th.replaceChildren(action(titles[k]+(q.sort===k?(q.desc?' ↓':' ↑'):''),()=>{
        desc=sort.value===k?!desc:true;sort.value=k;return apply();
      }));
    });
  }

  async function detail(item){
    const history=item.status==='REVIEW',id=encodeURIComponent(item.alpha_id);
    const r=await api('pool/detail/'+id+'?history='+history);
    const dialog=$('pool-detail'), host=$('detail-body'), ops=el('div',null,'actions');
    $('detail-id').textContent=[r.alpha_id,r.tier||'历史复核',r.region,r.universe,'D'+r.delay,r.dataset_id,r.status].filter(Boolean).join(' · ');
    host.replaceChildren(ops);
    const block=(title,content)=>host.append(el('h3',title),content instanceof Node?content:el('pre',content||'未记录'));
    const grid=(title,keys,rows)=>{const wrap=el('div',null,'table-wrap');table(wrap,keys,rows,'无可用记录');block(title,wrap);};
    let copyTimer;
    const copy=action('复制表达式',async()=>{
      clearTimeout(copyTimer);
      copy.textContent='复制表达式';
      try {
        await navigator.clipboard.writeText(r.expression);
        copy.textContent='已复制';
      } catch (error) {
        copy.textContent='复制失败';
        throw error;
      } finally {
        copyTimer=setTimeout(()=>{copy.textContent='复制表达式';},1800);
      }
    });
    copy.setAttribute('aria-live','polite');
    copy.style.minWidth='7em';
    ops.append(copy);
    async function mark(status){
      if(!confirm(status==='SUBMITTED'?'确认已由人工在 BRAIN 提交？':'确认丢弃该候选？'))return;
      await api('candidates/'+id+'/status',{status});picked.delete(r.alpha_id);renderPicked();dialog.close();await load();
    }
    if(!history){
      if(r.status!=='SUBMITTED')ops.append(action('标记已提交',()=>mark('SUBMITTED')));
      if(r.status!=='DISCARDED')ops.append(action('丢弃',()=>mark('DISCARDED'),'danger'));
      if(r.track!=='super_alpha'&&['READY','REVIEW_B'].includes(r.status)&&r.research_status!=='REJECTED')ops.append(action('精修冲 S/A',async()=>{
        await api('candidates/'+id+'/polish',{});dialog.close();message('已加入精修队列：'+r.alpha_id);
      },'primary'));
    }
    if(!history)grid('平台资格',['类型','Atom','Regular','Power Pool','主题倍率','研究状态'],
      [[r.alpha_type,r.atom_status,r.regular_status,r.powerpool_status,r.theme_multiplier,r.research_status]]);
    block('表达式',r.expression);
    block('档位缺口与风险',[...r.gaps,...r.warnings].join('\n')||'未记录其他缺口');
    block('研究假设',r.hypothesis||r.description);
    if(r.operators)block('当季覆盖与复杂度',[
      '算子 '+r.operator_count+(r.estimated?'（估算）':'')+' · '+r.operators.join(', '),
      '独立字段 '+r.field_count+' · '+r.fields.join(', '),
      '新算子：'+(r.added_operators?.join(', ')??'未验证'),'新字段：'+(r.added_fields?.join(', ')??'未验证')
    ].join('\n'));
    const themes=r.checks.filter(c=>c.check_name==='MATCHES_THEMES'&&c.raw_json);
    if(themes.length)block('主题检查原文',themes.map(c=>c.raw_json).join('\n'));
    grid('全部检查',['Check','状态','实测','门槛'],r.checks.map(c=>[
      c.check_name,badge(c.result,c.result==='PASS'?'ok':c.result==='FAIL'?'bad':'warn'),c.actual_val,c.limit_val]));
    for(const [title,obj] of [['风险中性化',r.risk_neut_json],['稳健性',r.robustness_json],['模拟设置',r.settings_json],
      ['生成来源',r.raw_summary_json?.origin]])block(title,obj?JSON.stringify(obj,null,2):'未记录');
    block('种子 '+(r.seed_id||''),r.prototypes.join('\n'));
    if(r.diagnoses.length)block('修复诊断',r.diagnoses.map(x=>'#'+x.round+' '+x.diagnosis).join('\n'));
    grid('同一 Run 的演化记录 · '+(r.run_id||''),['阶段 / 策略','Alpha','Sharpe','Fit','2Y','表达式'],
      r.trajectory.map(s=>[[s.phase,s.strategy].filter(Boolean).join(' / '),s.alpha_id||s.status,
        fmt(s.sharpe),fmt(s.fitness),fmt(s.two_year_sharpe),el('code',s.expression)]));
    dialog.showModal();dialog.scrollTop=0;
  }
  $('detail-close').onclick=()=>$('pool-detail').close();
  showSaved();renderPicked();
  return {load};
})();
