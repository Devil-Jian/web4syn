"use strict";
const el = id => document.getElementById(id);
const study = { token: sessionStorage.getItem("rct-token"), user: null, task: null,
                z: 0, lo: -160, hi: 240, images: new Map(), generation: 0, transforms: new Map(),
                startTime: 0, elapsedMs: 0, paused: false, busy: false, expanded: null };

function visible(id, show) {
  el(id).hidden = !show;
  if(id==="reading"){
    const meta=el("reading-meta-bar"),ctrl=el("reading-controls-bar");
    if(meta)meta.hidden=!show;
    if(ctrl)ctrl.hidden=!show;
  }
}
function message(text, bad=false) {
  const node=el("notification"); node.textContent=text; node.className=bad?"error":"ok";
  clearTimeout(message.timer); message.timer=setTimeout(()=>node.textContent="",5500);
}
async function api(path, {method="GET", body=null, binary=false, signal=null, timeoutMs=25000}={}) {
  const headers={};
  if(study.token) headers.Authorization="Bearer "+study.token;
  if(body!==null) headers["Content-Type"]="application/json";
  const ctrl=new AbortController();
  const onAbort=()=>ctrl.abort();
  if(signal){
    if(signal.aborted)ctrl.abort();
    else signal.addEventListener("abort",onAbort,{once:true});
  }
  const timer=timeoutMs>0?setTimeout(()=>ctrl.abort(),timeoutMs):null;
  let response;
  try{
    response=await fetch("/api/rct"+path,{method,headers,
      body:body===null?undefined:JSON.stringify(body),cache:"no-store",signal:ctrl.signal});
  }catch(err){
    if(ctrl.signal.aborted&&(!signal||!signal.aborted))throw Error("请求超时，请检查网络连接");
    throw err;
  }finally{
    if(timer!==null)clearTimeout(timer);
    if(signal)signal.removeEventListener("abort",onAbort);
  }
  if(!response.ok) {
    let detail="HTTP "+response.status;
    try { const data=await response.json(); detail=data.detail||detail; } catch {}
    if(response.status===401 && study.user) { study.token=null; sessionStorage.removeItem("rct-token"); showLogin(); }
    throw Error(typeof detail==="string"?detail:JSON.stringify(detail));
  }
  return binary?response.blob():response.json();
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
let registrationOpen=true;
async function refreshRegistrationQuota(){
  try{
    const info=await api("/auth/registration-info");
    registrationOpen=!!info.open;
    const panelOpen=!el("registration-panel").hidden;
    visible("show-register",!panelOpen&&registrationOpen);
    const inviteWrap=el("register-invite-wrap");
    const inviteInput=el("registration-form").elements.invite_code;
    inviteWrap.hidden=!info.invite_code_required;
    inviteInput.required=!!info.invite_code_required;
  }catch{}
}
function toggleRegistration(open){
  visible("registration-panel",open);
  visible("login-form",!open);
  visible("show-register",!open&&registrationOpen);
  if(open){el("registration-result").textContent="";refreshRegistrationQuota();}
}
el("show-register").onclick=()=>toggleRegistration(true);
el("cancel-register").onclick=()=>toggleRegistration(false);
el("registration-form").onsubmit=async event=>{
  event.preventDefault();
  const form=event.currentTarget;
  if(form.elements.password.value!==form.elements.confirm_password.value){
    el("registration-result").textContent="两次输入的密码不一致";return;
  }
  const data=formData(form);
  delete data.confirm_password;
  if(!data.invite_code)delete data.invite_code;
  const submit=form.querySelector('button[type="submit"]');
  submit.disabled=true;
  try{
    const res=await api("/auth/register",{method:"POST",body:data});
    form.reset();
    el("registration-result").textContent=res.message||"注册成功，可以直接登录。";
    await refreshRegistrationQuota();
  }catch(err){el("registration-result").textContent=err.message;}
  finally{submit.disabled=false;}
};
function showLogin() {
  study.user=null;
  clearPrefetchPool();
  stopReadingTimer();
  toggleRegistration(false);
  visible("login-section",true); visible("admin-section",false);visible("reader-section",false);visible("reading",false);
  visible("logout",false);el("identity").textContent="未登录";
  refreshRegistrationQuota();
}
async function enter() {
  const who=await api("/me"); study.user=who;
  visible("login-section",false); visible("logout",true);
  el("identity").textContent=who.display_name+" · "+(who.role==="admin"?"管理员":"评阅医生");
  visible("admin-section",who.role==="admin");visible("reader-section",who.role==="reader");
  if(who.role==="admin") await refreshAdmin();
  else {
    await refreshReader();
  }
}
el("login-form").onsubmit=async event=>{
  event.preventDefault();
  const form=event.currentTarget;
  try {
    const result=await api("/auth/login",{method:"POST",body:formData(form)});
    study.token=result.token;sessionStorage.setItem("rct-token",result.token);
    form.reset();await enter();
  } catch(err) { message(err.message,true); }
};
el("logout").onclick=async()=>{
  try {if(study.token)await api("/auth/logout",{method:"POST"});} catch {}
  study.token=null;sessionStorage.removeItem("rct-token");clearPrefetchPool();discardImages();showLogin();
};

function smallTable(rows, columns) {
  const table=document.createElement("table");table.className="simple-table";
  const thead=document.createElement("thead");
  const tr=document.createElement("tr"); columns.forEach(([key,label])=>{
    const th=document.createElement("th");th.textContent=label;tr.append(th);
  });thead.append(tr);table.append(thead);
  const body=document.createElement("tbody");
  rows.forEach(row=>{const tr=document.createElement("tr");columns.forEach(([key])=>{
    const td=document.createElement("td");td.textContent=String(row[key]??"—");tr.append(td);
  });body.append(tr);});table.append(body);return table;
}
const readersUI={current:null,mode:null,all:[]};
function closeReaderEditors(){
  visible("reader-edit-panel",false);
  visible("reader-password-panel",false);
  visible("reader-transfer-panel",false);
  el("reader-password-form").reset();
  readersUI.current=null;readersUI.mode=null;
}
function renderReaderManager(doctors,info){
  readersUI.all=doctors;
  const fillBtn=el("fill-slots-button");
  if(fillBtn){
    const activeCount=doctors.filter(d=>d.enabled).length;
    fillBtn.hidden=info.status!=="draft"||info.tasks>0||activeCount>=9;
    fillBtn.textContent="补齐至 9 人预留槽位（还差 "+(Math.max(0,9-activeCount))+" 个）";
  }
  const table=document.createElement("table");table.className="simple-table reader-table";
  const head=document.createElement("thead");const tr=document.createElement("tr");
  ["账号","姓名/代号","资历","状态","任务","完成","账户操作"].forEach(label=>{
    const th=document.createElement("th");th.textContent=label;tr.append(th);
  });head.append(tr);table.append(head);
  const body=document.createElement("tbody");
  for(const doctor of doctors){
    const row=document.createElement("tr");
    for(const value of [doctor.username,doctor.display_name,
      ({junior:"初级",intermediate:"中级",senior:"高级"})[doctor.level]||"未设置",
      doctor.registration_status==="placeholder"?"空闲槽位":(doctor.registration_status==="pending"?"待审核":(doctor.enabled?"启用":"停用")),
      doctor.assigned,doctor.completed]){
      const td=document.createElement("td");td.textContent=String(value??"—");row.append(td);
    }
    const actions=document.createElement("td");actions.className="reader-actions";
    const edit=document.createElement("button");edit.className="quiet";
    edit.type="button";edit.textContent="编辑";
    edit.onclick=()=>{
      closeReaderEditors();readersUI.current=doctor;readersUI.mode="edit";
      const form=el("reader-edit-form");
      form.elements.display_name.value=doctor.display_name;
      form.elements.level.value=doctor.level||"";
      // Grade is locked once assigned with an existing grade (or study locked); unset grade can still be filled in.
      form.elements.level.disabled=info.status==="locked"||(!!doctor.level&&doctor.assigned>0);
      el("reader-edit-title").textContent="编辑医生 · "+doctor.username;
      visible("reader-edit-panel",true);
    };
    actions.append(edit);
    if(doctor.assigned>0&&!doctor.opened&&!doctor.completed&&info.status!=="locked"){
      const transfer=document.createElement("button");transfer.type="button";transfer.className="quiet";
      transfer.textContent="移交任务";
      transfer.onclick=()=>{
        const candidates=readersUI.all.filter(d=>d.id!==doctor.id&&d.enabled&&d.assigned===0);
        if(!candidates.length){
          message("暂无可接收任务的空医生账号：请先让医生自助注册或在上方添加账号",true);return;
        }
        closeReaderEditors();readersUI.current=doctor;readersUI.mode="transfer";
        const sel=el("reader-transfer-form").elements.target_reader_id;
        sel.replaceChildren(...candidates.map(c=>{
          const opt=document.createElement("option");
          opt.value=String(c.id);
          opt.textContent=c.display_name+" ("+c.username+")";
          return opt;
        }));
        el("reader-transfer-title").textContent="移交任务 · "+doctor.username+"（"+doctor.assigned+" 例）";
        visible("reader-transfer-panel",true);
      };
      actions.append(transfer);
    }
    if(doctor.registration_status!=="placeholder"&&doctor.assigned>0&&!doctor.opened&&!doctor.completed&&info.status!=="locked"){
      const release=document.createElement("button");release.type="button";release.className="danger-outline";
      release.textContent="释放槽位";
      release.onclick=async()=>{
        if(!confirm("释放 "+doctor.username+" 的 "+doctor.assigned+" 例未开始任务回空闲槽位，并删除该误注册账号？"))return;
        try{
          const res=await api("/admin/readers/"+doctor.id+"/release",{method:"POST"});
          closeReaderEditors();await refreshAdmin();
          message("已将 "+res.tasks+" 例任务退回空闲槽位 "+res.slot+"，下一个注册医生将自动领取");
        }catch(err){message(err.message,true);}
      };
      actions.append(release);
    }
    const pw=document.createElement("button");pw.type="button";pw.className="quiet";
    pw.textContent="重置密码";pw.onclick=()=>{
      closeReaderEditors();readersUI.current=doctor;readersUI.mode="password";
      el("reader-password-title").textContent="重置密码 · "+doctor.username;
      visible("reader-password-panel",true);
    };
    actions.append(pw);
    const toggle=document.createElement("button");toggle.type="button";
    toggle.className=doctor.enabled?"danger-outline":"quiet";
    toggle.textContent=doctor.registration_status==="pending"?"审核通过":(doctor.enabled?"停用":"启用");
    toggle.disabled=info.status!=="draft"||doctor.assigned>0;
    toggle.onclick=async()=>{
      const operation=doctor.registration_status==="pending"?"审核通过":doctor.enabled?"停用":"启用";
      if(!confirm(operation+"账户 "+doctor.username+"？"))return;
      try{
        await api("/admin/readers/"+doctor.id+"/status",{
          method:"PATCH",body:{enabled:!doctor.enabled}
        });closeReaderEditors();await refreshAdmin();message("医生账户状态已更新");
      }catch(err){message(err.message,true);}
    };
    actions.append(toggle);
    const remove=document.createElement("button");remove.type="button";
    remove.className="danger-outline";remove.textContent="删除";
    remove.disabled=doctor.assigned>0;
    remove.title=doctor.assigned>0?"该账号已有阅片任务，不能直接删除":"删除账号";
    remove.onclick=async()=>{
      const typed=prompt("删除医生账号 "+doctor.username+"？该操作不可撤销。\\n请输入账号名称确认删除：","");
      if(typed!==doctor.username){if(typed!==null)message("账号名称不匹配，未删除",true);return;}
      remove.disabled=true;
      try{
        await api("/admin/readers/"+doctor.id,{method:"DELETE"});
        closeReaderEditors();await refreshAdmin();message("已删除医生账号："+doctor.username);
      }catch(err){message(err.message,true);remove.disabled=false;}
    };
    actions.append(remove);row.append(actions);body.append(row);
  }
  table.append(body);el("reader-list").replaceChildren(table);
}
el("reader-edit-cancel").onclick=closeReaderEditors;
el("reader-password-cancel").onclick=closeReaderEditors;
el("reader-transfer-cancel").onclick=closeReaderEditors;
el("fill-slots-button").onclick=async()=>{
  if(!confirm("自动创建预留槽位账号补齐至 9 名医生，以便立即按 9 人均衡发布任务？"))return;
  try{
    const res=await api("/admin/readers/placeholders",{method:"POST",body:{target_total:9}});
    await refreshAdmin();
    message(res.created.length?"已创建 "+res.created.length+" 个预留槽位（共 "+res.active+" 人），现在可以直接发布任务":"已满 9 人，无需补充");
  }catch(err){message(err.message,true);}
};
el("reader-transfer-form").onsubmit=async e=>{
  e.preventDefault();const doctor=readersUI.current;
  if(!doctor||readersUI.mode!=="transfer")return;
  const targetId=Number(e.currentTarget.elements.target_reader_id.value);
  if(!confirm("确认将 "+doctor.username+" 的 "+doctor.assigned+" 例未开始任务移交给所选医生，并删除空槽位 "+doctor.username+"？"))return;
  try{
    const res=await api("/admin/readers/"+doctor.id+"/transfer",{
      method:"POST",body:{target_reader_id:targetId,remove_source:true}
    });
    closeReaderEditors();await refreshAdmin();
    message("已将 "+res.moved+" 例任务移交给 "+res.to);
  }catch(err){message(err.message,true);}
};
el("reader-edit-form").onsubmit=async e=>{
  e.preventDefault();const doctor=readersUI.current;
  if(!doctor||readersUI.mode!=="edit")return;
  const form=e.currentTarget;
  try{
    await api("/admin/readers/"+doctor.id,{
      method:"PATCH",body:{display_name:form.elements.display_name.value.trim(),
        level:form.elements.level.disabled?doctor.level:(form.elements.level.value||null)}
    });
    closeReaderEditors();await refreshAdmin();message("医生信息已保存");
  }catch(err){message(err.message,true);}
};
el("reader-password-form").onsubmit=async e=>{
  e.preventDefault();const doctor=readersUI.current;
  if(!doctor||readersUI.mode!=="password")return;
  const form=e.currentTarget;
  const body={password:form.elements.password.value,
              admin_password:form.elements.admin_password.value};
  try{
    await api("/admin/readers/"+doctor.id+"/password",{method:"POST",body});
    closeReaderEditors();await refreshAdmin();
    message("密码已重置，该医生原有登录会话已失效");
  }catch(err){form.elements.admin_password.value="";message(err.message,true);}
};

async function refreshAdmin() {
  const [info,doctors,progress]=await Promise.all([
    api("/admin/study"),api("/admin/readers"),api("/admin/progress")
  ]);
  el("study-status").textContent="状态："+info.status+" · 随机摘要："+(info.randomization_digest||"未随机");
  const cards=[["病例数",info.patients+"/"+info.target],["医生",info.readers],
    ["任务",info.tasks],["研究状态",info.status]];
  el("admin-metrics").replaceChildren(...cards.map(([name,value])=>{
    const div=document.createElement("div");div.className="metric";
    const num=document.createElement("strong");num.textContent=value;
    const caption=document.createElement("span");caption.textContent=name;
    div.append(num,caption);return div;
  }));
  renderReaderManager(doctors,info);
  const counts=new Map();
  for(const entry of progress.by_arm) {
    const row=counts.get(entry.arm)||{arm:entry.arm,assigned:0,opened:0,submitted:0};
    row[entry.status]=entry.total;counts.set(entry.arm,row);
  }
  el("progress-table").replaceChildren(smallTable([...counts.values()],
    [["arm","分组（仅管理员）"],["assigned","未开始"],["opened","已打开"],["submitted","已完成"]]));
  const draft=info.status==="draft";
  await refreshLaunch();
  await loadDatasetStatus();
  await loadDatasetPage();
  el("lock-button").disabled=info.status!=="published";
  el("export-button").disabled=info.status!=="locked";
  visible("test-reset-panel", !!info.test_reset_enabled && info.status!=="locked");
  el("test-reset-button").disabled=info.tasks===0 && info.patients===0 && !datasetUI.frozen;
  visible("end-round-button",info.status==="published");
  await refreshRoundArchives();

}
el("admin-refresh").onclick=()=>refreshAdmin().catch(err=>message(err.message,true));
el("progress-refresh").onclick=()=>refreshAdmin().catch(err=>message(err.message,true));
el("reader-form").onsubmit=async e=>{
  e.preventDefault();
  const form=e.currentTarget;
  try{await api("/admin/readers",{method:"POST",body:formData(form)});
    form.reset();message("医生账户已创建");await refreshAdmin();}
  catch(err){message(err.message,true);}
};
async function refreshLaunch(){
  const data=await api("/admin/dataset/launch/status");
  el("launch-summary").textContent="拟纳入 "+data.included+" 例 · 已启用医生 "+data.doctors+" 人 · 已分配 "+data.tasks+" 例";
  const published=data.stage==="published";
  const locked=data.stage==="locked";
  el("launch-button").disabled=!data.ready;
  el("launch-button").textContent=published?"已发布，医生可以开始阅片":locked?"研究已锁定":"一键分配并发布任务";
  el("launch-errors").textContent=data.errors?.length?data.errors.join("；"):(published?data.reason:"系统将自动完成队列锁定、随机分配及发布");
}
el("launch-button").onclick=async()=>{
  const state=await api("/admin/dataset/launch/status");
  if(!state.ready){message(state.errors?.join("；")||"当前不可发布",true);await refreshLaunch();return;}
  if(!confirm("将 "+state.included+" 例患者分配给 "+state.doctors+" 名医生，并正式发布。确认后本轮队列和随机分组不可修改。是否继续？"))return;
  const btn=el("launch-button");btn.disabled=true;
  try{
    const result=await api("/admin/dataset/launch",{method:"POST"});
    el("launch-result").textContent="发布成功："+result.tasks+" 例，分组 "+JSON.stringify(result.arms);
    await refreshAdmin();message("阅片任务已发布，医生现在可以登录开始阅片");
  }catch(e){message(e.message,true);await refreshLaunch();}
};
el("lock-button").onclick=async()=>{
  if(!confirm("只有完成全部任务才可锁定；锁定后不能再阅片。确定锁定？"))return;
  try{await api("/admin/lock",{method:"POST"});await refreshAdmin();message("数据库已锁定");}
  catch(err){message(err.message,true);}
};
el("export-button").onclick=async()=>{
  try{
    const blob=await api("/admin/export.csv",{binary:true});
    const url=URL.createObjectURL(blob);
    const a=document.createElement("a");a.href=url;a.download="rct_results.csv";a.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }catch(err){message(err.message,true);}
};

async function refreshRoundArchives(){
  const archives=await api("/admin/round-archives");
  const wrapper=el("round-archives");
  if(!archives.length){
    wrapper.textContent="尚无已结束的历史轮次";
    return;
  }
  const table=document.createElement("table");table.className="simple-table";
  const header=document.createElement("tr");
  ["历史轮次","结束时间","完成/分配","操作"].forEach(label=>{
    const th=document.createElement("th");th.textContent=label;header.append(th);
  });
  const thead=document.createElement("thead");thead.append(header);table.append(thead);
  const body=document.createElement("tbody");
  for(const item of archives){
    const tr=document.createElement("tr");
    for(const value of ["第 "+item.id+" 轮",
      new Date(item.ended_at*1000).toLocaleString(),
      item.completed+" / "+item.assigned]){
      const td=document.createElement("td");td.textContent=value;tr.append(td);
    }
    const actions=document.createElement("td");
    const button=document.createElement("button");
    button.type="button";button.className="quiet";button.textContent="下载本轮CSV";
    button.onclick=async()=>{
      try{
        const blob=await api("/admin/round-archives/"+item.id+"/export.csv",{binary:true});
        const url=URL.createObjectURL(blob),a=document.createElement("a");
        a.href=url;a.download="rct_round_"+item.id+"_partial.csv";a.click();
        setTimeout(()=>URL.revokeObjectURL(url),1500);
      }catch(err){message(err.message,true);}
    };
    actions.append(button);tr.append(actions);body.append(tr);
  }
  table.append(body);wrapper.replaceChildren(table);
}
el("end-round-button").onclick=async()=>{
  if(!confirm("确认强制结束当前轮次？所有未完成阅片将立即停止；已完成诊断和全部任务分配会永久归档，随后可以重新选择病例并发布下一轮。"))return;
  const password=prompt("请输入管理员密码，确认结束并归档当前轮次：","");
  if(!password)return;
  const button=el("end-round-button");button.disabled=true;
  try{
    const result=await api("/admin/end-round",{method:"POST",body:{
      confirm:"END CURRENT ROUND",admin_password:password,
      reason:"管理员手动提前结束本轮阅片"
    }});
    datasetUI.page=1;datasetUI.selected.clear();datasetUI.preview=null;
    visible("dataset-preview",false);
    el("launch-result").textContent="";
    await refreshAdmin();
    message("第 "+result.archive_id+" 轮已归档：完成 "+result.completed+" 例、未完成 "+result.incomplete+" 例。可以开始发布下一轮。");
  }catch(err){message(err.message,true);}
  finally{button.disabled=false;}
};

el("test-reset-button").onclick=async()=>{
  const typed=prompt("此操作将清除本轮研究任务及所有诊断结果（会先备份数据库）。\n请输入 RESET TEST STUDY 确认：","");
  if(typed!=="RESET TEST STUDY"){if(typed!==null)message("确认文字不匹配，未执行重置",true);return;}
  const password=prompt("请输入当前管理员密码以确认重置：","");
  if(!password)return;
  const button=el("test-reset-button");
  button.disabled=true;
  try{
    const result=await api("/admin/reset-test-study",{method:"POST",body:{confirm:typed,password}});
    el("launch-result").textContent="";
    datasetUI.page=1;datasetUI.selected.clear();datasetUI.preview=null;
    visible("dataset-preview",false);
    await refreshAdmin();
    message("研究已恢复草稿。清除任务 "+result.removed_tasks+"、结果 "+result.removed_results+"；备份："+result.backup_name);
  }catch(e){message(e.message,true);}
  finally{button.disabled=false;}
};


/* Candidate file index; never communicates source labels or paths to reader views. */
const datasetUI={page:1,pageSize:50,total:0,selected:new Set(),frozen:false,preview:null,poll:null};
async function loadDatasetStatus(){
  const data=await api("/admin/dataset/status");
  datasetUI.frozen=!!data.scan.frozen_at||data.study_status!=="draft";
  const counts=data.counts||{};
  el("dataset-counts").textContent="发现 "+(counts.total||0)+" · 拟纳入 "+(counts.included||0)+" · 排除 "+(counts.excluded||0)+" · 缺失 "+(counts.missing||0)+" · 无法读取 "+(counts.unreadable||0);
  el("dataset-scan-status").textContent="扫描："+data.scan.status+
    (data.scan.last_finished?" · 最近完成："+new Date(data.scan.last_finished*1000).toLocaleString():"")+
    (data.scan.last_error?" · "+data.scan.last_error:"");
  el("dataset-exclude").disabled=datasetUI.frozen;
  el("dataset-restore").disabled=datasetUI.frozen;
  clearTimeout(datasetUI.poll);
  if(data.scan.status==="running"){
    datasetUI.poll=setTimeout(()=>refreshAdmin().catch(e=>message(e.message,true)),1500);
  }
  return data;
}
function datasetTextCell(row,text){const td=document.createElement("td");td.textContent=String(text??"—");row.append(td);return td;}
async function loadDatasetPage(){
  datasetUI.selected.clear();
  const args=new URLSearchParams({page:String(datasetUI.page),page_size:String(datasetUI.pageSize),
    query:el("dataset-query").value.trim(),filter:el("dataset-filter").value});
  const data=await api("/admin/dataset/files?"+args.toString());
  datasetUI.total=data.total;
  const table=document.createElement("table");table.className="simple-table";
  const head=document.createElement("tr");
  ["选择","Patient ID","文件名","标签","切片","纳入","文件状态","操作"].forEach(name=>{
    const th=document.createElement("th");th.textContent=name;head.append(th);
  });
  const th=document.createElement("thead");th.append(head);table.append(th);
  const body=document.createElement("tbody");
  for(const item of data.items){
    const tr=document.createElement("tr");
    const choose=document.createElement("td");const checkbox=document.createElement("input");
    checkbox.type="checkbox";checkbox.disabled=datasetUI.frozen;
    checkbox.onchange=()=>checkbox.checked?datasetUI.selected.add(item.id):datasetUI.selected.delete(item.id);
    choose.append(checkbox);tr.append(choose);
    datasetTextCell(tr,item.patient_code);
    datasetTextCell(tr,item.filename);
    datasetTextCell(tr,item.label_type);
    datasetTextCell(tr,item.depth);
    datasetTextCell(tr,item.included?"拟纳入":"已排除");
    datasetTextCell(tr,item.missing?"Missing":item.error||"Indexed");
    const actions=document.createElement("td");const preview=document.createElement("button");
    preview.className="quiet";preview.textContent="查看";
    preview.onclick=()=>openDatasetPreview(item);
    actions.append(preview);tr.append(actions);body.append(tr);
  }
  table.append(body);el("dataset-table").replaceChildren(table);
  const pages=Math.max(1,Math.ceil(data.total/datasetUI.pageSize));
  el("dataset-page").textContent="第 "+datasetUI.page+" / "+pages+" 页，共 "+data.total+" 例";
  el("dataset-prev").disabled=datasetUI.page<=1;
  el("dataset-next").disabled=datasetUI.page>=pages;
}
el("dataset-prev").onclick=async()=>{datasetUI.page--;try{await loadDatasetPage();}catch(e){message(e.message,true);}};
el("dataset-next").onclick=async()=>{datasetUI.page++;try{await loadDatasetPage();}catch(e){message(e.message,true);}};
el("dataset-search").onclick=async()=>{datasetUI.page=1;try{await loadDatasetPage();}catch(e){message(e.message,true);}};
el("dataset-query").onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();el("dataset-search").click();}};
el("dataset-filter").onchange=()=>el("dataset-search").click();
el("dataset-scan").onclick=async()=>{
  try{await api("/admin/dataset/scan",{method:"POST"});message("已启动目录扫描");await loadDatasetStatus();}
  catch(e){message(e.message,true);}
};
async function updateDatasetSelection(included){
  const ids=[...datasetUI.selected];
  if(!ids.length){message("请先勾选病例",true);return;}
  if(datasetUI.frozen){message("队列已冻结",true);return;}
  let reason=null;
  if(!included){reason=prompt("排除原因（可留空）","");if(reason===null)return;}
  try{
    await api("/admin/dataset/selection",{method:"POST",body:{ids,included,reason}});
    message("已更新 "+ids.length+" 例");
    await loadDatasetStatus();await loadDatasetPage();await refreshLaunch();
  }catch(e){message(e.message,true);}
}
el("dataset-exclude").onclick=()=>updateDatasetSelection(false);
el("dataset-restore").onclick=()=>updateDatasetSelection(true);
el("dataset-preview-close").onclick=()=>{datasetUI.preview=null;visible("dataset-preview",false);};
async function openDatasetPreview(item){
  if(item.missing||item.error||!item.depth){message("此文件元数据不可用",true);return;}
  datasetUI.preview={id:item.id,z:Math.floor(item.depth/2),depth:item.depth,revision:0};
  el("dataset-preview-title").textContent=item.patient_code+" · 影像预览";
  visible("dataset-preview",true);await drawDatasetPreview();
}
async function drawDatasetPreview(){
  const p=datasetUI.preview;if(!p)return;
  const seq=++p.revision;
  const phaseNames=["NCCT","REAL_AP","REAL_PVP","REAL_DP","SYN_AP","SYN_PVP","SYN_DP"];
  el("dataset-preview-z").textContent=(p.z+1)+" / "+p.depth;
  const grid=el("dataset-preview-grid");grid.replaceChildren();
  await Promise.all(phaseNames.map(async phase=>{
    const tile=document.createElement("div");tile.className="phase";
    const caption=document.createElement("span");caption.textContent=phase.replace("_"," ");
    const img=document.createElement("img");img.alt=phase;
    tile.append(caption,img);grid.append(tile);
    try{
      const blob=await api("/admin/dataset/files/"+p.id+"/images/"+phase+"/"+p.z,{binary:true});
      if(datasetUI.preview!==p||p.revision!==seq)return;
      const url=URL.createObjectURL(blob);img.onload=()=>URL.revokeObjectURL(url);
      img.src=url;
    }catch(e){caption.textContent=phase+" · 不可用";}
  }));
}
function stepDatasetPreview(d){
  const p=datasetUI.preview;if(!p)return;
  p.z=Math.max(0,Math.min(p.depth-1,p.z+d));drawDatasetPreview();
}
el("dataset-preview-prev").onclick=()=>stepDatasetPreview(-1);
el("dataset-preview-next").onclick=()=>stepDatasetPreview(1);
el("dataset-preview-grid").addEventListener("wheel",e=>{e.preventDefault();stepDatasetPreview(e.deltaY>0?1:-1);},{passive:false});

