// Synthetic bridge, DOM and drop events; never claims real Finder/native UI coverage.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {randomUUID} = require('node:crypto');
const html = fs.readFileSync(require('node:path').join(__dirname,'../plugins/reference-native-test/panel.html'),'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const flush = () => new Promise(resolve=>setImmediate(resolve));
const settle = async (n=6) => { for(let i=0;i<n;i++) await flush(); };

// ---- Minimal DOM: enough structure for bubbling, focus, keyed rows and menus.
function matches(el, selector) {
  return selector.split(',').some(part=>{
    const s=part.trim();
    if(s.startsWith('.')) return el.classList.contains(s.slice(1));
    if(s.startsWith('#')) return el.id===s.slice(1);
    return el.tagName===s;
  });
}
function makeDocument() {
  const doc = {activeElement:null, handlers:{}};
  class El {
    constructor(tag,id) { Object.assign(this,{tagName:tag,id,children:[],parentNode:null,dataset:{},attrs:{},handlers:{},_text:'',_classes:new Set(),hidden:false,disabled:false,value:''});
      this.style={setProperty(k,v){this[k]=v;},removeProperty(k){delete this[k];}}; }
    get className() { return [...this._classes].join(' '); }
    set className(v) { this._classes=new Set(String(v).split(/\s+/).filter(Boolean)); }
    get classList() { const c=this._classes; return {add:(...n)=>n.forEach(x=>c.add(x)),remove:(...n)=>n.forEach(x=>c.delete(x)),contains:n=>c.has(n),toggle:(n,f)=>{const on=f===undefined?!c.has(n):Boolean(f); on?c.add(n):c.delete(n); return on;}}; }
    get textContent() { return this.children.length ? this.children.map(c=>c.textContent).join('') : this._text; }
    set textContent(v) { this.children.forEach(c=>{c.parentNode=null;}); this.children=[]; this._text=String(v); }
    get firstChild() { return this.children[0] || null; }
    get nextSibling() { const p=this.parentNode; return p ? p.children[p.children.indexOf(this)+1] || null : null; }
    get offsetWidth() { return 0; } get offsetHeight() { return 0; }
    append(...nodes) { for(const n of nodes) { if(typeof n==='string') { const t=new El('#text'); t._text=n; nodes=[t]; this.append(t); continue; } n.remove(); n.parentNode=this; this.children.push(n); } }
    insertBefore(n,ref) { n.remove(); const i=ref?this.children.indexOf(ref):-1; if(i<0) this.children.push(n); else this.children.splice(i,0,n); n.parentNode=this; }
    replaceChildren(...nodes) { this.children.forEach(c=>{c.parentNode=null;}); this.children=[]; this._text=''; this.append(...nodes); }
    remove() { const p=this.parentNode; if(!p) return; p.children.splice(p.children.indexOf(this),1); this.parentNode=null; if(this.contains(doc.activeElement)) doc.activeElement=doc.body; }
    contains(n) { while(n) { if(n===this) return true; n=n.parentNode; } return false; }
    closest(sel) { let n=this; while(n) { if(n.tagName && matches(n,sel)) return n; n=n.parentNode; } return null; }
    querySelectorAll(sel) { const out=[]; const walk=n=>n.children.forEach(c=>{ if(matches(c,sel)) out.push(c); walk(c); }); walk(this); return out; }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    setAttribute(k,v) { this.attrs[k]=String(v); }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; delete this[k]; }
    addEventListener(type,fn) { (this.handlers[type] ||= []).push(fn); }
    dispatch(type,init={}) {
      const e={type,target:this,defaultPrevented:false,stopped:false,preventDefault(){this.defaultPrevented=true;},stopPropagation(){this.stopped=true;},stopImmediatePropagation(){this.stopped=true;},...init};
      const results=[]; let n=this;
      while(n && !e.stopped) { for(const fn of [...(n.handlers[type] || []),...(typeof n['on'+type]==='function'?[n['on'+type]]:[])]) results.push(fn(e)); n=n.parentNode; }
      if(!e.stopped) for(const fn of doc.handlers[type] || []) results.push(fn(e));
      return Promise.all(results);
    }
    click(init) { return this.dispatch('click',{detail:1,...init}); }
    focus() { doc.activeElement=this; }
    getBoundingClientRect() { return this.rect || {left:20,top:100,right:300,bottom:130,width:280,height:30}; }
    setPointerCapture(id) { this.captured=id; }
    releasePointerCapture(id) { if(this.captured===id) this.captured=null; }
    scrollIntoView() {}
    pause() { this.paused=true; } load() {}
  }
  const registry=new Map();
  Object.assign(doc,{El,registry,
    getElementById(id) { if(!registry.has(id)) registry.set(id,new El('div',id)); return registry.get(id); },
    createElement:tag=>new El(tag), createElementNS:(_,tag)=>new El(tag),
    addEventListener(type,fn) { (doc.handlers[type] ||= []).push(fn); },
    dispatch(type,init={}) { const e={type,preventDefault(){},stopPropagation(){},stopImmediatePropagation(){},...init}; return Promise.all((doc.handlers[type] || []).map(fn=>fn(e))); },
    execCommand:()=>true});
  doc.documentElement=new El('html'); doc.body=new El('body');
  // Seed the markup's initial hidden/disabled state for elements the script uses.
  for(const [, tag, attrs] of html.matchAll(/<(\w+)\s([^>]*\bid="[^"]+"[^>]*)>/g)) {
    const el=doc.getElementById(attrs.match(/\bid="([^"]+)"/)[1]);
    el.tagName=tag; el.hidden=/\shidden(\s|$)/.test(' '+attrs); el.disabled=/\sdisabled(\s|$)/.test(' '+attrs);
  }
  doc.getElementById('selection-area').append(doc.getElementById('file-list'));
  return doc;
}

// ---- Fake host + server with per-thread revisioned lists.
function boot({nativeDecode=false,failFirstRead=false, list=[], theme={theme:'light'}, thumbnails=false, scope='conversation', serverState=null, storage=new Map()}={}) {
  const doc=makeDocument();
  const windowHandlers={};
  const server=serverState || {revision:list.length?3:0, references:structuredClone(list), saves:[], conflicts:0,scope,scopeId:'fixture-'+scope,project:null};
  const h={doc,server,captures:[],actions:[],previewRequests:[],releases:[],blobURLs:[],revokedURLs:[],hostReplies:[],deferredChunks:[],deferredPreviews:[],calls:[],thumbRequests:[],
    pickerStatus:'selected',pickerFiles:[{path:'/fixture/中文 视频.mp4',exists:true,isFile:true},{path:'/fixture/文档.txt',exists:true,isFile:true}],
    dragAvailable:false,actionError:null,deferPreview:false,deferChunks:false,previewSize:6,previewChunkSize:4,lastBlob:null,failRead:failFirstRead,holdSave:null,
    projectPickerStatus:'selected',projectChoice:null,projectError:null,projectRequests:[],holdProject:null,holdRead:null,saveError:null};
  class TestURL extends URL {
    static createObjectURL(blob) { assert.ok(blob instanceof Blob); h.lastBlob=blob; const url='blob:fixture/'+h.blobURLs.length; h.blobURLs.push(url); return url; }
    static revokeObjectURL(url) { h.revokedURLs.push(url); }
  }
  const window={addEventListener(type,fn){ (windowHandlers[type] ||= []).push(fn); },innerWidth:400,innerHeight:800,scrollX:0,scrollY:0,scrollBy(x,y){this.scrollX+=x;this.scrollY+=y;},location:{protocol:'https:'}};
  h.emit=(type,e={})=>Promise.all((windowHandlers[type] || []).map(fn=>fn(e)));
  h.deliver=data=>h.emit('message',{source:window.parent,data});
  window.parent={postMessage(message){
    if(!('id' in message)) return;
    if(!('method' in message)) { h.hostReplies.push(message); return; }
    let result;
    if(message.method==='ui/initialize') result={hostInfo:{name:'fixture-host'},hostContext:theme};
    else {
      assert.equal(message.method,'tools/call');
      const {name,arguments:args}=message.params;
      h.calls.push(name);
      const ok=data=>({structuredContent:{probeContext:{requestMeta:{threadId:'fixture-A'},serverCwd:'/fixture/plugin'},...data}});
      const error=(text,code)=>({isError:true,content:[{type:'text',text}],structuredContent:{error:{code,message:text}}});
      if(name==='read_probe_context') {
        if(h.failRead) { h.failRead=false; result=error('fixture read failed','store'); }
        else result=ok({...(args.knownRevision===server.revision && args.scopeId===server.scopeId?{unchanged:true}:{references:structuredClone(server.references)}),listRevision:server.revision,listScope:server.scope,scopeId:server.scopeId,project:server.project,projectLookup:server.projectLookup});
        if(server.transferToken) result._meta={transferToken:server.transferToken};
      } else if(name==='transfer_reference_project') {
        h.projectRequests.push({name,args:structuredClone(args)});
        if(args.token!==server.transferToken || args.scopeId!==server.scopeId) result=error('项目已变更','scope-changed');
        else if(args.action==='inspect') result=ok({transfer:{source:'/fixture/previous',count:1,sourceRevision:4}});
        else {
          assert.equal(args.sourceRevision,4); assert.equal(args.action,'confirm');
          server.transferToken=null; server.references.push({path:'/fixture/previous/old.txt'}); server.revision++;
          result=ok({transfer:{added:1,skipped:0}});
        }
      } else if(name==='save_reference_list') {
        if(h.saveError) result=error(h.saveError,'store');
        else if((server.scope==='project' || args.scopeId!=null) && args.scopeId!==server.scopeId) result=error('项目已变更','scope-changed');
        else if(args.baseRevision!==server.revision) { server.conflicts++; result=ok({list:{status:'conflict',revision:server.revision,references:structuredClone(server.references)}}); }
        else { server.revision++; server.references=structuredClone(args.references); server.saves.push(structuredClone(args.references)); result=ok({list:{status:'saved',revision:server.revision,references:structuredClone(args.references)}}); }
      } else if(name==='save_probe_snapshot') { h.captures.push(structuredClone(args.snapshot)); result=ok({saved:true,eventId:'fixture-event'}); }
      else if(name==='choose_reference_project' || name==='clear_reference_project') {
        h.projectRequests.push({name,args:structuredClone(args)});
        if(args.scopeId!==server.scopeId) result=error('项目已变更','scope-changed');
        else if(h.projectError) result=error(h.projectError.message,h.projectError.code);
        else if(name==='choose_reference_project' && h.projectPickerStatus==='cancelled') result=ok({selection:{status:'cancelled'}});
        else {
          Object.assign(server,structuredClone(name==='choose_reference_project'?h.projectChoice:{scope:'conversation',scopeId:'fallback',project:null,projectLookup:'failed',revision:0,references:[]}));
          result=ok({selection:{status:'selected'},cleared:name==='clear_reference_project'});
        }
      }
      else if(name==='reference_file_action') { h.actions.push(structuredClone(args)); result=h.actionError?error(h.actionError):ok({fileAction:{status:'requested',action:args.action}}); }
      else if(name==='release_reference_preview') { h.releases.push(args.leaseId); result=ok({released:true}); }
      else if(name==='choose_reference_files') result=ok({pickerRecordSaved:true,eventId:'pick',selection:h.pickerStatus==='error'?{status:'error',message:'fixture picker error'}:{status:h.pickerStatus,source:'NSOpenPanel',files:h.pickerStatus==='selected'?structuredClone(h.pickerFiles):[],allPathsExist:true}});
      else if(name==='cancel_reference_selection') result=ok({cancelRequested:true});
      else if(name==='read_reference_thumbnails') {
        h.thumbRequests.push(...args.paths);
        const items=Object.fromEntries(args.paths.map(path=>[path,!server.references.some(f=>f.path===path)?{status:'not-listed'}:
          thumbnails?{status:'ok',mime:'image/jpeg',data:Buffer.from('\xff\xd8thumb').toString('base64'),...(/\.mp4$/.test(path)?{duration:35.2}:{})}:{status:'none'}]));
        result={structuredContent:{thumbnailsReady:true},_meta:{referenceThumbnails:items}};
      }
      else if(name==='capture_reference_drag') result=ok({dragCapture:{id:h.dragAvailable?'fixture-drag':null,available:h.dragAvailable}});
      else if(name==='resolve_reference_drop') {
        const files=args.paths.length?args.paths.map(path=>({path,name:path.split('/').pop(),size:100,exists:true,isFile:true})):h.dragAvailable?args.files.map(f=>({...f,path:'/fixture/'+f.name,exists:true,isFile:true})):[];
        result=ok({selection:files.length?{status:'selected',source:args.paths.length?'browser-drop-path':'NSPasteboardNameDrag.fileURL',files,allPathsExist:true}:{status:'unavailable',message:'未能取得原文件路径，请点「添加」选择这些文件',files:[]}});
      } else if(name==='prepare_reference_preview') {
        h.previewRequests.push(structuredClone(args));
        if(!server.references.some(f=>f.path===args.path)) result=error('请先将文件添加到当前参考列表','not-listed');
        else if(h.actionError) result=error(h.actionError);
        else {
          const kind=/\.html?$/i.test(args.path)?'html':/\.pdf$/i.test(args.path)?'pdf':/\.txt$/i.test(args.path)?'text':'video';
          result={structuredContent:{previewReady:true},_meta:{referencePreview:{kind,transport:'mcp-chunks',byteSize:h.previewSize,chunkSize:h.previewChunkSize,mime:'video/mp4',leaseId:'fixture-'+h.previewRequests.length,page:Math.min(args.page || 1,2),pageCount:2,text:'<script>plain text</script>'}}};
        }
      } else if(name==='read_reference_preview_chunk') {
        const bytes=h.previewSize===6?Buffer.from('abcdef').subarray(args.offset,args.offset+4):Buffer.alloc(Math.min(h.previewChunkSize,h.previewSize-args.offset),Math.floor(args.offset/h.previewChunkSize)%256);
        result={structuredContent:{chunkReady:true},_meta:{referenceChunk:{offset:args.offset,totalBytes:h.previewSize,byteLength:bytes.length,data:bytes.toString('base64')}}};
      } else result=ok({});
    }
    const reply=()=>h.deliver({jsonrpc:'2.0',id:message.id,result});
    const name=message.params?.name;
    if(h.deferPreview && name==='prepare_reference_preview') h.deferredPreviews.push({deliver:reply,result});
    else if(h.deferChunks && name==='read_reference_preview_chunk') h.deferredChunks.push(reply);
    else if(h.holdThumb && name==='read_reference_thumbnails') h.holdThumb.push(reply);
    else if(h.holdSave && name==='save_reference_list') h.holdSave.push({id:message.id,reply});
    else if(h.holdProject && name==='choose_reference_project') h.holdProject.push(reply);
    else if(h.holdRead && name==='read_probe_context') h.holdRead.push(reply);
    else queueMicrotask(reply);
  }};
  const timers=(fn,ms)=>{ if(ms===3000) h.pollShelf=fn; const t=setTimeout(fn,ms); t.unref?.(); return t; };
  const frames=new Map(); let frameId=0;
  h.frame=()=>{ const next=[...frames.values()]; frames.clear(); next.forEach(fn=>fn()); };
  h.window=window; h.frames=frames; h.storage=storage;
  class Bytes extends Uint8Array {}
  h.nativeDecodes=0; h.decodeBuffers=new Set();
  Object.defineProperty(Bytes.prototype,'setFromBase64',{value:nativeDecode?function(text) {
    const decoded=Buffer.from(text,'base64');
    this.set(decoded); h.decodeBuffers.add(this); h.nativeDecodes++;
    return {read:text.length,written:decoded.length};
  }:undefined});
  Object.defineProperty(Bytes,'fromBase64',{value:nativeDecode?text=>{
    h.nativeDecodes++; return new Bytes(Buffer.from(text,'base64'));
  }:undefined});
  const context={window,document:doc,localStorage:{getItem:k=>storage.get(k) ?? null,setItem:(k,v)=>storage.set(k,String(v))},requestAnimationFrame:fn=>{frames.set(++frameId,fn);return frameId;},cancelAnimationFrame:id=>frames.delete(id),crypto:{randomUUID},navigator:{clipboard:{async writeText(text){ h.copied=text; }}},URL:TestURL,Blob,Uint8Array:Bytes,atob,Date,Map,Set,
    setTimeout:timers,clearTimeout,console,Promise,Error,JSON,Math,Number,Object,Array,String,Boolean,structuredClone,queueMicrotask};
  vm.runInNewContext(script, context);
  h.$=id=>doc.getElementById(id);
  h.rows=()=>h.$('file-list').querySelectorAll('.file-row');
  h.row=text=>h.rows().find(r=>r.dataset.path.includes(text));
  h.drop=(files,strings={})=>({dataTransfer:{files,items:files.map(f=>({kind:'file',webkitGetAsEntry:()=>({name:f.name,fullPath:'/'+f.name,isFile:true,isDirectory:false})})),
    types:['Files',...Object.keys(strings)],getData:t=>strings[t]||'',dropEffect:''}});
  return h;
}

(async()=>{
  // ---- Restore, theme and diagnostics.
  const existing={path:'/fixture/已有 素材.mp4',name:'已有 素材.mp4',size:100,exists:true,isFile:true};
  const vars={'--color-background-primary':'rgb(253, 246, 227)','--color-text-primary':'rgb(92, 106, 114)','--evil':'url(https://x)','bad name':'red'};
  let h=boot({list:[existing],theme:{theme:'light',styles:{variables:vars}}});
  await settle();
  const root=h.doc.documentElement;
  assert.equal(root.style['--color-background-primary'],'rgb(253, 246, 227)','host theme variables drive the panel');
  assert.equal(root.style['--evil'],undefined,'url() values are not applied');
  assert.equal(root.style['bad name'],undefined);
  assert.equal(h.$('file-count').textContent,'1','saved list is restored');
  assert.equal(h.$('refresh').disabled,false);
  assert.match(h.$('identity').textContent,/fixture-A/);
  assert.equal(h.$('preview-board').hidden,true,'no empty preview box before a file is chosen');
  assert.equal(h.row('已有').children[0].children[0].dataset.state,'none','missing thumbnails fall back to the kind icon');
  assert.ok(h.thumbRequests.includes(existing.path),'thumbnails are requested for listed files');

  // ---- Drops.
  await h.doc.dispatch('drop',h.drop([{name:'<img onerror=fixture>.mp4',size:100,type:'video/mp4',lastModified:1}]));
  await settle();
  assert.equal(h.$('file-count').textContent,'1','missing path must not create a fake reference');
  assert.match(h.$('picker-status').textContent,/未能取得原文件路径/);
  assert.equal(h.$('status-line').classList.contains('error'),true);
  assert.match(h.$('drop-data').textContent,/<img onerror=fixture>/);
  assert.ok(!html.includes('.innerHTML'),'file names must render as text');
  assert.ok(!/readAs|arrayBuffer\(|fetch\(/.test(script),'drop probe must not read/upload file bytes');
  const original='/Users/fixture/参考 material.pdf';
  await h.doc.dispatch('drop',h.drop([{name:'参考 material.pdf',size:100,type:'application/pdf',lastModified:1}],{'text/uri-list':'file://'+encodeURI(original)}));
  await settle();
  assert.equal(h.$('file-count').textContent,'2');
  assert.ok(h.server.references.some(f=>f.path===original),'drop reaches the per-chat list');
  assert.match(h.$('picker-status').textContent,/已添加 1 个参考/);
  assert.equal(h.$('status-line').classList.contains('error'),false,'success clears the error style');
  h.dragAvailable=true;
  const videos=[{name:'视频 A.mp4',size:100,type:'video/mp4',lastModified:1},{name:'视频 B.MOV',size:100,type:'video/quicktime',lastModified:1}];
  await h.doc.dispatch('dragenter',{dataTransfer:h.drop(videos).dataTransfer});
  assert.equal(h.doc.body.classList.contains('dragging'),true);
  const rowsBefore=[...h.rows()];
  await settle();
  assert.deepEqual([...h.rows()],rowsBefore,'the drag-capture result must not rebuild rows under the cursor');
  await h.doc.dispatch('dragleave',{relatedTarget:null});
  assert.equal(h.doc.body.classList.contains('dragging'),false,'leaving the panel clears the overlay');
  await h.doc.dispatch('dragenter',{dataTransfer:h.drop(videos).dataTransfer}); await settle();
  await h.doc.dispatch('drop',h.drop(videos)); await settle();
  assert.equal(h.$('file-count').textContent,'4','native fallback adds both dropped videos');
  await h.doc.dispatch('drop',h.drop(videos)); await settle();
  assert.equal(h.$('file-count').textContent,'4','duplicate drop must not duplicate visible rows');
  assert.match(h.$('picker-status').textContent,/已在列表中/);
  await h.doc.dispatch('dragstart',{}); await h.doc.dispatch('dragenter',{dataTransfer:h.drop(videos).dataTransfer});
  assert.equal(h.doc.body.classList.contains('dragging'),false,'dragging the preview image is not an add');
  await h.doc.dispatch('dragend',{});

  // ---- Picker.
  await h.$('choose').click(); await settle();
  assert.equal(h.$('file-count').textContent,'6');
  assert.match(h.$('picker-status').textContent,/已添加 2 个参考/);
  h.pickerStatus='cancelled'; await h.$('choose').click(); await settle();
  assert.match(h.$('picker-status').textContent,/已取消/);
  h.pickerStatus='error'; await h.$('choose').click(); await settle();
  assert.match(h.$('picker-status').textContent,/fixture picker error/);
  assert.equal(h.$('choose').disabled,false);
  h.pickerStatus='selected';

  // ---- PDF preview and paging.
  const pdfRow=h.row('material.pdf');
  await pdfRow.children[0].click(); await settle();
  assert.equal(h.actions.length,0,'preview must never invoke system-open or Quick Look');
  assert.equal(h.previewRequests.at(-1).path,original);
  assert.equal(h.$('preview-board').hidden,false);
  assert.equal(h.$('preview-content').children[0].tagName,'img','PDF renders inside the board');
  assert.equal(h.$('preview-content').children[0].draggable,false);
  await h.$('preview-content').children[0].dispatch('load'); await settle();
  assert.equal(h.$('page-number').textContent,'1 / 2');
  assert.equal(pdfRow.dataset.current,'true');
  await h.$('next-page').click(); await settle();
  assert.equal(h.previewRequests.at(-1).page,2);
  await h.$('preview-content').children[0].dispatch('load'); await settle();
  assert.equal(h.$('next-page').disabled,true);
  assert.equal(h.revokedURLs.length,h.blobURLs.length-1,'the previous page is revoked once the next is shown');

  // ---- Context menu, keyboard and Finder.
  await pdfRow.dispatch('contextmenu',{clientX:100,clientY:100});
  assert.equal(h.$('file-menu').hidden,false);
  const menuItems=()=>h.$('file-menu').querySelectorAll('button');
  assert.equal(menuItems()[0].textContent,'在面板预览');
  assert.equal(h.doc.activeElement,menuItems()[0],'menu focuses its first item');
  await h.$('file-menu').dispatch('keydown',{key:'ArrowDown'});
  assert.equal(h.doc.activeElement,menuItems()[1]);
  await menuItems()[1].click(); await settle();
  assert.equal(h.actions.at(-1).action,'reveal','Show in Finder must reach the backend');
  await pdfRow.children[1].click({detail:0}); // ⋯ by keyboard
  assert.equal(pdfRow.children[1].getAttribute('aria-expanded'),'true');
  await h.$('file-menu').dispatch('keydown',{key:'Escape'});
  assert.equal(h.$('file-menu').hidden,true);
  assert.equal(h.doc.activeElement,pdfRow.children[1],'Escape returns focus to the trigger');

  // ---- Video preview, focus survival, no restart.
  const videoRow=h.row('视频 A.mp4');
  videoRow.children[0].focus();
  await videoRow.children[0].click(); await settle();
  assert.equal(h.actions.at(-1).action,'reveal','video preview must not dispatch another system action');
  const video=h.$('preview-content').children[0];
  assert.equal(video.tagName,'video'); assert.equal(video.controls,true);
  await video.dispatch('loadeddata'); await settle();
  assert.match(h.$('preview-status').textContent,/视频/);
  const requestsBefore=h.previewRequests.length;
  await videoRow.children[0].click(); await settle();
  assert.equal(h.previewRequests.length,requestsBefore,'clicking the shown file must not restart or re-download it');
  await h.$('refresh').click(); await h.$('save').click(); await settle();
  assert.equal(h.$('preview-content').children[0],video,'context refresh must preserve playback');
  assert.equal(h.row('视频 A.mp4'),videoRow,'rows are updated in place');
  assert.equal(h.doc.activeElement,videoRow.children[0],'tool results must not steal keyboard focus');
  await videoRow.children[0].dispatch('keydown',{key:'ArrowRight'});
  assert.equal(h.doc.activeElement,h.row('视频 B.MOV').children[0],'ArrowRight moves to the next item');
  await h.row('视频 B.MOV').children[0].dispatch('keydown',{key:'ArrowLeft'});
  assert.equal(h.doc.activeElement,videoRow.children[0]);
  assert.equal(h.$('file-list').classList.contains('grid'),true,'the thumbnail grid is the default view');
  await h.$('view-list').click();
  assert.equal(h.$('file-list').classList.contains('tree'),true);
  assert.equal(h.$('view-list').getAttribute('aria-pressed'),'true');
  assert.equal(h.row('视频 A.mp4'),videoRow,'switching views keeps the same rows');
  await videoRow.children[0].dispatch('keydown',{key:'ArrowDown'});
  assert.equal(h.doc.activeElement,h.row('视频 B.MOV').children[0],'ArrowDown moves one row in the list view');
  await h.$('view-grid').click();

  // ---- Failure, retry and close.
  await videoRow.dispatch('contextmenu',{clientX:100,clientY:100});
  h.actionError='fixture preview failed';
  await menuItems()[0].click(); await settle();
  assert.equal(video.paused,true,'switching previews must stop old playback');
  assert.match(h.$('preview-message-text').textContent,/fixture preview failed/);
  assert.equal(h.$('retry-preview').hidden,false);
  assert.equal(h.captures.at(-1).events.at(-1).type,'preview-error','failed previews must persist diagnostic evidence');
  h.actionError=null;
  await h.$('retry-preview').click(); await settle();
  const nextVideo=h.$('preview-content').children[0];
  await h.$('close-preview').click(); await settle();
  assert.equal(nextVideo.paused,true);
  assert.equal(h.$('preview-board').hidden,true,'closing hides the board instead of leaving a placeholder');
  assert.ok(h.releases.length>=3,'switch and close must release local media leases');

  // ---- Late responses.
  h.deferPreview=true;
  const oldPreview=pdfRow.children[0].click(); await settle();
  assert.equal(h.deferredPreviews.length,1);
  h.deferPreview=false;
  await videoRow.children[0].click(); await settle();
  const currentVideo=h.$('preview-content').children[0];
  h.deferredPreviews[0].deliver(); await oldPreview; await settle();
  assert.equal(h.$('preview-content').children[0],currentVideo,'late PDF result must not replace the newly selected video');
  assert.ok(h.releases.includes(h.deferredPreviews[0].result._meta.referencePreview.leaseId),'late preview must release its lease');
  await h.row('文档.txt').children[0].click(); await settle();
  assert.equal(currentVideo.paused,true);
  assert.equal(h.$('preview-content').children[0].tagName,'pre');
  assert.equal(h.$('preview-content').children[0].textContent,'<script>plain text</script>');
  await h.$('expand-preview').click();
  assert.equal(h.doc.body.classList.contains('expanded'),true);
  assert.equal(h.doc.activeElement,h.$('preview-stage'),'expanded text is ready for keyboard scrolling');
  await h.$('preview-board').dispatch('keydown',{key:'PageDown',preventDefault(){assert.fail('text owns Page Down');}});
  await h.$('expand-preview').click();

  // HTML uses an isolated page, keeps the whole chunk transport, and cleans up on close.
  const previousHarness=h;
  const article={path:'/fixture/article.html',name:'article.html',size:3000000,exists:true,isFile:true};
  h=boot({nativeDecode:true,list:[article]}); await settle();
  await h.row('article.html').children[0].click(); await settle();
  const frame=h.$('preview-content').children[0];
  assert.equal(h.nativeDecodes,2);
  assert.equal(h.decodeBuffers.size,1,'concurrent chunks reuse one buffer without changing earlier bytes');
  assert.equal(frame.tagName,'iframe');
  assert.equal(frame.getAttribute('sandbox'),'','HTML never receives scripts, same-origin or host access');
  assert.equal(frame.getAttribute('referrerpolicy'),'no-referrer');
  assert.equal(frame.srcdoc,'abcdef');
  await frame.dispatch('load'); await settle();
  assert.match(h.$('preview-status').textContent,/网页/);
  await h.$('close-preview').click(); await settle();
  assert.equal(h.$('preview-content').children.length,0);
  assert.equal(h.blobURLs.length,0,'HTML documents do not navigate to a blob URL');

  // Restore the earlier harness for the remaining media checks.
  h=previousHarness;

  // ---- Large file assembly and cancellation.
  h.previewSize=67323662; h.previewChunkSize=512*1024;
  await h.row('视频 B.MOV').children[0].click(); await settle();
  assert.equal(h.lastBlob.size,h.previewSize,'the actual reported file size must pass the frontend too');
  for(const offset of [0,h.previewChunkSize-2,32*1024*1024,h.previewSize-4]) {
    const bytes=new Uint8Array(await h.lastBlob.slice(offset,offset+4).arrayBuffer());
    for(let i=0;i<bytes.length;i++) assert.equal(bytes[i],Math.floor((offset+i)/h.previewChunkSize)%256,'assembled bytes must stay in order');
  }
  const urlsBeforeCancel=h.blobURLs.length;
  h.deferChunks=true;
  const cancelled=videoRow.children[0].click(); await settle();
  assert.equal(h.deferredChunks.length,3,'only three requests may be in flight');
  await h.$('close-preview').click();
  h.deferredChunks.forEach(deliver=>deliver());
  await cancelled; await settle();
  assert.equal(h.deferredChunks.length,3,'close must stop reading more chunks');
  assert.equal(h.blobURLs.length,urlsBeforeCancel,'cancelled reads must not create a Blob URL');
  assert.ok(h.releases.includes('fixture-'+h.previewRequests.length),'cancelled read releases its lease');
  h.deferChunks=false; h.previewSize=6; h.previewChunkSize=4;

  // ---- Remove, undo, multi-select.
  const count=()=>Number(h.$('file-count').textContent);
  const before=count(), orderBefore=h.rows().map(r=>r.dataset.path);
  await pdfRow.children[1].click({clientX:100,clientY:100});
  await [...menuItems()].find(b=>b.textContent==='移除参考').click(); await settle();
  assert.equal(count(),before-1,'remove deletes the reference row');
  assert.ok(!h.server.references.some(f=>f.path===original),'removal is saved');
  assert.equal(h.$('status-action').textContent,'撤销');
  await h.$('status-action').click(); await settle();
  assert.deepEqual(h.rows().map(r=>r.dataset.path),orderBefore,'undo restores the row at its position');
  assert.ok(h.server.references.some(f=>f.path===original));
  await h.row('视频 A.mp4').children[0].click({metaKey:true});
  await h.row('视频 B.MOV').children[0].click({metaKey:true});
  assert.equal(h.$('bulk-bar').hidden,false);
  assert.equal(h.$('bulk-count').textContent,'已选 2 项');
  assert.equal(h.row('视频 A.mp4').classList.contains('selected'),true);
  h.row('视频 A.mp4').children[0].focus();
  await h.row('视频 A.mp4').children[0].dispatch('keydown',{key:'Delete'}); await settle();
  assert.equal(count(),before-2,'Delete removes the whole selection');
  assert.ok(!h.server.references.some(f=>/视频 [AB]/.test(f.path)));
  assert.equal(h.$('bulk-bar').hidden,true);
  assert.equal(h.doc.activeElement?.closest?.('.file-row') !== null,true,'focus moves to a remaining row');

  // ---- Another panel wrote meanwhile: our edit is replayed onto its list.
  h.server.revision++; h.server.references.push({path:'/fixture/另一面板.mov',name:'另一面板.mov',exists:true});
  await h.row('文档.txt').children[1].click({clientX:1,clientY:1});
  await [...menuItems()].find(b=>b.textContent==='移除参考').click(); await settle();
  assert.equal(h.server.conflicts>=1,true);
  assert.ok(h.server.references.some(f=>f.path==='/fixture/另一面板.mov'),'the other panel\'s add survives');
  assert.ok(!h.server.references.some(f=>f.path==='/fixture/文档.txt'),'our removal is still applied');
  assert.ok(h.row('另一面板'),'the merged list is shown');

  // ---- Host requests never resolve our pending calls.
  h.holdSave=[];
  await h.row('中文 视频').children[1].click({clientX:1,clientY:1});
  const removal=[...menuItems()].find(b=>b.textContent==='移除参考').click(); await settle();
  assert.equal(h.holdSave.length,1);
  const pendingId=h.holdSave[0].id;
  // The host numbers its own requests; a ping reusing our pending id is not our reply.
  h.deliver({jsonrpc:'2.0',id:pendingId,method:'ping'}); await settle();
  assert.equal(JSON.stringify(h.hostReplies.at(-1)),JSON.stringify({jsonrpc:'2.0',id:pendingId,result:{}}),'ping is answered');
  assert.equal(h.$('status-line').classList.contains('error'),false,'the pending save was not resolved by the ping');
  h.deliver({jsonrpc:'2.0',id:999,method:'ui/resource-teardown'}); await settle();
  assert.equal(h.hostReplies.at(-1).id,999);
  const held=h.holdSave; h.holdSave=null; held.forEach(r=>r.reply()); await removal; await settle();
  assert.equal(h.$('status-line').classList.contains('error'),false);
  assert.ok(!h.server.references.some(f=>f.path.includes('中文 视频')),'the held save still completes');

  // ---- Missing file and relink.
  h.server.revision++; h.server.references.splice(1,0,{path:'/fixture/旧位置/镜头.mov',name:'镜头.mov',exists:false,isFile:false});
  await h.$('refresh').click(); await settle();
  const missingRow=h.row('镜头.mov');
  assert.equal(missingRow.classList.contains('missing'),true,'moved originals are flagged on restore');
  const prepared=h.previewRequests.length;
  await missingRow.children[0].click(); await settle();
  assert.equal(h.previewRequests.length,prepared,'a known-missing file is not read');
  assert.match(h.$('preview-message-text').textContent,/原文件已移动或删除/);
  h.pickerFiles=[{path:'/fixture/新位置/镜头.mov',name:'镜头.mov',exists:true,isFile:true}];
  const index=h.rows().indexOf(missingRow);
  await [...h.$('preview-message-actions').children].find(b=>b.textContent==='重新定位…').click(); await settle();
  assert.equal(h.rows()[index].dataset.path,'/fixture/新位置/镜头.mov','relink keeps the row position');
  assert.ok(!h.server.references.some(f=>f.path.includes('旧位置')));
  assert.equal(h.previewRequests.at(-1).path,'/fixture/新位置/镜头.mov','the relinked file opens');
  assert.equal(h.revokedURLs.length,h.blobURLs.length-1,'only the media on screen keeps its Blob URL');
  await h.$('close-preview').click(); await settle();
  assert.equal(h.revokedURLs.length,h.blobURLs.length,'all departed media must revoke their Blob URL');
  assert.ok(!JSON.stringify(h.captures).includes('YWJjZA==') && !JSON.stringify(h.server.saves).includes('YWJjZA=='),'byte payloads must never be saved');
  assert.ok(h.captures.every(c=>!('references' in c)),'diagnostics never carry the list');

  // ---- A failed first read must not let a later save replace the stored list.
  h=boot({failFirstRead:true,list:[existing]});
  await settle();
  assert.equal(h.$('empty-title').textContent,'暂时无法读取参考列表');
  assert.equal(h.$('empty-retry').hidden,false);
  await h.$('choose').click(); await settle();
  assert.ok(h.server.conflicts>=1,'the unread base revision is rejected');
  assert.deepEqual(h.server.references.map(f=>f.path),[existing.path,'/fixture/中文 视频.mp4','/fixture/文档.txt'],'stored items survive and new ones are added');
  assert.equal(h.$('file-count').textContent,'3');

  // ---- Thumbnails: blob images with duration, released with their rows.
  const clip={path:'/fixture/镜头.mp4',name:'镜头.mp4',size:100,exists:true,isFile:true,lastModified:1};
  h=boot({list:[clip,{path:'/fixture/海报.png',name:'海报.png',size:100,exists:true,isFile:true}],thumbnails:true});
  await settle(10);
  const clipThumb=h.row('镜头.mp4').children[0].children[0];
  assert.equal(clipThumb.dataset.state,'ready');
  assert.equal(clipThumb.children[0].tagName,'img');
  assert.match(clipThumb.children[0].src,/^blob:fixture\//);
  assert.equal(clipThumb.querySelector('.duration').textContent,'0:35');
  assert.match(h.row('镜头.mp4').children[0].children[1].textContent,/MP4 · 0:35/);
  const thumbUrl=clipThumb.children[0].src;
  await h.row('镜头.mp4').children[0].click(); await settle();
  assert.equal(h.$('preview-icon').children[0].src,thumbUrl,'the preview header reuses the thumbnail');
  await h.row('镜头.mp4').children[1].click({clientX:1,clientY:1});
  await [...h.$('file-menu').querySelectorAll('button')].find(b=>b.textContent==='移除参考').click(); await settle();
  assert.ok(h.revokedURLs.includes(thumbUrl),'removing a row releases its thumbnail');
  assert.equal(h.$('empty-add').disabled,false);

  // ---- Hosts without a conversation id share one list; the panel says so.
  h=boot({scope:'shared'}); await settle();
  assert.equal(h.$('choose-project').hidden,true,'no directory picker without a chat identity');
  assert.match(h.$('empty-text').textContent,/所有对话共用这份列表/);
  assert.equal(h.$('file-count').title,'所有对话共用这份列表');
  h=boot(); await settle();
  assert.match(h.$('empty-text').textContent,/列表跟随当前对话/);

  // An obsolete thumbnail must not replace a newer request for the same path.
  const changed=boot({list:[clip],scope:'project',thumbnails:true});
  changed.holdThumb=[];
  await settle();
  assert.equal(changed.holdThumb.length,1);
  changed.server.references[0].lastModified++;
  await changed.$('refresh').click(); await settle();
  changed.holdThumb[0](); await settle();
  assert.equal(changed.holdThumb.length,2,'the new file still needs its own thumbnail');
  assert.equal(changed.blobURLs.length,0,'discard delayed stale thumbnail bytes');
  changed.holdThumb[1](); await settle();
  assert.equal(changed.blobURLs.length,1);

  const stale=boot({list:[clip],scope:'project'}); await settle();
  stale.holdRead=[];
  const slow=stale.$('refresh').click(); await settle();
  const releaseRead=stale.holdRead[0]; stale.holdRead=null;
  Object.assign(stale.server,{scopeId:'other-scope',references:[],revision:0});
  await stale.$('refresh').click(); await settle();
  releaseRead(); await slow; await settle();
  assert.equal(stale.rows().length,0);

  const shared={revision:0,references:[],saves:[],conflicts:0,scope:'project',scopeId:'project-A',project:{name:'共享项目',root:'/fixture/project-A'}};
  const panelA=boot({serverState:shared}), panelB=boot({serverState:shared}); await settle();
  assert.match(panelA.$('scope-label').textContent,/共享项目 · 项目共享/);
  assert.match(panelB.$('empty-text').textContent,/同一项目的所有对话共用/);
  await panelA.$('choose').click(); await settle();
  await panelB.pollShelf(); await settle();
  assert.equal(panelB.rows().length,2,'another conversation sees additions when its project shelf refreshes');
  await panelB.pollShelf(); await settle();
  assert.equal(panelB.rows().length,2,'unchanged revision polling keeps the visible shelf');
  await panelA.rows()[0].children[0].click(); await settle();
  const remoteMedia=panelA.$('preview-content').children[0];
  assert.equal(remoteMedia.tagName,'video');
  await panelA.rows()[0].children[1].click({clientX:1,clientY:1});
  await panelB.rows()[0].children[1].click({clientX:1,clientY:1});
  await panelB.$('file-menu').querySelectorAll('button').find(b=>b.textContent==='移除参考').click(); await settle();
  await panelA.pollShelf(); await settle();
  assert.equal(panelA.rows().length,1,'removals are shared too');
  assert.equal(panelA.$('preview-board').hidden,true,'removal from another chat closes its preview');
  assert.equal(remoteMedia.paused,true,'removed media cannot continue playing');
  assert.equal(panelA.$('file-menu').hidden,true,'no stale file actions remain');
  shared.scopeId='project-B';shared.project={name:'另一项目',root:'/fixture/project-B'};shared.revision=0;shared.references=[];
  await panelA.$('refresh').click(); await settle();
  assert.equal(panelA.rows().length,0,'a project switch accepts its own revision and never keeps old rows');
  assert.match(panelA.$('scope-label').textContent,/另一项目/);

  assert.equal(panelA.$('transfer-project').hidden,true);
  shared.transferToken='token-a';
  await panelA.pollShelf(); await settle();
  assert.equal(panelA.$('transfer-project').hidden,false,'unchanged list still notices an offer');
  await panelA.$('transfer-project').click(); await settle();
  assert.match(panelA.$('transfer-summary').textContent,/previous/);
  assert.equal(panelA.$('transfer-box').hidden,false);
  assert.equal(panelA.rows().length,0,'inspect must not import any path');
  await panelA.$('transfer-cancel').click(); await settle();
  assert.equal(panelA.$('transfer-box').hidden,true);
  assert.equal(panelA.projectRequests.length,1,'cancel does not confirm');
  await panelA.$('transfer-project').click(); await settle();
  shared.transferToken='token-b';
  await panelA.pollShelf(); await settle();
  assert.equal(panelA.$('transfer-box').hidden,true,'a new offer invalidates confirmation');
  await panelA.$('transfer-project').click(); await settle();
  await panelA.$('transfer-confirm').click(); await settle();
  assert.equal(panelA.rows().length,1);
  assert.equal(panelA.$('transfer-project').hidden,true);
  assert.match(panelA.$('picker-status').textContent,/已合并 1 项/);

  const failedScope={revision:0,references:[],saves:[],conflicts:0,scope:'conversation',scopeId:'fallback',project:null,projectLookup:'failed'};
  const fallback=boot({serverState:failedScope}); await settle();
  assert.equal(fallback.$('scope-label').hidden,false);
  assert.match(fallback.$('scope-label').textContent,/尚未识别项目/);
  assert.equal(fallback.$('choose-project').hidden,false,'an unstarted chat offers project selection');
  failedScope.scope='project';failedScope.scopeId='resolved';failedScope.project={name:'已恢复项目',root:'/fixture/recovered'};failedScope.projectLookup='resolved';
  await fallback.pollShelf(); await settle();
  assert.match(fallback.$('scope-label').textContent,/已恢复项目 · 项目共享/);
  assert.equal(fallback.$('choose-project').hidden,true,'automatic recognition remains in control once available');

  // ---- Manual fallback before first message, cancellation and automatic handoff.
  const draftState=()=>({revision:0,references:[],saves:[],conflicts:0,scope:'conversation',scopeId:'fallback',project:null,projectLookup:'failed'});
  const manualChoice={scope:'project',scopeId:'manual-A',project:{name:'手动项目',root:'/fixture/manual-A',source:'manual-selection'},projectLookup:'manual',revision:1,references:[{path:'/fixture/manual-A/original.txt',name:'原有参考.txt'}]};
  const draft=boot({serverState:draftState()}); await settle();
  draft.projectChoice=manualChoice;
  draft.holdRead=[]; const staleRead=draft.pollShelf(); await settle();
  const oldRead=draft.holdRead.shift(); draft.holdRead=null;
  await draft.$('choose-project').click(); await settle();
  oldRead(); await staleRead; await settle();
  assert.match(draft.$('scope-label').textContent,/手动项目 · 手动选择/);
  assert.equal(draft.rows().length,1,'choosing a project loads its existing shelf');
  assert.equal(draft.row('original').dataset.path,manualChoice.references[0].path);
  assert.equal(draft.server.saves.length,0,'selection does not copy or overwrite reference lists');
  assert.equal(draft.projectRequests[0].args.scopeId,'fallback','selection is bound to the scope shown to the user');
  assert.equal(draft.$('auto-project').hidden,false);
  draft.projectPickerStatus='cancelled';
  await draft.$('choose-project').click(); await settle();
  assert.equal(draft.server.scopeId,'manual-A');
  assert.match(draft.$('picker-status').textContent,/已取消/);
  Object.assign(draft.server,{projectLookup:'resolved',project:{...manualChoice.project,source:'codex-thread'}});
  await draft.pollShelf(); await settle();
  assert.match(draft.$('scope-label').textContent,/手动项目 · 项目共享/);
  assert.equal(draft.$('auto-project').hidden,true,'same-directory recognition updates the source even with unchanged list revision');
  assert.equal(draft.rows().length,1);
  Object.assign(draft.server,{scopeId:'auto-B',revision:0,references:[{path:'/fixture/auto-B/other.txt'}],project:{name:'聊天项目',root:'/fixture/auto-B'},projectLookup:'resolved'});
  await draft.pollShelf(); await settle();
  assert.equal(draft.rows().length,1);
  assert.equal(draft.row('original'),undefined,'automatic handoff clears the manual shelf from this view');
  assert.ok(draft.row('other'));
  assert.equal(draft.server.saves.length,0,'automatic handoff does not merge manual references');

  const resetDraft=boot({serverState:draftState()}); await settle();
  resetDraft.projectChoice=manualChoice; resetDraft.holdProject=[];
  const choosingProject=resetDraft.$('choose-project').click(); await settle();
  assert.equal(resetDraft.$('choose-project').disabled,true);
  assert.equal(resetDraft.$('choose').disabled,true);
  assert.equal(resetDraft.$('selection-area').inert,true,'shelf edits are paused during project changes');
  assert.equal(resetDraft.$('cancel-choose').hidden,false);
  await resetDraft.$('cancel-choose').click(); await settle();
  assert.ok(resetDraft.calls.includes('cancel_reference_selection'),'project picker shares native cancellation');
  resetDraft.holdProject.shift()(); resetDraft.holdProject=null; await choosingProject; await settle();
  assert.equal(resetDraft.$('selection-area').inert,false);
  await resetDraft.$('auto-project').click(); await settle();
  assert.equal(resetDraft.server.scopeId,'fallback');
  assert.equal(resetDraft.rows().length,0);
  assert.equal(resetDraft.$('auto-project').hidden,true);

  const scopeRace=boot({serverState:draftState()}); await settle();
  scopeRace.projectError={message:'聊天项目已自动识别',code:'project-resolved'};
  await scopeRace.$('choose-project').click(); await settle();
  assert.match(scopeRace.$('picker-status').textContent,/聊天项目已自动识别/);
  assert.equal(scopeRace.$('choose-project').disabled,false,'selection failures leave the entry usable');

  const unsavedDraft=boot({serverState:draftState()}); await settle();
  unsavedDraft.projectChoice=manualChoice; unsavedDraft.saveError='fixture disk unavailable';
  await unsavedDraft.$('choose').click(); await settle();
  await unsavedDraft.$('choose-project').click(); await settle();
  assert.equal(unsavedDraft.projectRequests.length,0,'failed saves prevent opening the project picker');
  assert.equal(unsavedDraft.server.scopeId,'fallback');
  assert.match(unsavedDraft.$('picker-status').textContent,/保存/);
  unsavedDraft.saveError=null;
  await unsavedDraft.$('choose-project').click(); await settle();
  assert.equal(unsavedDraft.server.saves.length,1,'pending edits reach the old shelf before project selection');
  assert.equal(unsavedDraft.projectRequests.length,1);
  assert.equal(unsavedDraft.server.scopeId,'manual-A');

  const recovery=boot({serverState:draftState()}); await settle();
  recovery.saveError='fixture disk unavailable';
  await recovery.$('choose').click(); await settle();
  Object.assign(recovery.server,structuredClone(manualChoice));
  await recovery.pollShelf(); await settle();
  assert.equal(recovery.$('choose').disabled,true,'pause writes on a changed scope');
  assert.equal(recovery.server.saves.length,0);
  Object.assign(recovery.server,draftState()); recovery.saveError=null;
  await recovery.$('status-action').click(); await settle();
  assert.equal(recovery.server.references.length,2,'retry saves pending edits only on the original shelf');
  assert.equal(recovery.$('choose').disabled,false);

  // ---- Categories persist, filter selection safely, and merge across panels.
  const grouped=[
    {path:'/fixture/Gold-face.png',name:'Gold face.png',category:'GoldSrc'},
    {path:'/fixture/Gold-body.png',name:'Gold body.png',category:'GoldSrc'},
    {path:'/fixture/Source-face.png',name:'Source face.png',category:'Source'},
    {path:'/fixture/video.mp4',name:'video.mp4'}];
  const c=boot({list:grouped}); await settle();
  const filter=(label)=>c.$('category-tabs').children.find(b=>b.title===label);
  await filter('GoldSrc').click();
  assert.equal(c.rows().length,2);
  await c.$('file-list').dispatch('keydown',{key:'a',metaKey:true});
  assert.equal(c.$('bulk-count').textContent,'已选 2 项','select-all includes only visible category');
  await c.$('bulk-category').click();
  c.$('category-input').value='角色参考';
  await c.$('category-apply').click(); await settle();
  assert.equal(c.server.references.filter(f=>f.category==='角色参考').length,2);
  assert.equal(c.server.references.find(f=>f.path.includes('Source')).category,'Source');
  const reopened=boot({serverState:c.server}); await settle();
  assert.ok(reopened.$('category-tabs').children.some(b=>b.title==='角色参考'),'category survives reopening');
  await filter('Source').click();
  c.$('reference-search').value='missing'; await c.$('reference-search').dispatch('input');
  assert.equal(c.rows().length,0); assert.equal(c.$('filter-empty').hidden,false);
  c.$('reference-search').value='face'; await c.$('reference-search').dispatch('input');
  assert.equal(c.rows().length,1);
  await c.rows()[0].children[1].click();
  await c.$('file-menu').querySelectorAll('button').find(b=>b.textContent==='设置分类…').click();
  await c.$('category-clear').click(); await settle();
  assert.equal(c.server.references.find(f=>f.path.includes('Source')).category,'');
  c.$('reference-search').value=''; await c.$('reference-search').dispatch('input');
  await filter('角色参考').click();
  c.pickerFiles=[{path:'/fixture/new.txt',name:'new.txt'}];
  await c.$('choose').click(); await settle();
  assert.equal(c.server.references.find(f=>f.path==='/fixture/new.txt').category,'角色参考','new files inherit active category');
  c.rows()[0].children[0].focus();
  await c.$('file-list').dispatch('keydown',{key:'a',metaKey:true});
  await c.$('bulk-category').click();
  // Another panel imports a file after this panel's last read.
  c.server.references.push({path:'/fixture/other.txt',category:'Other'}); c.server.revision++;
  c.$('category-input').value='Renamed'; await c.$('category-apply').click(); await settle();
  assert.ok(c.server.references.some(f=>f.path==='/fixture/other.txt'),'category conflict merge keeps external additions');
  assert.equal(c.server.references.filter(f=>f.category==='Renamed').length,3);
  c.server.scopeId='new-project'; c.server.references=[]; c.server.revision=0;
  await c.$('refresh').click(); await settle();
  assert.equal(c.$('category-editor').hidden,true);
  assert.equal(c.$('reference-search').value,'');

  // ---- Compact category tree: collapse, keyboard, search, storage and scope.
  const tree=boot({list:grouped,storage:new Map([['codex-reference-panel.view','list']])}); await settle();
  assert.equal(tree.$('file-list').getAttribute('role'),'tree','old list preference migrates to tree');
  const branch=(label)=>tree.$('file-list').querySelectorAll('.tree-toggle').find(b=>b.dataset.category===label);
  assert.equal(tree.$('file-list').children.length,3,'one expandable branch per category including uncategorized');
  assert.equal(tree.rows().length,4);
  assert.equal(tree.thumbRequests.length,0,'tree uses small icons without thumbnail requests');
  await branch('GoldSrc').click();
  assert.equal(tree.rows().length,2,'collapsed rows are not selectable');
  assert.equal(branch('GoldSrc').getAttribute('aria-expanded'),'false');
  await tree.$('file-list').dispatch('keydown',{key:'a',metaKey:true});
  assert.equal(tree.$('bulk-count').textContent,'已选 2 项');
  const restoredTree=boot({list:grouped,storage:tree.storage}); await settle();
  assert.equal(restoredTree.rows().length,2,'collapse state survives reopening');
  await tree.$('bulk-clear').click();
  branch('GoldSrc').focus();
  await branch('GoldSrc').dispatch('keydown',{key:'ArrowRight'});
  assert.equal(branch('GoldSrc').getAttribute('aria-expanded'),'true');
  await branch('GoldSrc').dispatch('keydown',{key:'ArrowRight'});
  assert.equal(tree.doc.activeElement.getAttribute('aria-label'),'预览 Gold face.png');
  await tree.doc.activeElement.dispatch('keydown',{key:'ArrowLeft'});
  assert.equal(tree.doc.activeElement.dataset.category,'GoldSrc');
  await tree.doc.activeElement.dispatch('keydown',{key:'ArrowLeft'});
  assert.equal(tree.rows().length,2);
  tree.$('reference-search').value='Gold'; await tree.$('reference-search').dispatch('input');
  assert.equal(tree.rows().length,2,'search reveals matches in collapsed categories');
  assert.ok(tree.rows().every(r=>r.dataset.path.includes('Gold')));
  tree.$('reference-search').value=''; await tree.$('reference-search').dispatch('input');
  assert.ok(tree.rows().every(r=>!r.dataset.path.includes('Gold')),'clearing search restores collapse state');
  tree.server.scopeId='other-tree-project'; tree.server.revision=0; tree.server.references=structuredClone(grouped);
  await tree.$('refresh').click(); await settle();
  assert.equal(tree.rows().length,4,'collapse preferences are isolated by project');

  // ---- Rubber-band selection from whitespace or a row; no accidental preview.
  const band=boot({list:grouped}); await settle();
  const rect=(x,y,w,h)=>({left:x,top:y,right:x+w,bottom:y+h,width:w,height:h});
  band.$('selection-area').rect=rect(0,90,350,1000);
  band.rows().forEach((r,i)=>{r.rect=rect(20,110+i*40,280,28);});
  const pointer=(x,y,extra={})=>({pointerId:7,button:0,buttons:1,isPrimary:true,pointerType:'mouse',clientX:x,clientY:y,...extra});
  const start=async(x,y,extra={})=>band.$('selection-area').dispatch('pointerdown',pointer(x,y,extra));
  const move=async(x,y)=>band.doc.dispatch('pointermove',pointer(x,y));
  const end=async(x,y)=>band.doc.dispatch('pointerup',pointer(x,y,{buttons:0}));
  const picked=()=>band.rows().filter(r=>r.classList.contains('selected')).map(r=>r.dataset.path);
  await start(10,105); await move(310,182);
  assert.equal(picked().length,2); assert.equal(band.$('selection-box').hidden,false);
  await end(310,182); assert.equal(band.$('selection-box').hidden,true); assert.equal(band.frames.size,0);
  await band.rows()[0].children[0].click(); await settle();
  assert.equal(band.previewRequests.length,0,'drag-release click cannot open a preview');
  await start(10,185,{metaKey:true}); await move(310,222); await end(310,222);
  assert.equal(picked().length,3,'modifier drag adds to the previous selection');
  const baseline=picked();
  await start(310,105); await move(340,180); assert.equal(picked().length,0);
  await band.doc.dispatch('keydown',{key:'Escape'});
  assert.deepEqual(picked(),baseline,'Escape restores selection before the drag');
  assert.equal(band.frames.size,0);
  await start(10,225,{target:band.rows()[3].children[0]}); await move(310,265); await end(310,265);
  assert.deepEqual(picked(),['/fixture/video.mp4'],'drag may begin on a file without previewing it');
  await start(10,105); await move(310,180); await band.doc.dispatch('pointercancel',pointer(310,180));
  assert.deepEqual(picked(),['/fixture/video.mp4'],'pointer cancellation restores prior selection');
  await start(10,105); await move(310,180); await band.emit('blur');
  assert.deepEqual(picked(),['/fixture/video.mp4'],'losing focus cancels safely');
  await start(10,105,{target:band.rows()[0].children[1]}); await move(310,180); await end(310,180);
  assert.deepEqual(picked(),['/fixture/video.mp4'],'more-menu controls cannot start a marquee');
  await start(10,105,{pointerType:'touch'}); await move(310,180); await end(310,180);
  assert.deepEqual(picked(),['/fixture/video.mp4'],'touch scrolling is not intercepted');
  await start(10,760); await move(310,795); band.frame();
  assert.ok(band.window.scrollY>0,'dragging near the edge scrolls the document');
  await band.doc.dispatch('pointercancel',pointer(310,795));
  band.window.scrollY=0;
  await start(340,300); await end(340,300);
  assert.equal(picked().length,0,'a plain blank-space click clears selection');
  await start(10,105); await move(12,107); await end(12,107);
  assert.equal(picked().length,0,'sub-threshold motion does not start a box');

  // The shelf is short; most of the panel's viewport lies outside its wrapper.
  band.$('selection-area').rect=rect(16,100,368,180);
  for(const [x,y,target,count] of [
    [390,740,band.doc.body,4],
    [1,105,band.doc.body,2],
    [399,105,band.doc.body,2],
    [10,70,band.doc.createElement('header'),2],
    [390,700,band.doc.createElement('main'),4],
  ]) {
    await band.doc.dispatch('pointerdown',pointer(x,y,{target}));
    await move(x>380?10:310,y>600?105:182);
    assert.equal(band.$('selection-box').hidden,false,'panel blank space starts a rectangle');
    assert.equal(band.doc.body.captured,7,'panel owns capture beyond the list bounds');
    await end(x>380?10:310,y>600?105:182);
    assert.equal(picked().length,count,'bottom, side and header whitespace can select files');
  }
  const outsideBaseline=picked();
  await band.doc.body.dispatch('pointerdown',pointer(390,500)); await move(380,510); band.frame();
  assert.equal(band.window.scrollY,0,'short-list bottom is not the viewport scroll boundary');
  await band.doc.dispatch('lostpointercapture',pointer(380,510));
  assert.deepEqual(picked(),outsideBaseline,'lost capture outside the list restores selection');
  const protectedContent=band.doc.createElement('span'); band.$('preview-board').append(protectedContent);
  const diagnostic=band.doc.createElement('div'); diagnostic.className='diagnostic-body';
  for(const target of [band.$('choose'),band.$('reference-search'),band.$('category-input'),
      band.$('category-editor'),band.$('file-menu'),protectedContent,diagnostic,band.doc.createElement('summary')]) {
    await band.doc.dispatch('pointerdown',pointer(390,700,{target})); await move(10,105); await end(10,105);
    assert.equal(band.$('selection-box').hidden,true);
    assert.deepEqual(picked(),outsideBaseline,'interactive and preview content keeps its own gestures');
  }
  band.doc.body.classList.add('expanded');
  await band.doc.body.dispatch('pointerdown',pointer(390,700)); await move(10,105); await end(10,105);
  assert.deepEqual(picked(),outsideBaseline,'expanded preview cannot select hidden files');
  band.doc.body.classList.remove('expanded');
  await band.$('view-list').click();
  band.$('file-list').querySelectorAll('.tree-toggle').find(b=>b.dataset.category==='Source').click();
  band.rows().forEach((r,i)=>{r.rect=rect(20,110+i*40,280,28);});
  await start(10,105); await move(310,700); await end(310,700);
  assert.equal(picked().length,3,'tree marquee excludes collapsed children');
  await band.doc.body.dispatch('pointerdown',pointer(390,700)); await move(10,105); await end(10,105);
  assert.equal(picked().length,3,'tree supports panel-wide blank-space starts too');
  assert.equal(band.server.saves.length,0,'selection never writes or deletes references');
  assert.equal(band.previewRequests.length,0,'selection never invokes preview');

  // ---- A preview whose file leaves the list must not stay on screen.
  const lonely={path:'/fixture/离开.mp4',name:'离开.mp4',size:100,exists:true,isFile:true};
  const leaving=boot({list:[lonely]});
  await settle();
  await leaving.row('离开').children[0].click(); await settle();
  assert.equal(leaving.$('preview-board').hidden,false,'the preview opened');
  leaving.server.references=[]; leaving.server.revision++;
  await leaving.$('refresh').click(); await settle();
  assert.equal(leaving.$('preview-board').hidden,true,'a preview for a removed file must close');

  // ---- An abandoned page turn must not dim the next preview.
  const paged=boot({list:[{path:'/fixture/翻页.pdf',name:'翻页.pdf',size:100,exists:true,isFile:true},
                          {path:'/fixture/随后.mp4',name:'随后.mp4',size:100,exists:true,isFile:true}]});
  await settle();
  await paged.row('翻页').children[0].click(); await settle();
  await paged.$('preview-content').children[0].dispatch('load'); await settle();
  await paged.$('next-page').click(); await settle();
  assert.equal(paged.$('preview-content').style.opacity,'.55','the old page dims while the next one loads');
  await paged.$('close-preview').click(); await settle();
  assert.equal(paged.$('preview-content').style.opacity,'','closing clears the dimming');
  await paged.row('随后').children[0].click(); await settle();
  assert.equal(paged.$('preview-content').style.opacity,'','the next preview is not dimmed');

  // ---- Grid rows announce their selection state.
  const selectable=boot({list:[{path:'/fixture/选中.mp4',name:'选中.mp4',size:100,exists:true,isFile:true}]});
  await settle();
  const selectableRow=selectable.rows()[0];
  assert.equal(selectableRow.getAttribute('aria-selected'),null,'grid rows carry no aria-selected');
  assert.equal(selectableRow.children[0].getAttribute('aria-pressed'),'false');
  await selectableRow.children[0].click({metaKey:true}); await settle();
  assert.equal(selectableRow.children[0].getAttribute('aria-pressed'),'true','the button announces the selection');
  assert.match(selectableRow.children[0].getAttribute('aria-label'),/已选中/,'the label names the selection');

  // ---- Undo must not claim a restore it did not perform.
  const undoable=boot({list:[{path:'/fixture/撤销.mp4',name:'撤销.mp4',size:100,exists:true,isFile:true}]});
  await settle();
  await undoable.row('撤销').children[1].click({clientX:100,clientY:100}); await settle();
  const undoMenu=[...undoable.$('file-menu').querySelectorAll('button')].find(b=>b.textContent==='移除参考');
  await undoMenu.click(); await settle();
  assert.equal(undoable.$('status-action').textContent,'撤销');
  await undoable.$('status-action').click(); await settle();
  assert.match(undoable.$('picker-status').textContent,/已恢复/,'a completed undo says so');
  assert.ok(undoable.server.references.some(f=>f.path==='/fixture/撤销.mp4'),'the reference came back');

  // ---- A project switch with unsaved edits must not offer an undo the
  // panel can no longer apply.
  const switched=boot({list:[{path:'/fixture/切换.mp4',name:'切换.mp4',size:100,exists:true,isFile:true}],scope:'project'});
  await settle();
  switched.holdSave=[]; switched.saveError='fixture disk unavailable';
  await switched.row('切换').children[1].click({clientX:100,clientY:100}); await settle();
  const switchMenu=[...switched.$('file-menu').querySelectorAll('button')].find(b=>b.textContent==='移除参考');
  await switchMenu.click(); await settle();
  assert.ok(switched.holdSave.length,'the save is still in flight');
  switched.server.scopeId='project-other';
  switched.server.project={name:'另一项目',root:'/fixture/project-other'};
  const switchPending=switched.pollShelf(); await settle();
  switched.holdSave.shift().reply();
  await switchPending; await settle();
  assert.match(switched.$('picker-status').textContent,/项目已切换/,'the switch is reported');
  // The panel is no longer ready to apply edits; it must not offer an undo
  // that would silently do nothing.
  assert.equal(switched.$('status-action').hidden,false);
  assert.equal(switched.$('status-action').textContent,'重试','only retry is offered, never undo on the wrong shelf');

  console.log('PASS synthetic UI: explicit transfer/cancel, stale thumbnail and scope replies, list scope, categories/search/bulk/conflict/reopen, compact tree/collapse/keyboard, rubber-band/add/cancel/scroll, thumbnails/grid, theme tokens, restore/conflict merge, drag/add, picker, PDF paging, menu keyboard, focus survival, video/text, stale responses, large assembly/cancel, remove/undo, multi-select, host requests, missing/relink, stale preview/cleared dimming/announced selection/honest undo');
})().catch(e=>{console.error(e);process.exitCode=1;});
