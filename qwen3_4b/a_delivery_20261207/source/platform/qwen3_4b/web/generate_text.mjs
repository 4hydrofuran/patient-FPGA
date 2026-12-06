import http from 'node:http';
import { createHash } from 'node:crypto';
import { createInterface } from 'node:readline';

// The owner starts the selected model service. This client submits one uncached turn.
export async function generateText(port, messages, signal, firstToken) {
  const body = JSON.stringify({model:'d11-local',messages,stream:true,stream_options:{include_usage:true},
    temperature:0,seed:42,max_tokens:96,repeat_penalty:1.1,cache_prompt:false});
  const response = await new Promise((resolve,reject) => {
    const req = http.request({hostname:'127.0.0.1',port,path:'/v1/chat/completions',method:'POST',
      headers:{'Content-Type':'application/json','Content-Length':Buffer.byteLength(body)},signal},resolve);
    req.on('error',reject);
    req.end(body);
  });
  const lines=createInterface({input:response,crlfDelay:Infinity});
  let text='',reason=null,done=false,usage=null,timings=null;
  try {
    if(response.statusCode!==200) throw Error('模型服务返回 HTTP '+response.statusCode);
    for await (const line of lines) {
      if(!line.startsWith('data:')) continue;
      const value=line.slice(5).trim();
      if(value==='[DONE]'){done=true;break;}
      const event=JSON.parse(value);
      if(event.error) throw Error('模型服务返回流错误');
      usage=event.usage??usage;
      timings=event.timings??timings;
      const choice=event.choices?.[0];
      const part=choice?.delta?.content;
      if(part){if(!text) firstToken();text+=part;}
      reason=choice?.finish_reason??reason;
    }
  } finally {
    lines.close();
    response.destroy();
  }
  signal.throwIfAborted();
  if(!done || !reason || !text.trim()) throw Error('模型回答不完整');
  if(timings?.cache_n!==0 || usage?.prompt_tokens_details?.cached_tokens!==0 ||
    !Number.isInteger(usage?.prompt_tokens) || usage.prompt_tokens<=0 ||
    !Number.isInteger(usage?.completion_tokens) || usage.completion_tokens<=0 ||
    timings.prompt_n!==usage.prompt_tokens || timings.predicted_n!==usage.completion_tokens)
    throw Error('模型计数或缓存状态未通过核对');
  return {text,reason,usage,timings,answer_cache:'bypass',
    request_sha256:createHash('sha256').update(body).digest('hex')};
}


// Keep the D11 JSON protocol while the KV260 processes long prompts.
// JSON permits leading whitespace. A heartbeat also flushes the HTTP headers.
export async function replyTextTurn(res, generate, intervalMs=10000) {
  const headers={'content-type':'application/json; charset=utf-8','cache-control':'no-store','x-accel-buffering':'no'};
  const timer=setInterval(()=>{
    if(res.destroyed || res.writableEnded) return;
    if(!res.headersSent) res.writeHead(200,headers);
    res.write('\n');
  },intervalMs);
  res.once('close',()=>clearInterval(timer));
  try {
    const result=await generate();
    if(!res.destroyed){
      if(!res.headersSent) res.writeHead(200,headers);
      res.end(JSON.stringify(result));
    }
  } catch(error) {
    if(!res.destroyed){
      if(!res.headersSent) res.writeHead(400,headers);
      res.end(JSON.stringify({error:error.message??String(error)}));
    }
  } finally {clearInterval(timer);}
}