let readingTimerInterval=null;
function stopReadingTimer(){
  if(readingTimerInterval!==null){
    clearInterval(readingTimerInterval);
    readingTimerInterval=null;
  }
}
function getActiveReadingMs(){
  if(!study.task)return 0;
  if(study.paused||!study.startTime)return study.elapsedMs;
  return study.elapsedMs+Math.max(0,Date.now()-study.startTime);
}
function syncPauseUI(){
  const pauseBtn=el("pause-reading-btn");
  const resumeBtn=el("resume-reading-btn");
  const overlay=el("reading-pause-overlay");
  const badge=el("timer-badge");
  if(!pauseBtn||!resumeBtn||!overlay)return;
  const canPause=Boolean(study.task&&!viewer.preloadOpen);
  if(!canPause){
    pauseBtn.hidden=false;pauseBtn.disabled=true;
    resumeBtn.hidden=true;overlay.hidden=true;
    badge?.classList.remove("paused");
    return;
  }
  pauseBtn.disabled=false;
  pauseBtn.hidden=study.paused;
  resumeBtn.hidden=!study.paused;
  overlay.hidden=!study.paused;
  if(badge){
    if(study.paused){
      badge.textContent="已暂停";
      badge.classList.add("paused");
      badge.hidden=false;
    }else{
      badge.classList.remove("paused");
      badge.hidden=true;
    }
  }
}
function pauseReading(){
  if(!study.task||viewer.preloadOpen||study.paused)return;
  study.elapsedMs=getActiveReadingMs();
  study.startTime=0;
  study.paused=true;
  stopReadingTimer();
  updateReadingTimer();
  syncPauseUI();
}
function resumeReading(){
  if(!study.task||viewer.preloadOpen||!study.paused)return;
  study.paused=false;
  study.startTime=Date.now();
  syncPauseUI();
  startReadingTimer();
}
el("pause-reading-btn").onclick=pauseReading;
el("resume-reading-btn").onclick=resumeReading;
el("resume-overlay-btn").onclick=resumeReading;
function updateReadingTimer(){
  if(!study.task)return;
  const seconds=Math.max(0,Math.floor(getActiveReadingMs()/1000));
  const minutes=Math.floor(seconds/60);
  const hours=Math.floor(minutes/60);
  const time=hours>0
    ?[hours,minutes%60,seconds%60].map(n=>String(n).padStart(2,"0")).join(":")
    :[minutes,seconds%60].map(n=>String(n).padStart(2,"0")).join(":");
  el("reading-elapsed").textContent=time;
}
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&!study.paused)updateReadingTimer();});
function startReadingTimer(){
  stopReadingTimer();
  updateReadingTimer();
  readingTimerInterval=setInterval(updateReadingTimer,1000);
}
async function refreshReader(){
  const data=await api("/tasks/summary");
  el("reader-summary").textContent="总任务 "+data.total+" 例 · 已评阅 "+data.completed+" 例 · 待评阅 "+data.remaining+" 例";
  const tEl=el("intro-total"),cEl=el("intro-completed"),rEl=el("intro-remaining");
  if(tEl)tEl.textContent=String(data.total);
  if(cEl)cEl.textContent=String(data.completed);
  if(rEl)rEl.textContent=String(data.remaining);
  const progressNode=el("reading-progress");
  if(progressNode)progressNode.textContent="已审阅 "+data.completed+" / "+data.total+" · 剩余 "+data.remaining;
  const empty=data.remaining===0;
  visible("reader-idle",empty||!study.task);
  const btn=el("continue-button");
  if(btn){
    btn.textContent=data.completed>0?"继续评阅":"开始评阅";
    visible("continue-button",!empty);
  }
  el("reader-idle-message").textContent=empty?(data.total>0?"已完成全部评阅任务，感谢您的参与。":"当前暂无已分配的评阅任务。"):"";
  return data;
}
// The viewer swaps complete, decoded phase groups in a single animation frame.
// Cache requests (and decoded images) so a rapid wheel gesture does not refetch.
const PREFETCH_BATCH_DEPTH=12;
const PREFETCH_RADIUS=20;
const DECODED_BUDGET=128*1024*1024;
const COMPRESSED_BUDGET=256*1024*1024;
// Each reader owns one ephemeral CASE cache. Nothing persists between cases.
const viewer={
  cache:new Map(), compressed:new Map(), pending:new Map(), phaseImgs:new Map(),
  shown:null,frame:null,prefetchTimer:null,retryTimer:null,wheel:0,wheelFrame:null,
  wheelAt:0,sliceEpoch:0,direction:1,volumeRetries:0,
  abortController:new AbortController(),
  volumeAvailable:true,volumeState:"idle",volumeLoadedSlices:0,
  volumeSliceWaiters:new Map(),urgentSlices:new Map(),
  preloadOpen:false,preloadEntered:false,preloadStartAt:0,
  preloadBytes:0,preloadTotalBytes:0,preloadTargetSlices:0,
  batchAvailable:true,batchStarted:new Set(),batchQueue:[],batchActive:0,
  singleStarted:new Set(),singleQueue:[],singleActive:0
};
const SLICE_MAP_CELLS=36;
function initSliceMap(){
  const map=el("slice-map");
  if(!map||map.childElementCount===SLICE_MAP_CELLS)return;
  map.replaceChildren();
  for(let i=0;i<SLICE_MAP_CELLS;i++){
    const cell=document.createElement("div");cell.className="slice-cell";map.append(cell);
  }
}
function paintSliceMap(loadedSlices,depth){
  const map=el("slice-map");
  if(!map||!depth)return;
  const ratio=Math.min(1,loadedSlices/depth);
  const half=Math.round((ratio*SLICE_MAP_CELLS)/2);
  const mid=Math.floor(SLICE_MAP_CELLS/2);
  for(let i=0;i<map.children.length;i++){
    const dist=Math.abs(i-mid);
    map.children[i].className="slice-cell"+(dist<=half?(dist<=2?" loaded center":" loaded"):"");
  }
}
function preloadTargetFor(depth){
  return Math.min(depth,Math.max(Math.ceil(depth*0.2),Math.min(depth,31)));
}
function openPreloadWindow(task){
  initSliceMap();
  viewer.preloadOpen=true;viewer.preloadEntered=false;
  viewer.preloadStartAt=performance.now();
  viewer.preloadBytes=0;viewer.preloadTotalBytes=0;
  viewer.preloadTargetSlices=preloadTargetFor(task.depth);
  el("preload-case").textContent=task.public_code;
  el("preload-title").textContent="正在预加载影像（"+task.phases.length+" 期相）";
  el("preload-sub").textContent="中心 ±15 层（≥20%）就绪后自动进入阅片，其余外围切片在后台持续缓冲。";
  el("preload-spinner").className="preload-spinner";
  el("preload-bar").className="preload-bar-fill";
  el("preload-bar").style.width="0%";
  el("preload-slices").textContent="0 / "+task.depth+" 层";
  el("preload-bytes").textContent="0.0 MB";
  el("preload-speed").textContent="连接中…";
  el("preload-note").textContent="加载期间不计入阅片时长";
  el("preload-retry").hidden=true;
  paintSliceMap(0,task.depth);
  visible("preload-backdrop",true);
  el("diagnosis-card").classList.add("is-loading");
  el("reading-elapsed").textContent="00:00";
  el("timer-badge").classList.remove("paused");
  el("timer-badge").textContent="等待影像就绪后计时";
  visible("timer-badge",true);
  syncPauseUI();
}
function updatePreloadProgress(task){
  if(!viewer.preloadOpen)return;
  const target=Math.max(1,viewer.preloadTargetSlices);
  const pct=Math.min(100,(viewer.volumeLoadedSlices/target)*100);
  el("preload-bar").style.width=pct.toFixed(1)+"%";
  el("preload-slices").textContent=viewer.volumeLoadedSlices+" / "+task.depth+" 层";
  const loadedMB=viewer.preloadBytes/1048576;
  const totalMB=viewer.preloadTotalBytes/1048576;
  el("preload-bytes").textContent=totalMB>0
    ?(loadedMB.toFixed(1)+" / "+totalMB.toFixed(1)+" MB")
    :(loadedMB.toFixed(1)+" MB");
  const elapsedS=Math.max(0.15,(performance.now()-viewer.preloadStartAt)/1000);
  const speed=loadedMB/elapsedS;
  if(speed>0.01){
    const remainRatio=Math.max(0,(target-viewer.volumeLoadedSlices)/Math.max(1,task.depth));
    const eta=totalMB>0?Math.max(0,(totalMB*remainRatio)/speed):0;
    el("preload-speed").textContent=speed.toFixed(1)+" MB/s"+(eta>=0.5?" · "+Math.ceil(eta)+"s":"");
  }
  paintSliceMap(viewer.volumeLoadedSlices,task.depth);
}
const PREFETCH_NEXT_CASES=2;
const prefetchPool=new Map();
let prefetchPumpActive=false;
let prefetchPumpEpoch=0;
function clearPrefetchPool(){
  prefetchPumpEpoch++;
  prefetchPumpActive=false;
  for(const entry of prefetchPool.values()){
    entry.abortController.abort();
    entry.blobs.clear();
  }
  prefetchPool.clear();
}
function updateVolumeStatusBar(task=study.task){
  if(!task||task!==study.task)return;
  if(viewer.volumeState==="streaming"){
    setVolumeProgress("后台缓冲 "+viewer.volumeLoadedSlices+"/"+task.depth,false);
    return;
  }
  if(viewer.volumeState!=="done"){
    setVolumeProgress("",false);
    return;
  }
  let readyCount=0,activePct=null;
  for(const entry of prefetchPool.values()){
    if(entry.state==="done")readyCount++;
    else if(entry.state==="streaming"&&activePct===null){
      activePct=Math.min(99,Math.round((entry.loadedSlices/Math.max(1,entry.task.depth))*100));
    }
  }
  if(activePct!==null){
    const prefix=readyCount>0?("已预载下 "+readyCount+" 例 · "):"";
    setVolumeProgress("本例就绪 · "+prefix+"预载下例 "+activePct+"%",false);
  }else if(readyCount>0){
    setVolumeProgress("本例就绪 · 已预载下 "+readyCount+" 例",true);
  }else{
    setVolumeProgress("整卷已就绪",true);
  }
}
function enterReadingWorkspace(task){
  if(viewer.preloadEntered)return;
  viewer.preloadEntered=true;viewer.preloadOpen=false;
  visible("preload-backdrop",false);
  el("diagnosis-card").classList.remove("is-loading");
  visible("timer-badge",false);
  study.elapsedMs=0;
  study.paused=false;
  study.startTime=Date.now();
  syncPauseUI();
  startReadingTimer();
  updateVolumeStatusBar(task);
}
function showPreloadError(detail){
  if(!viewer.preloadOpen)return;
  el("preload-spinner").className="preload-spinner error";
  el("preload-bar").className="preload-bar-fill error";
  el("preload-title").textContent="影像预加载中断";
  el("preload-sub").textContent="网络波动导致传输中断（"+detail+"），请点击重新加载当前病例。";
  el("preload-speed").textContent="连接中断";
  el("preload-note").textContent="计时器保持暂停，请重试";
  el("preload-retry").hidden=false;
}
function wakeSliceWaiters(z){
  const list=viewer.volumeSliceWaiters.get(z);
  if(!list)return;
  viewer.volumeSliceWaiters.delete(z);
  for(const fn of list)fn();
}
function wakeAllSliceWaiters(){
  for(const list of viewer.volumeSliceWaiters.values())for(const fn of list)fn();
  viewer.volumeSliceWaiters.clear();
}
function setVolumeProgress(text,ready=false){
  const node=el("volume-progress");
  if(!node)return;
  node.textContent=text;
  node.classList.toggle("ready",ready);
}
function discardImages(){
  study.generation++;
  viewer.sliceEpoch++;
  viewer.abortController.abort();
  viewer.abortController=new AbortController();
  if(viewer.frame!==null)cancelAnimationFrame(viewer.frame);
  if(viewer.wheelFrame!==null)cancelAnimationFrame(viewer.wheelFrame);
  clearTimeout(viewer.prefetchTimer);
  clearTimeout(viewer.retryTimer);
  viewer.frame=null;viewer.wheelFrame=null;viewer.retryTimer=null;viewer.wheel=0;viewer.shown=null;
  viewer.volumeRetries=0;
  viewer.pending.clear();
  viewer.phaseImgs.clear();
  wakeAllSliceWaiters();
  viewer.urgentSlices.clear();
  viewer.volumeAvailable=true;viewer.volumeState="idle";viewer.volumeLoadedSlices=0;
  viewer.preloadOpen=false;viewer.preloadEntered=false;
  viewer.preloadBytes=0;viewer.preloadTotalBytes=0;viewer.preloadTargetSlices=0;
  visible("preload-backdrop",false);
  el("diagnosis-card")?.classList.remove("is-loading");
  visible("timer-badge",false);
  setVolumeProgress("",false);
  for(const entry of viewer.cache.values())URL.revokeObjectURL(entry.url);
  viewer.cache.clear();viewer.compressed.clear();
  viewer.batchAvailable=true;
  viewer.batchQueue=[];viewer.batchStarted.clear();viewer.batchActive=0;
  viewer.singleQueue=[];viewer.singleStarted.clear();viewer.singleActive=0;
  viewer.direction=1;
  study.images.clear();study.expanded=null;study.transforms.clear();
  study.elapsedMs=0;study.paused=false;
  syncPauseUI();
}
async function startNext(){
  if(study.busy)return;
  try {
    const response=await api("/tasks/next");
    if(!response.task){study.task=null;stopReadingTimer();discardImages();visible("reading",false);visible("reader-idle",true);
      el("reader-idle-message").textContent="当前没有待评阅任务。";await refreshReader();return;}
    discardImages();
    const task=await api("/tasks/"+response.task.id);
    const prefetched=prefetchPool.get(task.id)||null;
    if(prefetched)prefetchPool.delete(task.id);
    study.task=task;study.z=Math.floor(task.depth/2);study.lo=-160;study.hi=240;
    study.startTime=0;study.elapsedMs=0;study.paused=false;
    stopReadingTimer();
    syncPauseUI();
    el("case-number").textContent=task.public_code;
    el("diagnosis-form").reset();syncDiagnosisFields();
    visible("reading",true);visible("reader-idle",false);
    const preReady=prefetched&&prefetched.loadedSlices>=preloadTargetFor(task.depth);
    if(!preReady)openPreloadWindow(task);
    const grid=el("phase-grid");grid.replaceChildren();
    grid.classList.toggle("single",task.phases.length===1);
    grid.classList.remove("focus");
    viewer.phaseImgs.clear();
    task.phases.forEach(phase=>{
      const pane=document.createElement("div");pane.className="phase";
      pane.dataset.phase=phase;
      const heading=document.createElement("span");heading.textContent=phase;
      const img=document.createElement("img");img.alt=phase+" CT";
      img.draggable=false;
      viewer.phaseImgs.set(phase,img);
      pane.append(heading,img);
      pane.addEventListener("dblclick",event=>{
        event.preventDefault();
        study.expanded=study.expanded===phase?null:phase;
        document.querySelectorAll("#phase-grid .phase").forEach(node=>node.classList.toggle("expanded",node.dataset.phase===study.expanded));
        grid.classList.toggle("focus",!!study.expanded);
        if(study.expanded)setZoom(phase,Math.max(1.7,transformFor(phase).zoom));
      });
      let drag=null;
      pane.addEventListener("pointerdown",event=>{
        if(event.button!==0)return;
        const t=transformFor(phase);
        drag={x:event.clientX,y:event.clientY,panX:t.x,panY:t.y};
        pane.setPointerCapture(event.pointerId);
      });
      pane.addEventListener("pointermove",event=>{
        if(!drag)return;
        const t=transformFor(phase);
        t.x=drag.panX+event.clientX-drag.x;
        t.y=drag.panY+event.clientY-drag.y;
        applyTransform(phase);
      });
      const endDrag=()=>{drag=null;};
      pane.addEventListener("pointerup",endDrag);
      pane.addEventListener("pointercancel",endDrag);
      pane.addEventListener("lostpointercapture",endDrag);
      grid.append(pane);
    });
    if(prefetched){
      adoptPrefetchedVolume(prefetched,task,study.generation);
    }else{
      startVolumeStream(task,study.generation);
    }
    await renderImages();
  }catch(err){message(err.message,true);}
}
el("continue-button").onclick=startNext;
function imageKey(phase,z,task=study.task){
  return [task.id,phase,z,study.lo,study.hi].join("|");
}
function rememberCompressed(key,blob,task){
  if(viewer.compressed.has(key))viewer.compressed.delete(key);
  viewer.compressed.set(key,{blob,bytes:blob.size});
  trimCompressedCache(task);
}
function pinnedImageKeys(task){
  const pins=new Set(viewer.pending.keys());
  for(const z of [viewer.shown,study.z]){
    if(z===null)continue;
    for(const phase of task.phases)pins.add(imageKey(phase,z,task));
  }
  return pins;
}
function trimCompressedCache(task){
  let bytes=0;
  for(const item of viewer.compressed.values())bytes+=item.bytes;
  if(bytes<=COMPRESSED_BUDGET)return;
  const pinned=pinnedImageKeys(task);
  for(const [key,item] of viewer.compressed){
    if(bytes<=COMPRESSED_BUDGET)break;
    if(pinned.has(key))continue;
    viewer.compressed.delete(key);bytes-=item.bytes;
  }
}
function trimImageCache(task){
  let bytes=0;
  for(const item of viewer.cache.values())bytes+=item.bytes;
  if(bytes<=DECODED_BUDGET)return;
  const pinned=pinnedImageKeys(task);
  for(const [key,item] of viewer.cache){
    if(bytes<=DECODED_BUDGET)break;
    if(pinned.has(key))continue;
    URL.revokeObjectURL(item.url);
    viewer.cache.delete(key);bytes-=item.bytes;
  }
}
async function cachedSlice(task,phase,z,epoch){
  const key=imageKey(phase,z,task);
  if(viewer.cache.has(key)){
    const item=viewer.cache.get(key);
    viewer.cache.delete(key);viewer.cache.set(key,item);
    return item;
  }
  if(viewer.pending.has(key))return viewer.pending.get(key);
  const promise=(async()=>{
    let compressed=viewer.compressed.get(key);
    let blob=compressed?.blob;
    if(!blob){
      blob=await api("/tasks/"+task.id+"/images/"+phase+"/"+z+
        "?lo="+encodeURIComponent(study.lo)+"&hi="+encodeURIComponent(study.hi),
        {binary:true,signal:viewer.abortController.signal});
      if(epoch!==study.generation||study.task?.id!==task.id)return null;
      rememberCompressed(key,blob,task);
    }else{
      viewer.compressed.delete(key);viewer.compressed.set(key,compressed);
    }
    const url=URL.createObjectURL(blob);
    try{
      const preload=new Image();
      preload.src=url;
      if(preload.decode)await preload.decode();
      else await new Promise((resolve,reject)=>{
        if(preload.complete){preload.naturalWidth?resolve():reject(new Error("Invalid CT image"));return;}
        preload.onload=resolve;preload.onerror=()=>reject(new Error("Invalid CT image"));
      });
      if(epoch!==study.generation||study.task?.id!==task.id){
        URL.revokeObjectURL(url);return null;
      }
      const item={url,image:preload,bytes:(preload.naturalWidth||512)*(preload.naturalHeight||512)*4};
      viewer.cache.set(key,item);
      trimImageCache(task);
      return item;
    }catch(err){URL.revokeObjectURL(url);throw err;}
  })();
  viewer.pending.set(key,promise);
  try{return await promise;}
  finally{if(viewer.pending.get(key)===promise)viewer.pending.delete(key);}
}
function readBatchEnvelope(buffer,task,start,end){
  const view=new DataView(buffer);
  if(buffer.byteLength<4)throw Error("Truncated batch response");
  const headerLength=view.getUint32(0,true);
  if(headerLength>65536||headerLength+4>buffer.byteLength)throw Error("Invalid batch header");
  const header=JSON.parse(new TextDecoder().decode(new Uint8Array(buffer,4,headerLength)));
  if(header.version!==1||!Array.isArray(header.images))throw Error("Unsupported batch format");
  const expected=(end-start)*task.phases.length;
  if(header.images.length!==expected)throw Error("Incomplete batch");
  const payloadStart=4+headerLength;
  const mime=header.mime||"image/png";
  const result=new Map();
  for(const item of header.images){
    if(!task.phases.includes(item.phase)||!Number.isInteger(item.z)
       ||item.z<start||item.z>=end||!Number.isInteger(item.offset)
       ||!Number.isInteger(item.length)||item.offset<0||item.length<8
       ||payloadStart+item.offset+item.length>buffer.byteLength)
      throw Error("Invalid batch image metadata");
    const key=imageKey(item.phase,item.z,task);
    if(result.has(key))throw Error("Duplicate batch image");
    result.set(key,new Blob([buffer.slice(payloadStart+item.offset,
      payloadStart+item.offset+item.length)],{type:mime}));
  }
  if(result.size!==expected)throw Error("Invalid batch count");
  return result;
}
function makeStreamReader(reader,onBytes){
  const chunks=[];let total=0,headOffset=0;
  return {
    async readExact(n){
      while(total<n){
        const {value,done}=await reader.read();
        if(done)throw Error("Truncated volume stream");
        if(value&&value.byteLength){
          chunks.push(value);total+=value.byteLength;
          if(onBytes)onBytes(value.byteLength);
        }
      }
      if(chunks.length&&chunks[0].byteLength-headOffset>=n){
        const first=chunks[0];
        const out=first.subarray(headOffset,headOffset+n);
        headOffset+=n;total-=n;
        if(headOffset===first.byteLength){chunks.shift();headOffset=0;}
        return out;
      }
      const out=new Uint8Array(n);let pos=0;
      while(pos<n){
        const first=chunks[0];
        const avail=first.byteLength-headOffset;
        const take=Math.min(avail,n-pos);
        out.set(first.subarray(headOffset,headOffset+take),pos);
        pos+=take;headOffset+=take;total-=take;
        if(headOffset===first.byteLength){chunks.shift();headOffset=0;}
      }
      return out;
    }
  };
}
function sliceCached(task,z){
  return task.phases.every(phase=>{
    const key=imageKey(phase,z,task);
    return viewer.cache.has(key)||viewer.compressed.has(key);
  });
}
function waitForStreamSlice(task,z,epoch,timeoutMs=2500){
  if(sliceCached(task,z)||viewer.volumeState!=="streaming")return Promise.resolve();
  return new Promise(resolve=>{
    const done=()=>{clearTimeout(timer);resolve();};
    const timer=setTimeout(()=>{
      const list=viewer.volumeSliceWaiters.get(z);
      if(list){
        const idx=list.indexOf(done);
        if(idx>=0)list.splice(idx,1);
      }
      resolve();
    },timeoutMs);
    if(!viewer.volumeSliceWaiters.has(z))viewer.volumeSliceWaiters.set(z,[]);
    viewer.volumeSliceWaiters.get(z).push(done);
    if(epoch!==study.generation||task!==study.task)done();
  });
}
async function fetchUrgentVolumeSlice(task,z,epoch){
  if(sliceCached(task,z)||!viewer.volumeAvailable)return;
  if(viewer.urgentSlices.has(z))return viewer.urgentSlices.get(z);
  const promise=(async()=>{
    try{
      const response=await fetch("/api/rct/tasks/"+task.id+"/volume/slice/"+z,{
        headers:{Authorization:"Bearer "+study.token},
        cache:"no-store",signal:viewer.abortController.signal
      });
      if(!response.ok)return;
      const items=readBatchEnvelope(await response.arrayBuffer(),task,z,z+1);
      if(epoch!==study.generation||task!==study.task)return;
      for(const [key,blob] of items){
        if(!viewer.compressed.has(key))rememberCompressed(key,blob,task);
      }
      wakeSliceWaiters(z);
    }catch{}
  })();
  viewer.urgentSlices.set(z,promise);
  try{await promise;}
  finally{if(viewer.urgentSlices.get(z)===promise)viewer.urgentSlices.delete(z);}
}
function createVolumeEntry(task){
  return {
    task,state:"streaming",loadedSlices:0,bytes:0,totalBytes:0,
    blobs:new Map(),abortController:new AbortController(),
    onSlice:null,onDone:null,onFallback:null,onError:null,onUnauthorized:null
  };
}
function streamW4VInto(entry,url){
  const task=entry.task;
  (async()=>{
    let stallTimer=null;
    let stalled=false;
    const armStall=()=>{
      clearTimeout(stallTimer);
      stallTimer=setTimeout(()=>{stalled=true;entry.abortController.abort();},15000);
    };
    try{
      armStall();
      const response=await fetch(url,{
        headers:{Authorization:"Bearer "+study.token},
        cache:"no-store",signal:entry.abortController.signal
      });
      if(response.status===401){
        clearTimeout(stallTimer);
        entry.state="error";
        if(entry.onUnauthorized)entry.onUnauthorized();
        return;
      }
      if(response.status===404||response.status===405||response.status===422||response.status===501||!response.body){
        clearTimeout(stallTimer);
        entry.state="fallback";
        if(entry.onFallback)entry.onFallback();
        return;
      }
      if(!response.ok){
        clearTimeout(stallTimer);
        let detail="HTTP "+response.status;
        try{const body=await response.json();if(body?.detail)detail+=": "+body.detail;}catch{}
        throw Error(detail);
      }
      entry.totalBytes=Number(response.headers.get("Content-Length")||0);
      const stream=makeStreamReader(response.body.getReader(),n=>{entry.bytes+=n;armStall();});
      const prefix=await stream.readExact(8);
      if(prefix[0]!==87||prefix[1]!==52||prefix[2]!==86||prefix[3]!==49)
        throw Error("Invalid W4V magic");
      const headerLen=new DataView(prefix.buffer,prefix.byteOffset+4,4).getUint32(0,true);
      if(headerLen<2||headerLen>16*1024*1024)throw Error("Invalid W4V header");
      const header=JSON.parse(new TextDecoder().decode(await stream.readExact(headerLen)));
      if(header.v!==1||header.depth!==task.depth||!Array.isArray(header.phases)
         ||header.phases.length!==task.phases.length)
        throw Error("Incompatible W4V header");
      const mime=header.mime||"image/webp";
      const sliceCount=new Map();
      for(const fr of header.frames){
        const raw=await stream.readExact(fr.l);
        if(entry.abortController.signal.aborted)return;
        const phase=header.phases[fr.p];
        entry.blobs.set(phase+"|"+fr.z,new Blob([raw],{type:mime}));
        const count=(sliceCount.get(fr.z)||0)+1;
        sliceCount.set(fr.z,count);
        if(count===header.phases.length){
          entry.loadedSlices++;
          if(entry.onSlice)entry.onSlice(fr.z,header.phases);
        }
      }
      clearTimeout(stallTimer);
      if(entry.abortController.signal.aborted)return;
      entry.state="done";
      if(entry.onDone)entry.onDone();
    }catch(err){
      clearTimeout(stallTimer);
      if(!stalled&&(entry.abortController.signal.aborted||err?.name==="AbortError"))return;
      entry.state="error";
      if(entry.onError)entry.onError(stalled?Error("传输停滞超时"):err);
    }
  })();
}
function bindActiveVolumeEntry(entry,task,epoch){
  viewer.abortController.signal.addEventListener("abort",()=>entry.abortController.abort(),{once:true});
  const syncSlice=(z,phases)=>{
    if(epoch!==study.generation||task!==study.task)return;
    for(const phase of phases){
      const blob=entry.blobs.get(phase+"|"+z);
      const key=imageKey(phase,z,task);
      if(blob&&!viewer.compressed.has(key))rememberCompressed(key,blob,task);
    }
    viewer.volumeLoadedSlices=entry.loadedSlices;
    viewer.preloadBytes=entry.bytes;
    viewer.preloadTotalBytes=entry.totalBytes;
    updatePreloadProgress(task);
    if(viewer.preloadEntered)updateVolumeStatusBar(task);
    wakeSliceWaiters(z);
    if(Math.abs(z-study.z)<=2){
      for(const ph of task.phases)cachedSlice(task,ph,z,epoch).catch(()=>{});
    }
    if(!viewer.preloadEntered&&viewer.volumeLoadedSlices>=viewer.preloadTargetSlices){
      enterReadingWorkspace(task);
    }
  };
  entry.onSlice=syncSlice;
  entry.onUnauthorized=()=>{
    if(epoch!==study.generation||task!==study.task)return;
    study.token=null;sessionStorage.removeItem("rct-token");clearPrefetchPool();discardImages();showLogin();
  };
  entry.onFallback=()=>{
    if(epoch!==study.generation||task!==study.task)return;
    viewer.volumeAvailable=false;viewer.volumeState="fallback";
    setVolumeProgress("",false);wakeAllSliceWaiters();scheduleCasePrefetch();
  };
  entry.onDone=()=>{
    if(epoch!==study.generation||task!==study.task)return;
    viewer.volumeLoadedSlices=entry.loadedSlices;
    viewer.preloadBytes=entry.bytes;
    viewer.preloadTotalBytes=entry.totalBytes;
    viewer.volumeState="done";
    if(!viewer.preloadEntered)enterReadingWorkspace(task);
    updateVolumeStatusBar(task);
    wakeAllSliceWaiters();
    pumpUpcomingPrefetch();
  };
  entry.onError=err=>{
    if(epoch!==study.generation||task!==study.task)return;
    if(!viewer.preloadEntered){
      if(viewer.volumeRetries<2){
        viewer.volumeRetries++;
        const delay=viewer.volumeRetries*800;
        el("preload-note").textContent="网络波动，正在自动重连（"+viewer.volumeRetries+"/2）…";
        clearTimeout(viewer.retryTimer);
        viewer.retryTimer=setTimeout(()=>{
          viewer.retryTimer=null;
          if(epoch!==study.generation||task!==study.task||viewer.preloadEntered)return;
          startVolumeStream(task,epoch);
        },delay);
        return;
      }
      viewer.volumeState="error";
      wakeAllSliceWaiters();
      showPreloadError(err.message||"网络错误");
      return;
    }
    viewer.volumeAvailable=false;viewer.volumeState="fallback";
    setVolumeProgress("",false);wakeAllSliceWaiters();scheduleCasePrefetch();
  };
}
function adoptPrefetchedVolume(entry,task,epoch){
  // Adopt blobs already downloaded while the physician was reading the previous case.
  prefetchPumpEpoch++;
  prefetchPumpActive=false;
  viewer.volumeAvailable=true;
  viewer.volumeLoadedSlices=entry.loadedSlices;
  viewer.preloadBytes=entry.bytes;
  viewer.preloadTotalBytes=entry.totalBytes;
  viewer.preloadTargetSlices=preloadTargetFor(task.depth);
  for(const [pz,blob] of entry.blobs){
    const sep=pz.indexOf("|");
    const key=imageKey(pz.slice(0,sep),Number(pz.slice(sep+1)),task);
    if(!viewer.compressed.has(key))rememberCompressed(key,blob,task);
  }
  if(entry.state==="done"){
    viewer.volumeState="done";
    enterReadingWorkspace(task);
    updateVolumeStatusBar(task);
    warmDecodeNeighbors(task,study.z,epoch);
    pumpUpcomingPrefetch();
    return;
  }
  if(entry.state==="streaming"){
    viewer.volumeState="streaming";
    bindActiveVolumeEntry(entry,task,epoch);
    if(entry.loadedSlices>=viewer.preloadTargetSlices){
      enterReadingWorkspace(task);
    }else{
      updatePreloadProgress(task);
    }
    return;
  }
  startVolumeStream(task,epoch);
}
function startVolumeStream(task,epoch){
  if(!viewer.volumeAvailable)return;
  viewer.volumeState="streaming";
  viewer.volumeLoadedSlices=0;
  viewer.preloadBytes=0;
  viewer.preloadStartAt=performance.now();
  updateVolumeStatusBar(task);
  const entry=createVolumeEntry(task);
  bindActiveVolumeEntry(entry,task,epoch);
  streamW4VInto(entry,"/api/rct/tasks/"+task.id+"/volume");
}
async function pumpUpcomingPrefetch(){
  if(prefetchPumpActive||!study.task||viewer.volumeState!=="done"||!study.token)return;
  const runEpoch=++prefetchPumpEpoch;
  prefetchPumpActive=true;
  try{
    const data=await api("/tasks/upcoming?limit="+PREFETCH_NEXT_CASES);
    if(runEpoch!==prefetchPumpEpoch||!study.task||viewer.volumeState!=="done")return;
    const upcoming=data.tasks||[];
    const keepIds=new Set(upcoming.map(t=>t.id));
    for(const [id,entry] of prefetchPool){
      if(!keepIds.has(id)){entry.abortController.abort();entry.blobs.clear();prefetchPool.delete(id);}
    }
    for(const nextTask of upcoming){
      if(runEpoch!==prefetchPumpEpoch||!study.task||viewer.volumeState!=="done")return;
      const existing=prefetchPool.get(nextTask.id);
      if(existing&&(existing.state==="done"||existing.state==="streaming"))continue;
      const entry=createVolumeEntry(nextTask);
      prefetchPool.set(nextTask.id,entry);
      await new Promise(resolve=>{
        entry.onSlice=()=>updateVolumeStatusBar();
        entry.onDone=()=>{updateVolumeStatusBar();resolve();};
        entry.onFallback=()=>{prefetchPool.delete(nextTask.id);updateVolumeStatusBar();resolve();};
        entry.onError=()=>{prefetchPool.delete(nextTask.id);updateVolumeStatusBar();resolve();};
        entry.onUnauthorized=()=>{prefetchPool.delete(nextTask.id);resolve();};
        streamW4VInto(entry,"/api/rct/tasks/"+nextTask.id+"/volume?prefetch=1");
      });
    }
    updateVolumeStatusBar();
  }catch{}
  finally{if(runEpoch===prefetchPumpEpoch)prefetchPumpActive=false;}
}
el("preload-retry").onclick=()=>{
  if(!study.task)return;
  const task=study.task;
  viewer.volumeRetries=0;
  viewer.volumeAvailable=true;
  openPreloadWindow(task);
  startVolumeStream(task,study.generation);
  renderImages();
};
function prefetchPriority(task,z){
  const delta=z-study.z;
  return Math.abs(delta)-(Math.sign(delta)===viewer.direction?0.25:0);
}
function buildPrefetchQueues(task){
  // Reprioritize outstanding work whenever a physician changes viewing direction.
  const blocks=[];
  for(let start=0;start<task.depth;start+=PREFETCH_BATCH_DEPTH){
    const end=Math.min(task.depth,start+PREFETCH_BATCH_DEPTH);
    const center=(start+end-1)/2;
    const distance=Math.max(0,Math.abs(center-study.z)-(end-start)/2);
    const stage=distance<=PREFETCH_RADIUS?0:1;
    const direction=(center-study.z)*viewer.direction>=0?0:1;
    blocks.push({start,end,stage,distance,direction});
  }
  blocks.sort((a,b)=>a.stage-b.stage||a.distance-b.distance||
    a.direction-b.direction||a.start-b.start);
  viewer.batchQueue=blocks.filter(b=>!viewer.batchStarted.has(b.start));
  if(!viewer.batchAvailable){
    const zs=Array.from({length:task.depth},(_,z)=>z);
    zs.sort((a,b)=>prefetchPriority(task,a)-prefetchPriority(task,b));
    viewer.singleQueue=[];
    for(const z of zs)for(const phase of task.phases){
      const key=imageKey(phase,z,task);
      if(!viewer.singleStarted.has(key)&&!viewer.compressed.has(key))
        viewer.singleQueue.push({phase,z,key});
    }
  }
}
function scheduleCasePrefetch(){
  if(!study.task||viewer.volumeState==="streaming"||viewer.volumeState==="done")return;
  const epoch=study.generation,task=study.task;
  clearTimeout(viewer.prefetchTimer);
  viewer.prefetchTimer=setTimeout(()=>{
    if(epoch!==study.generation||task!==study.task)return;
    buildPrefetchQueues(task);
    pumpCasePrefetch(task,epoch);
  },90);
}
function pumpCasePrefetch(task,epoch){
  if(epoch!==study.generation||task!==study.task)return;
  if(!viewer.batchAvailable){
    while(viewer.singleActive<2&&viewer.singleQueue.length&&viewer.pending.size<6){
      const work=viewer.singleQueue.shift();
      if(viewer.compressed.has(work.key)||viewer.singleStarted.has(work.key))continue;
      viewer.singleStarted.add(work.key);viewer.singleActive++;
      cachedSlice(task,work.phase,work.z,epoch).catch(()=>{}).finally(()=>{
        if(epoch!==study.generation)return;
        viewer.singleActive--;
        pumpCasePrefetch(task,epoch);
      });
    }
    return;
  }
  while(viewer.batchActive<2&&viewer.batchQueue.length&&viewer.pending.size<6){
    const work=viewer.batchQueue.shift();
    if(viewer.batchStarted.has(work.start))continue;
    viewer.batchStarted.add(work.start);
    viewer.batchActive++;
    const url="/api/rct/tasks/"+task.id+"/images/batch?start="+work.start+
      "&end="+work.end+"&lo="+encodeURIComponent(study.lo)+
      "&hi="+encodeURIComponent(study.hi);
    (async()=>{
      const response=await fetch(url,{
        headers:{Authorization:"Bearer "+study.token},
        cache:"no-store",signal:viewer.abortController.signal
      });
      if(response.status===404||response.status===405||response.status===501){
        viewer.batchAvailable=false;return;
      }
      if(!response.ok)throw Error("Batch HTTP "+response.status);
      const items=readBatchEnvelope(await response.arrayBuffer(),task,work.start,work.end);
      if(epoch!==study.generation||task!==study.task)return;
      for(const [key,blob] of items){
        if(!viewer.compressed.has(key))rememberCompressed(key,blob,task);
      }
      // Decode the immediate neighborhood only; retain the rest as compressed PNG.
      for(let z=Math.max(work.start,study.z-2);z<Math.min(work.end,study.z+3);z++)
        for(const phase of task.phases)cachedSlice(task,phase,z,epoch).catch(()=>{});
    })().catch(()=>{}).finally(()=>{
      if(epoch!==study.generation)return;
      viewer.batchActive--;
      if(!viewer.batchAvailable)buildPrefetchQueues(task);
      pumpCasePrefetch(task,epoch);
    });
  }
}
function warmDecodeNeighbors(task,centerZ,epoch){
  // Pre-decode adjacent slices already in local compressed memory so wheel scrolling stays 60fps.
  const dir=viewer.direction||1;
  const offsets=[dir,2*dir,3*dir,-dir];
  for(const d of offsets){
    const nz=centerZ+d;
    if(nz<0||nz>=task.depth)continue;
    for(const phase of task.phases){
      const key=imageKey(phase,nz,task);
      if(!viewer.cache.has(key)&&!viewer.pending.has(key)&&viewer.compressed.has(key)){
        cachedSlice(task,phase,nz,epoch).catch(()=>{});
      }
    }
  }
}
async function renderImages(){
  if(!study.task)return;
  const epoch=study.generation,request=++viewer.sliceEpoch;
  const task=study.task,z=study.z;
  el("slice-position").textContent=(z+1)+" / "+task.depth;
  el("slice-prev").disabled=z===0;
  el("slice-next").disabled=z>=task.depth-1;
  if(!sliceCached(task,z)&&viewer.volumeAvailable&&viewer.volumeState==="streaming"){
    if(Math.abs(z-Math.floor(task.depth/2))<=1){
      await waitForStreamSlice(task,z,epoch,2500);
    }else{
      await fetchUrgentVolumeSlice(task,z,epoch);
    }
    if(epoch!==study.generation||task!==study.task||request!==viewer.sliceEpoch)return;
  }
  if(viewer.volumeState==="error"&&!viewer.preloadEntered)return;
  const phaseImages=await Promise.allSettled(task.phases.map(async phase=>({
    phase,item:await cachedSlice(task,phase,z,epoch)
  })));
  if(epoch!==study.generation||task!==study.task||request!==viewer.sliceEpoch)return;
  const failed=phaseImages.find(p=>p.status!=="fulfilled"||!p.value.item);
  if(failed){
    if(!viewer.preloadEntered){
      const reason=failed.status==="rejected"?(failed.reason?.message||"切片加载失败"):"切片加载失败";
      viewer.volumeState="error";
      showPreloadError(reason);
      return;
    }
    message("切片加载失败，保留上一帧。请稍后重试。",true);
    scheduleCasePrefetch();
    return;
  }
  if(viewer.frame!==null)cancelAnimationFrame(viewer.frame);
  viewer.frame=requestAnimationFrame(()=>{
    viewer.frame=null;
    if(epoch!==study.generation||task!==study.task||request!==viewer.sliceEpoch)return;
    for(const {value:{phase,item}} of phaseImages){
      const img=viewer.phaseImgs.get(phase);
      if(img&&img.src!==item.url)img.src=item.url;
    }
    viewer.shown=z;
    if(!viewer.preloadEntered&&!viewer.volumeAvailable){
      enterReadingWorkspace(task);
    }
    warmDecodeNeighbors(task,z,epoch);
    trimImageCache(task);
    scheduleCasePrefetch();
  });
}
function moveSlice(delta){
  if(!study.task||el("reading").hidden||viewer.preloadOpen)return;
  const next=Math.min(study.task.depth-1,Math.max(0,study.z+delta));
  if(next===study.z)return;
  viewer.direction=delta>0?1:-1;
  study.z=next;
  renderImages();
}
el("slice-prev").onclick=()=>moveSlice(-1);
el("slice-next").onclick=()=>moveSlice(1);
function transformFor(phase){
  if(!study.transforms.has(phase))study.transforms.set(phase,{zoom:1,x:0,y:0});
  return study.transforms.get(phase);
}
function applyTransform(phase){
  const img=viewer.phaseImgs.get(phase);if(!img)return;
  const t=transformFor(phase);
  img.style.transform="translate("+t.x+"px, "+t.y+"px) scale("+t.zoom+")";
}
function setZoom(phase,value){
  const t=transformFor(phase);
  t.zoom=Math.max(1,Math.min(6,value));
  if(t.zoom===1){t.x=0;t.y=0;}
  applyTransform(phase);
}
el("phase-grid").addEventListener("wheel",e=>{
  if(!study.task||el("reading").hidden||study.paused)return;
  e.preventDefault();
  const pane=e.target.closest(".phase");
  if(e.ctrlKey||e.metaKey||e.shiftKey){
    if(pane)setZoom(pane.dataset.phase,transformFor(pane.dataset.phase).zoom*(e.deltaY<0?1.15:1/1.15));
    return;
  }
  // Normalize browser wheel modes, then coalesce touchpad bursts per frame.
  const amount=e.deltaY*(e.deltaMode===1?16:e.deltaMode===2?480:1);
  const now=performance.now();
  if(now-viewer.wheelAt>180)viewer.wheel=0;
  viewer.wheelAt=now;
  viewer.wheel+=amount;
  if(viewer.wheelFrame!==null)return;
  viewer.wheelFrame=requestAnimationFrame(()=>{
    viewer.wheelFrame=null;
    const steps=Math.trunc(viewer.wheel/55);
    if(!steps)return;
    viewer.wheel-=steps*55;
    moveSlice(Math.max(-3,Math.min(3,steps)));
  });
},{passive:false});
document.addEventListener("keydown",e=>{
  if(!study.task||el("reading").hidden||study.paused||["INPUT","TEXTAREA","SELECT"].includes(document.activeElement?.tagName))return;
  if(e.key==="ArrowUp"||e.key==="ArrowDown"){e.preventDefault();moveSlice(e.key==="ArrowDown"?1:-1);}
});
function syncDiagnosisFields(){
  const form=el("diagnosis-form");
  const present=form.querySelector('input[name="lesion_visible"]:checked')?.value;
  const rated=present==="yes"||present==="unsure";
  for(const [field,id] of [["lesion_nature","nature-field"],
                          ["diagnosis","diagnosis-field"]]){
    const section=el(id);
    section.disabled=!rated;
    section.classList.toggle("disabled",!rated);
    if(!rated)form.querySelectorAll('input[name="'+field+'"]').forEach(input=>input.checked=false);
  }
}
el("diagnosis-form").querySelectorAll('input[name="lesion_visible"]').forEach(r=>r.onchange=syncDiagnosisFields);
function makeSubmissionKey(){
  if(window.crypto&&typeof window.crypto.randomUUID==="function"){
    return window.crypto.randomUUID()+"-"+Date.now();
  }
  const bytes=new Uint8Array(16);
  if(window.crypto&&typeof window.crypto.getRandomValues==="function"){
    window.crypto.getRandomValues(bytes);
  }else{
    for(let i=0;i<bytes.length;i++)bytes[i]=Math.floor(Math.random()*256);
  }
  return Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("")+"-"+Date.now();
}
el("diagnosis-form").onsubmit=async e=>{
  e.preventDefault();
  if(!study.task||study.busy||viewer.preloadOpen||study.paused)return;
  const values=formData(e.currentTarget);
  if(values.lesion_visible==="yes"&&
     (!values.lesion_nature||!values.diagnosis)){
    message("存在病灶时，请完成病灶性质与主要疾病类型判断",true);return;
  }
  if(!values.diagnostic_confidence){
    message("请完成诊断信心评分",true);return;
  }
  study.busy=true;el("submit-button").disabled=true;
  const id=study.task.id;
  // Preserve the exact key and answer for idempotent retry on network failure.
  const key="rct-pending-"+id;
  try{
    const payload={
      submission_key: makeSubmissionKey(),
      lesion_visible:values.lesion_visible,
      lesion_nature:values.lesion_nature||null,
      diagnosis:values.diagnosis||null,
      diagnostic_confidence:Number(values.diagnostic_confidence),
      client_active_seconds:Math.max(0,getActiveReadingMs()/1000)
    };
    const pending=JSON.parse(sessionStorage.getItem(key)||"null");
    const submitted=pending||payload;
    sessionStorage.setItem(key,JSON.stringify(submitted));
    await api("/tasks/"+id+"/submit",{method:"POST",body:submitted});
    sessionStorage.removeItem(key);
    study.task=null;stopReadingTimer();discardImages();visible("reading",false);
    study.busy=false;
    await refreshReader();await startNext();
  }catch(err){message("提交未确认，当前任务保留。请检查网络后再次点击提交："+err.message,true);}
  finally{study.busy=false;el("submit-button").disabled=false;}
};
(async()=>{if(study.token){try{await enter();return;}catch{study.token=null;sessionStorage.removeItem("rct-token");}}showLogin();})();
