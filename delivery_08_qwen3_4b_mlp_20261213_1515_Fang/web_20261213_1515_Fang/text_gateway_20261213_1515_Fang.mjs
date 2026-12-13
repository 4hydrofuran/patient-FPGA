import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {Station} from './station_20261126_0235_Fang.mjs';
import {createServer} from './serve_20261126_0235_Fang.mjs';
import {generateText} from './generate_text.mjs';

const here=path.dirname(fileURLToPath(import.meta.url));
const [listen, model, output]=process.argv.slice(2);
const validPort=p=>/^[0-9]+$/.test(p) && Number(p)>0 && Number(p)<65536;
if(!validPort(listen)||!validPort(model)||Number(listen)===Number(model)||!output)
  throw Error('用法：node text_gateway.mjs 网页端口 模型端口 会话目录');

const run=path.resolve(output);
fs.mkdirSync(run,{recursive:true,mode:0o700});
const cases=JSON.parse(fs.readFileSync(path.join(here,'cases_20261126_0235_Fang.json'),'utf8'));
const config={timeoutMs:2400000};
const station=new Station({cases,run,config,model:(...args)=>generateText(Number(model),...args)});
const server=createServer(station,config);
const d11=server.listeners('request')[0];
server.removeListener('request',d11);
const uuid=/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const allowed=new Set(['GET /','GET /text','GET /api/cases','GET /api/report','POST /api/open',
  'POST /api/end','POST /api/text-turn','POST /api/cancel']);
function escape(value){
  return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function history(session){
  const head='<!doctype html><html lang="zh"><meta charset="utf-8"><title>问诊记录</title><main><p><a href="/">返回文字问诊</a></p>';
  if(!session){
    const items=fs.readdirSync(run,{withFileTypes:true}).filter(x=>x.isDirectory()&&uuid.test(x.name))
      .map(x=>({id:x.name,file:path.join(run,x.name,'report.json')})).filter(x=>fs.existsSync(x.file))
      .map(x=>({...x,mtime:fs.statSync(x.file).mtime})).sort((a,b)=>b.mtime-a.mtime);
    return head+'<h1>已保存的会话</h1><ul>'+items.map(x=>'<li><a href="/history/'+x.id+'">'+
      escape(x.mtime.toISOString())+' · '+escape(x.id)+'</a></li>').join('')+'</ul></main></html>';
  }
  if(!uuid.test(session))return null;
  const file=path.join(run,session,'report.json');
  if(!fs.existsSync(file))return null;
  const r=JSON.parse(fs.readFileSync(file,'utf8'));
  return head+'<h1>'+escape(r.case)+'</h1><p><a href="/history">全部会话</a></p>'+
    r.records.map(x=>'<section><h2>'+escape(x.transcript)+'</h2><p>'+escape(x.reply||x.status)+'</p>'+
      (x.raw_model?.answer_cache==='bypass'?'<small>实时生成 · 答案缓存已绕过</small>':'')+'</section>').join('')+'</main></html>';
}
server.on('request',(req,res)=>{
  let url;
  try {url=new URL(req.url,'http://127.0.0.1');} catch {res.writeHead(400).end();return;}
  if(req.method==='GET' && (url.pathname==='/history'||url.pathname.startsWith('/history/'))){
    try {
      const body=history(url.pathname.slice('/history/'.length));
      res.writeHead(body===null?404:200,{'content-type':'text/html; charset=utf-8','cache-control':'no-store'}).end(body??'未找到会话');
    } catch {res.writeHead(500).end('读取会话失败');}
    return;
  }
  if(!allowed.has(req.method+' '+url.pathname)){res.writeHead(404).end();return;}
  d11(req,res);
});
server.listen(Number(listen),'127.0.0.1',()=>console.log(JSON.stringify({port:Number(listen),modelPort:Number(model),run,timeoutMs:config.timeoutMs})));
function stop(){station.end('service_stopped');server.close();server.closeAllConnections();}
process.once('SIGTERM',stop);
process.once('SIGINT',stop);
