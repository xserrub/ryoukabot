fetch("commands.json").then(r=>r.json()).then(cmds=>{
  const list=document.getElementById("list"),q=document.getElementById("q"),tabs=document.getElementById("tabs"),empty=document.getElementById("empty");
  document.getElementById("count").textContent=cmds.length+"+";
  const cats=["All",...new Set(cmds.map(c=>c.cat))];let cat="All";
  const esc=s=>s.replace(/[&<>"]/g,m=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[m]));
  function draw(){
    const t=q.value.trim().toLowerCase();
    const r=cmds.filter(c=>(cat==="All"||c.cat===cat)&&(!t||c.name.toLowerCase().includes(t)||c.desc.toLowerCase().includes(t)));
    list.innerHTML=r.map(c=>`<div class="row"><code>${esc(c.name)}</code><span class="d">${esc(c.desc)}</span><span class="c">${esc(c.cat)}</span></div>`).join("");
    empty.hidden=r.length>0;
  }
  tabs.innerHTML=cats.map(c=>`<button class="tab${c===cat?" on":""}">${c}</button>`).join("");
  tabs.addEventListener("click",e=>{if(!e.target.classList.contains("tab"))return;cat=e.target.textContent;
    tabs.querySelectorAll(".tab").forEach(b=>b.classList.toggle("on",b.textContent===cat));draw()});
  q.addEventListener("input",draw);draw();
});
