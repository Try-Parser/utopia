const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),test=require('node:test'),assert=require('node:assert/strict');
const source=fs.readFileSync(path.join(__dirname,'office.js'),'utf8'),start=source.indexOf('  function layoutBubbles(){'),end=source.indexOf('  function clear()',start);assert.ok(start>=0&&end>start);const production=source.slice(start,end);
const rect=(left,top,right,bottom)=>({left,top,right,bottom,width:right-left,height:bottom-top});
const overlap=(a,b)=>Math.max(0,Math.min(a.right,b.right)-Math.max(a.left,b.left))*Math.max(0,Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top));
function layout({protectedRect=rect(200,0,210,900),control=false,fraction=0,left=0}={}){
 const world=rect(left,0,1000,900),base=rect(200+fraction,control?300:200,300+fraction,control?350:250),body=rect(240+fraction,base.bottom+8,260+fraction,base.bottom+28),monitors=[rect(60,0,160,900),rect(310,0,500,900)];
 const bubble={hidden:false,style:{},hasAttribute:name=>name==='popover',getBoundingClientRect:()=>base};
 const actor={owned:true,data:{id:'session-a',working:true},element:{isConnected:true,offsetWidth:20,getBoundingClientRect:()=>body,querySelector:selector=>selector==='.character-bubble'?bubble:null}};
 const box={getBoundingClientRect:()=>world,parentElement:{getBoundingClientRect:()=>world}},context=vm.createContext({mode:'office',$:()=>box,actors:new Map([[actor.data.id,actor]]),selected:actor.data.id,innerWidth:1000,innerHeight:900,sceneGeometry:{width:1000,height:900},links:{querySelectorAll:()=>[],append(){}},bubbleDrawer:()=>null,bubblesBlocked:()=>false,showViewportBubble:(el,visible)=>{el.visible=visible;},document:{querySelectorAll:selector=>(selector==='.desk-screen'?monitors:selector==='[data-room-sign]'?(control?[]:[protectedRect]):control?[protectedRect]:[]).map(r=>({getBoundingClientRect:()=>r,getClientRects:()=>[r]})),createElementNS:()=>({setAttribute(){}})}});
 vm.runInContext(production+'globalThis.layout=layoutBubbles;',context);context.layout();
 const chosen=rect(parseFloat(bubble.style.left),parseFloat(bubble.style.top),parseFloat(bubble.style.left)+base.width,parseFloat(bubble.style.top)+base.height);
 return {chosen,overlap:overlap(chosen,protectedRect),visible:bubble.visible};
}
test('a clear room-sign placement outranks softer monitor and travel costs',()=>{const h=layout();assert.equal(h.overlap,0);assert.equal(h.visible,true);});
test('a clear control placement outranks softer monitor and travel costs',()=>{assert.equal(layout({control:true,protectedRect:rect(200,300,210,650)}).overlap,0);});
test('final rounded popover placement keeps fractional sign edges clear',()=>{const h=layout({fraction:.4,protectedRect:rect(200.2,0,210.7,900)});assert.equal(h.overlap,0);assert.equal(Number.isInteger(h.chosen.left),true);});
test('fractional reserved margins do not outrank actual viewport-safe clear positions',()=>{const h=layout({left:60.4,protectedRect:rect(200,0,1000,900)});assert.equal(h.overlap,0);assert.ok(h.chosen.left>=60.4);});
test('an impossible protected-clear placement has a visible deterministic finite fallback',()=>{const a=layout({protectedRect:rect(0,0,1000,900)}),b=layout({protectedRect:rect(0,0,1000,900)});assert.equal(a.visible,true);assert.ok(Object.values(a.chosen).every(Number.isFinite));assert.deepEqual(a.chosen,b.chosen);assert.ok(a.overlap>0);});
