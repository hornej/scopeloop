"use strict";
const $ = id => document.getElementById(id);
const names = {logic:"Logic analyzer",scope:"Oscilloscope",supply:"Power supply",camera:"Camera",portal_hub:"Portal Hub",replay:"Offline self-test",analyze:"OpenAI analysis"};
const labels = {waiting:"Needs handoff",queued:"Queued",running:"Running",complete:"Complete",failed:"Failed",cancelled:"Cancelled",interrupted:"Interrupted"};
const endpoint = location.origin + "/mcp";
let state, busy=false, noticeTimer, selected;
function el(tag, text, css) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (css) node.className=css;
    return node;
}
function button(text, fn, css) {
    const b = el("button",text,css);
    b.onclick = async () => {
        if (busy) return;
        b.disabled=busy=true;
        try { await fn(); } catch (e) { report(e.message); }
        finally { b.disabled=busy=false; }
    };
    return b;
}
function report(text) {
    if ($("modal").open) { $("error").textContent=text; return; }
    clearTimeout(noticeTimer);
    $("notice").textContent=text;
    noticeTimer=setTimeout(()=>{$("notice").textContent="";},5000);
}
function show(title) {
    selected=null;
    $("modal").classList.remove("preview");
    $("title").textContent=title;
    $("error").textContent="";
    $("content").replaceChildren();
    if (!$("modal").open) $("modal").showModal();
    return $("content");
}
const date = t => new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});
async function request(url, data) {
    const r = await fetch(url, data ? {method:"POST",headers:{"Content-Type":"application/json","X-ScopeLoop":"dashboard"},body:JSON.stringify(data)} : {});
    if (!r.ok) throw Error(r.status===403 ? "Access denied" : (await r.json().catch(()=>({}))).error || "Unable to contact the bench");
    return r.json();
}
async function change(action, data) {
    const res=await request("/action",{action,...data});
    $("modal").close();
    await refresh();
    return res;
}
function instrument(kind, info) {
    const card=el("article");
    const hold=state.reservations.find(r=>r.kind===kind);
    const active=state.jobs.find(j=>j.kind===kind && j.state==="running");
    const head=el("div",undefined,"bar"), left=el("div");
    left.append(el("h2",names[kind]),el("p",info.type));
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("viewBox","0 0 40 30");
    const trace=document.createElementNS(svg.namespaceURI,"path");
    trace.setAttribute("fill","none"); trace.setAttribute("stroke","currentColor");
    trace.setAttribute("stroke-width","2.4");
    trace.setAttribute("d",({logic:"M1 23H8V6H20V23H30V6H39",scope:"M1 15Q6 -7 11 15T21 15T31 15Q35 30 39 15",supply:"M1 10H39M1 20H9M16 20H24M31 20H39",camera:"M3 6H26V24H3Z M26 12L37 6V24L26 18Z M8 11H13",portal_hub:"M1 18H10L28 6M28 18H39M7 24H33"})[kind]);
    svg.append(trace); head.append(left,svg);
    const foot=el("div",undefined,"bar");
    foot.append(el("span",active?"Running":hold?"Reserved":"Unreserved","tag "+(active?"running":hold?"held":"")));
    const mine=hold?.owner===state.login;
    if(kind==="camera" && info.allowed) {
        card.id="camera";
        const waiting=state.jobs.find(j=>j.kind===kind && j.state==="waiting");
        const job=active||waiting;
        foot.append(button(active?"View preview":waiting?"Review request":"Request preview",async()=>{
            const j=job||await change("submit",{workflow:kind,parameters:{},request_id:crypto.randomUUID()});
            await details(j.id);
        },"primary"));
    } else if(info.allowed && (mine || (!hold && !active))) {
        foot.append(button(mine?"Release":"Reserve 15 min",()=>change("reserve",{resource:kind,minutes:mine?0:15})));
    }
    card.append(head,foot);
    if(hold) card.append(el("p",hold.owner+" until "+date(hold.until)));
    if(active) card.append(el("p","Running for "+active.owner));
    return card;
}
function renderJobs() {
    const mode=$("filter").value;
    const rows=state.jobs.filter(j=>mode==="all" || (mode==="mine"? j.owner===state.login : j.state==="waiting"));
    $("jobs").replaceChildren();
    $("count").textContent=rows.length;
    if(!rows.length) $("jobs").append(el("p","No matching jobs","empty"));
    for (const j of rows) {
        const row=button("",()=>details(j.id),"row");
        const name=el("span");
        name.append(el("strong",names[j.kind]),el("small",j.id.slice(0,10)));
        row.append(name,el("span",labels[j.state],"tag "+j.state),el("span",j.owner),el("span",date(j.created)),el("span","›"));
        $("jobs").append(row);
    }
}
async function refresh() {
    try {
        const next=await request("/status");
        $("health").className="";
        $("health").textContent="Server online";
        if(JSON.stringify(state)===JSON.stringify(next)) return;
        const firstLoad=!state;
        state=next;
        $("version").textContent="v"+state.version;
        $("identity").textContent=state.login+" · "+state.role;
        $("access").hidden=state.role!=="admin";
        $("instruments").replaceChildren(...Object.entries(state.workflows).filter(([,v])=>v.handoff_required).map(([k,v])=>instrument(k,v)));
        renderJobs();
        if(firstLoad && location.hash==="#camera" && $("camera")) {
            const pending=state.jobs.find(j=>j.kind==="camera" && j.state==="waiting");
            if(pending) await details(pending.id);
            else $("camera").scrollIntoView({block:"nearest"});
        }
        if (selected && $("modal").open && state.jobs.find(j=>j.id===selected.id)?.state!==selected.state) {
            await details(selected.id);
        }
    } catch (e) {
        $("health").textContent="Disconnected · stale data";
        $("health").className="offline";
        if ($("modal").open && $("modal").classList.contains("preview")) {
            $("modal").close();
            report("Lost connection to the camera. Reopen the preview when the bench is online.");
        }
    }
}
function field(text,control) {
    const label=el("label",text);
    label.append(control);
    return label;
}
function options(entries) {
    const s=el("select");
    for(const [value,text] of entries) s.add(new Option(text,value));
    return s;
}
function newJob() {
    const pane=show("New job");
    const type=options(Object.keys(state.workflows).filter(k=>state.workflows[k].allowed).map(k=>[k,names[k]]));
    const input=el("div"), submit=el("div",undefined,"actions");
    pane.append(field("Workflow",type),input,submit);
    type.onchange=()=>{
        const k=type.value, info=state.workflows[k];
        input.replaceChildren();
        const recipe=el("textarea"),prompt=el("input");
        let choice;
        recipe.rows=9;
        if(k==="logic") {
            choice=options(Object.keys(info.recipes).map(v=>[v,v]));
            choice.onchange=()=>{recipe.value=JSON.stringify(Object.fromEntries(info.recipes[choice.value].map(v=>[v,""])),null,2);};
            choice.onchange();
            input.append(field("Recipe",choice),field("Run metadata (JSON)",recipe));
        } else if(k==="scope") {
            recipe.value=JSON.stringify({kind:"noise_floor",channel:"CH1",signal:"",probe:"",connection:"",ground:"",limitations:[]},null,2);
            input.append(field("Scope recipe (JSON)",recipe));
        } else if(k==="portal_hub") {
            const examples={
                status:{},listen:{bitrate:500000,data_bitrate:2000000,duration_ms:1000,limit:128},
                pulse:{channel:1,duration_ms:100,confirm:false},
                send:{bitrate:500000,can_id:null,data:"",extended:false,fd:false,brs:false,confirm:false}
            };
            choice=options([["status","Check firmware"],["listen","Listen to CAN"],["pulse","Pulse a dry output"],["send","Transmit a CAN frame"]]);
            const note=el("p","","note");
            choice.onchange=()=>{
                recipe.value=JSON.stringify(examples[choice.value],null,2);
                note.textContent=({
                    status:"Checks driver readiness. No relay or CAN action.",
                    listen:"Listen only. Set both rates in bit/s. Frames are saved in result.json.",
                    pulse:"Dry outputs 1–3 only. Verify the load and set confirm to true to request a pulse of 1–2000 ms.",
                    send:"Enter a decimal CAN ID and hex data. Verify the bus and set confirm to true. The controller may retry."
                })[choice.value];
            };
            choice.onchange();
            input.append(field("Hub operation",choice),note,field("Parameters (JSON)",recipe));
        } else if(k==="analyze") {
            prompt.value="Summarize observations, uncertainty and next steps.";
            input.append(field("Question",prompt),field("Evidence text",recipe),el("p","This sends the text to OpenAI and uses the bench project’s API credits.","note"));
        } else if(k==="camera") input.append(el("p","View live video for up to five minutes. Only the bench owner can watch. No recording is saved."));
        else if(k==="replay") input.append(el("p","Check scheduling and measurement math using synthetic samples. No hardware or API credits are used."));
        if(info.handoff_required) input.append(el("p","The bench owner must review and approve this request before hardware access.","note"));
        const nonce=crypto.randomUUID();
        submit.replaceChildren(button(k==="analyze"?"Send for analysis":info.handoff_required?"Request handoff":"Run self-test",async()=>{
            let parameters={};
            if(k==="logic") parameters={recipe:choice.value,metadata:JSON.parse(recipe.value)};
            if(k==="scope") parameters=JSON.parse(recipe.value);
            if(k==="portal_hub") parameters={...JSON.parse(recipe.value),action:choice.value};
            if(k==="analyze") parameters={prompt:prompt.value,evidence:recipe.value};
            const j=await change("submit",{workflow:k,parameters,request_id:nonce});
            await details(j.id);
        },"primary"));
    };
    type.onchange();
}
async function details(id) {
    const j=await request("/jobs/"+id);
    const pane=show(names[j.kind]); selected=j;
    const bar=el("div",undefined,"bar");
    bar.append(el("span",labels[j.state],"tag "+j.state),el("small",date(j.created)+" · "+j.owner));
    pane.append(bar);
    const camera=j.kind==="camera" && state.role==="admin";
    if(camera && j.state==="running") {
        $("modal").classList.add("preview");
        const image=el("img"), status=el("p","Connecting to the camera…","note");
        image.alt="i.MX 95 camera preview";
        image.onload=()=>{status.textContent="Live · No recording · Five-minute limit";};
        image.onerror=()=>{status.textContent="Preview unavailable. Check the job status.";};
        image.src="/jobs/"+id+"/preview.mjpg";
        pane.append(image,status);
    } else if(camera && j.state==="waiting") {
        pane.append(el("p","Start a private i.MX 95 preview for up to five minutes. Check that the camera is free and the scene is safe to share. No video is saved."));
    } else pane.append(el("code",id));
    if(j.parameters && Object.keys(j.parameters).length) pane.append(el("p","Request"),el("pre",JSON.stringify(j.parameters,null,2)));
    if(camera && j.state==="failed") {
        pane.append(el("p","Preview unavailable. Check the kit’s local camera service and its Ethernet or Wi-Fi connection to the bench."));
    } else if(camera && j.state==="complete") {
        pane.append(el("p","Preview ended · "+j.result.ended+" · "+j.result.frames_received+" frames received. No recording was saved."));
    } else if(j.result) pane.append(el("p","Result"),el("pre",j.result.analysis||JSON.stringify(j.result,null,2)));
    for(const [name,url] of Object.entries(j.downloads||{})){
        const link=el("a",name);link.href=url;pane.append(link);
    }
    const actions=el("div",undefined,"actions");
    if(camera && j.state==="running")
        actions.append(button("Stop preview",()=>change("stop_preview",{job:id}),"primary"));
    if(["waiting","queued"].includes(j.state)&&(j.owner===state.login||state.role==="admin"))
        actions.append(button("Cancel job",()=>change("cancel",{job:id})));
    if(j.state==="waiting"&&state.role==="admin")
        actions.append(button("Confirm idle handoff…",async()=>{
            if(confirm("I have an explicit handoff from the current bench owner. The setup is verified and idle for this specific job. Start it now?")) {
                await change("approve",{job:id,idle_handoff:true});
                if(camera) await details(id);
            }
        },"primary"));
    pane.append(actions);
}
function access(){
    const panel=show("Manage access");
    panel.append(el("p","Use the exact Tailscale login. Network access to this MU must already be permitted."));
    const login=el("input"),role=options([["viewer","Viewer · evidence and replay"],["operator","Operator · logic and telemetry"],["engineer","Engineer · also scope recipes"]]);
    login.placeholder="name@example.com";
    panel.append(field("Tailscale login",login),field("Role",role),button("Save access",()=>change("role",{login:login.value,role:role.value}),"primary"));
    for(const u of state.users) {
        const row=el("div",undefined,"bar");
        row.append(el("span",u.login+" · "+u.role),button("Revoke",async()=>{
            if(confirm("Revoke access for "+u.login+"?")) await change("role",{login:u.login,role:"revoke"});
        }));
        panel.append(row);
    }
    const log=el("details");
    log.append(el("summary","Recent activity"),el("pre",state.activity.map(e=>date(e.ts)+" · "+e.actor+" · "+e.event+" · "+e.subject).join("\n")));
    panel.append(log);
}
$("host").textContent=location.hostname.split(".")[0];
$("endpoint").textContent=endpoint;
$("filter").onchange=renderJobs;
$("copy").onclick=()=>navigator.clipboard.writeText(endpoint).then(()=>report("MCP URL copied")).catch(()=>report(endpoint));
$("new").onclick=()=>state?newJob():report("Waiting for the server");
$("access").onclick=access;
$("close").onclick=()=>$("modal").close();
$("modal").onclose=()=>{
    if(!$("modal").open) {
        $("content").querySelector("img")?.removeAttribute("src");
        $("content").replaceChildren();
        selected=null;
    }
};
refresh(); setInterval(refresh,4000);
