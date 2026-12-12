// Run with node tests/preprod_b5_widget.cjs. No network or credentials.
const assert=require("node:assert/strict"),vm=require("node:vm");
const html=require("node:fs").readFileSync(require("node:path").join(__dirname,"../preprod_b5.html"),"utf8");
const js=html.split('<script nonce="__NONCE__">')[1].split("</script>")[0];
function init(challenge="abc",width=350){
  let script,opts,timeout;
  const nodes={},requests=[];
  const getElementById=id=>nodes[id]??={disabled:true,clientWidth:width,remove(){}};
  const ctx={document:{getElementById,currentScript:{nonce:"nonce"},createElement:()=>({}),
    head:{appendChild:s=>script=s}},window:{turnstile:{render:(selector,o)=>opts=o}},
    setTimeout:fn=>timeout=fn,clearTimeout(){},fetch:async(url,params)=>{
      requests.push([url,params]);return {ok:true,json:async()=>({verified:true,rollback:true})};
    }};
  vm.runInNewContext(js.replace("__CHALLENGE__",challenge),ctx);
  return {script,nodes,timeout,requests,ctx,load(){script.onload();return opts}};
}
(async()=>{
  assert.equal(init("").script,undefined);
  const a=init();assert.equal(a.script.nonce,"nonce");assert.equal(a.load().size,"flexible");
  assert.equal(init("abc",270).load().size,"compact");
  const cases=[
    [x=>x.script.onerror(),"B5-SCRIPT"],[x=>x.timeout(),"B5-LOAD"],
    [x=>{x.ctx.window.turnstile=null;x.load()},"B5-API"],
    [x=>{x.ctx.window.turnstile.render=()=>{throw Error("sensitive")};x.load()},"B5-RENDER"],
    [x=>x.load()["error-callback"]("110200"),"110200"],
    [x=>x.load()["error-callback"]("sensitive"),"B5-WIDGET"],
    [x=>x.load()["timeout-callback"](),"B5-TIMEOUT"],
    [x=>x.load()["unsupported-callback"](),"B5-BROWSER"],
    [x=>x.load().callback(""),"B5-EMPTY"],
    [x=>{const o=x.load();o.callback("sensitive");o["expired-callback"]()},"B5-EXPIRED"]
  ];
  for(const [act,id] of cases){
    const x=init();act(x);assert(x.nodes.status.textContent.includes(id));
    assert(!x.nodes.status.textContent.includes("sensitive"));assert(x.nodes.submit.disabled);
    await x.nodes.submit.onclick();assert.equal(x.requests.length,0);
  }
  const b=init(),o=b.load();assert.equal(o.action,"lgd_trial_activation");assert.equal(o.cData,"abc");
  o.callback("proof");assert.equal(b.nodes.submit.disabled,false);
  await Promise.all([b.nodes.submit.onclick(),b.nodes.submit.onclick()]);
  assert.equal(b.requests.length,1);assert.equal(b.requests[0][0],"/b5/verify");
  assert.equal(b.nodes.status.className,"done");
  console.log("B5 widget OK");
})().catch(err=>{console.error(err);process.exitCode=1});
